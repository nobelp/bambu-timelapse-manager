"""A printer stand-in for the file channel (TLS on port 6000), for tests.

It speaks the same frame format as tunnel_client.py: a 16-byte header (length, magic,
sequence, 0) and a JSON request or reply, with file data after a blank line.
Faults can be switched on per test: refuse a delete, drop the connection, remove another
file as a side effect, or keep a file after a delete.
"""
import hashlib
import json
import os
import socket
import ssl
import struct
import subprocess
import tempfile
import threading

ACCESS_CODE = "TESTC0DE"  # 8 characters, like the printer
MAGIC_LOGIN_ACK = 0x0001013F
MAGIC_REPLY = 0x0002013F


def _make_cert(folder):
    key = os.path.join(folder, "key.pem")
    cert = os.path.join(folder, "cert.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=fake-printer", "-keyout", key, "-out", cert],
        check=True, capture_output=True)
    return cert, key


class FakePrinter:
    def __init__(self, files=None, port=6000):
        self.files = dict(files or {})   # path -> {"data": bytes, "name": str, "time": int, "date": str}
        self.refuse_delete = set()       # paths the printer refuses to delete (result 2)
        self.keep_on_delete = set()      # paths reported as deleted but kept (printer bug)
        self.vanish_with = {}            # path -> other path that disappears too
        self.drop_on_delete = set()      # paths where the connection drops during the delete
        self.deleted_log = []
        self.port = port
        self._tmp = tempfile.mkdtemp()
        self._cert, self._key = _make_cert(self._tmp)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", port))
        self._sock.listen(5)
        self._stop = False
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self._stop = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)  # wakes the thread waiting in accept()
        except OSError:
            pass
        self._sock.close()

    # --- protocol -----------------------------------------------------------------

    def _serve(self):
        while not self._stop:
            try:
                raw, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(raw,), daemon=True).start()

    def _client(self, raw):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self._cert, self._key)
        try:
            conn = ctx.wrap_socket(raw, server_side=True)
        except (OSError, ssl.SSLError):
            raw.close()
            return
        try:
            self._session(conn)
        except (OSError, EOFError, ValueError, ssl.SSLError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _read(self, conn, count):
        data = bytearray()
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return bytes(data)

    def _frame(self, conn):
        length, magic, seq, _ = struct.unpack("<IIII", self._read(conn, 16))
        return magic, seq, self._read(conn, length)

    def _send(self, conn, magic, seq, payload):
        conn.sendall(struct.pack("<IIII", len(payload), magic, seq, 0) + payload)

    def _session(self, conn):
        magic, seq, creds = self._frame(conn)
        if creds[8:16].rstrip(b"\0").decode() != ACCESS_CODE:
            return  # wrong code: no acknowledgement, the client sees the connection end
        self._send(conn, MAGIC_LOGIN_ACK, 0, b"")
        self._frame(conn)  # setup request
        self._send(conn, MAGIC_REPLY, 0, json.dumps({"result": 0, "sequence": 0}).encode())
        while True:
            _magic, seq, payload = self._frame(conn)
            body = json.loads(payload)
            reply = self._handle(conn, body)
            if reply is None:
                return
            reply["sequence"] = body["sequence"]
            data = reply.pop("_data", None)
            head = json.dumps(reply).encode()
            self._send(conn, MAGIC_REPLY, seq, head + (b"\n\n" + data if data else b""))

    def _handle(self, conn, body):
        cmd, req = body["cmdtype"], body.get("req", {})
        if cmd == 1:  # list
            lst = [{"name": f["name"], "path": path, "size": len(f["data"]),
                    "time": f.get("time", 0), "date": f.get("date", ""),
                    "model_name": f.get("name", "")}
                   for path, f in sorted(self.files.items())]
            return {"result": 0, "reply": {"file_lists": lst}}
        if cmd == 4:  # download
            f = self.files.get(req.get("path"))
            if f is None:
                return {"result": 2}
            return {"result": 0, "reply": {"total": len(f["data"]),
                                           "file_md5": hashlib.md5(f["data"]).hexdigest()},
                    "_data": f["data"]}
        if cmd == 3:  # delete
            path = (req.get("paths") or [None])[0]
            if path in self.drop_on_delete:
                return None  # close the connection without answering
            if path in self.refuse_delete or path not in self.files:
                return {"result": 2}
            self.deleted_log.append(path)
            if path not in self.keep_on_delete:
                self.files.pop(path, None)
            other = self.vanish_with.get(path)
            if other:
                self.files.pop(other, None)
            return {"result": 0}
        return {"result": 2}


def fake_with_files(files):
    """Starts a FakePrinter on port 6000. The caller must close() it."""
    return FakePrinter(files, port=6000)
