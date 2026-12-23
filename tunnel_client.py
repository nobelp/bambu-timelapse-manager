"""Bambu's own file channel (TLS on port 6000), used by Bambu Studio's file browser.

Newer printers (H2 and P2 series) can save timelapses to their internal
storage, which the FTPS server does not show. This channel lists and downloads
those files. The protocol is not documented by Bambu; this follows the
community research in ClusterM/open-bambu-networking and synman/bambu-mcp,
and Bambu Studio's PrinterFileSystem.cpp.

Frame: 16-byte little-endian header (payload length, magic, sequence, 0) + payload.
Requests and replies are JSON; file data follows the JSON after a blank line.
"""
import hashlib
import json
import os
import socket
import ssl
import struct
import uuid

PORT = 6000
MAGIC_LOGIN = 0x0101013F
MAGIC_LOGIN_ACK = 0x0001013F
MAGIC_REQUEST = 0x0102013F
MTYPE_RPC = 12289
MTYPE_SETUP = 12291

CMD_LIST = 1
CMD_DELETE = 3
CMD_DOWNLOAD = 4
RESULT_MORE = 1          # more frames of the same reply follow
RESULT_DELETE_OK = (0, 1, 19)  # 19: done, the printer reports no further result
MAX_FRAME = 16 * 1024 * 1024

INTERNAL = "internal"
EXTERNAL = "external"


class TunnelError(Exception):
    """The printer refused or did not understand something on the file channel."""


# What callers should catch: network problems and protocol problems.
TUNNEL_ERRORS = (OSError, EOFError, TunnelError, ValueError, struct.error)


class PrinterTunnel:
    """Context manager around one session on the printer's file channel."""

    def __init__(self, ip, access_code, timeout=10):
        self.ip = ip
        self.access_code = access_code
        self.timeout = timeout
        self.sock = None
        self.sequence = 0

    def __enter__(self):
        # The printer uses a self-signed certificate, so it cannot be verified.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((self.ip, PORT), timeout=self.timeout)
        try:
            self.sock = context.wrap_socket(raw)
            self.sock.settimeout(self.timeout)
            self._login()
        except BaseException:
            (self.sock or raw).close()
            raise
        return self

    def __exit__(self, *exc):
        self.sock.close()
        return False

    # --- frames ---------------------------------------------------------------

    def send_frame(self, magic, sequence, payload):
        self.sock.sendall(struct.pack("<IIII", len(payload), magic, sequence, 0) + payload)

    def _read(self, count):
        data = bytearray()
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise EOFError("the printer closed the file channel")
            data += chunk
        return bytes(data)

    def read_frame(self):
        """Returns (magic, sequence, payload)."""
        length, magic, sequence, _ = struct.unpack("<IIII", self._read(16))
        if length > MAX_FRAME:
            raise TunnelError(f"unexpected frame of {length} bytes")
        return magic, sequence, self._read(length)

    def _login(self):
        credentials = b"bblp".ljust(8, b"\0") + self.access_code.encode()[:8].ljust(8, b"\0")
        self.send_frame(MAGIC_LOGIN, 0, credentials)
        magic, _, _ = self.read_frame()
        if magic != MAGIC_LOGIN_ACK:
            raise TunnelError("the printer refused the login on its file channel")
        hello = {"sequence": 0, "mtype": MTYPE_SETUP,
                 "req": {"t_av": 1, "mtype": MTYPE_RPC, "peer_t": 3,
                         "pid": uuid.uuid4().hex, "ver": "02.03.00.70"}}
        self.send_frame(MAGIC_REQUEST, 0, json.dumps(hello).encode())
        self.read_frame()

    # --- requests -------------------------------------------------------------

    def request(self, cmdtype, req, on_data=None):
        """Send one request and return its final JSON reply.

        Binary data that comes with the reply frames is passed to on_data.
        """
        self.sequence += 1
        body = {"mtype": MTYPE_RPC, "cmdtype": cmdtype, "sequence": self.sequence, "req": req}
        self.send_frame(MAGIC_REQUEST, self.sequence, json.dumps(body).encode())
        while True:
            _, _, payload = self.read_frame()
            head, separator, data = payload.partition(b"\n\n")
            try:
                reply = json.loads(head)
            except ValueError:
                continue  # not a reply (for example a notification we do not use)
            if not isinstance(reply, dict) or reply.get("sequence") != self.sequence:
                continue
            if separator and data and on_data:
                on_data(data)
            if reply.get("result") != RESULT_MORE:
                return reply

    def list_files(self, kind="timelapse", storage=INTERNAL):
        """Files of one kind on the internal or external storage.

        Each entry has name, path, size, time (Unix seconds) and, for
        timelapses, model_name (the print's name) and duration_ms.
        """
        reply = self.request(CMD_LIST, {"api_version": 2, "notify": "DETAIL",
                                        "type": kind, "storage": storage})
        if reply.get("result") != 0:
            raise TunnelError(f"listing {storage} {kind} files failed (result {reply.get('result')})")
        files = (reply.get("reply") or {}).get("file_lists") or []
        return [f for f in files if isinstance(f, dict) and f.get("name") and f.get("path")]

    def delete(self, path):
        """Delete one file on the printer by its absolute path. Raises if the printer refuses.

        Only paths from a fresh list_files() call should be passed in.
        """
        if not path.startswith("/"):
            raise TunnelError(f"refusing to delete a relative path: {path}")
        reply = self.request(CMD_DELETE, {"paths": [path]})
        if reply.get("result") not in RESULT_DELETE_OK:
            raise TunnelError(f"the printer refused to delete {path} (result {reply.get('result')})")

    def download(self, path, dest_path, expected_size=None):
        """Download one file and verify it. Returns (MD5 of the copy, MD5 the printer sent or "").

        The printer's MD5 is "" when it did not send one; such a copy is never deleted from
        the printer later. Never overwrites an existing file. Raises on any problem.
        """
        if os.path.exists(dest_path):
            raise TunnelError(f"refusing to overwrite {dest_path}")
        part_path = dest_path + ".part"
        digest = hashlib.md5()
        try:
            with open(part_path, "wb") as f:
                def write(chunk):
                    f.write(chunk)
                    digest.update(chunk)

                reply = self.request(CMD_DOWNLOAD, {"path": path, "offset": 0}, write)
            if reply.get("result") != 0:
                raise TunnelError(f"the printer refused to send {path} (result {reply.get('result')})")
            info = reply.get("reply") or {}
            size = os.path.getsize(part_path)
            wanted = info.get("total", expected_size)
            if wanted is not None and size != wanted:
                raise TunnelError(f"incomplete download of {path}: got {size} of {wanted} bytes")
            printer_md5 = (info.get("file_md5") or "").lower()
            if printer_md5 and printer_md5 != digest.hexdigest():
                raise TunnelError(f"the downloaded copy of {path} does not match the printer's checksum")
            os.replace(part_path, dest_path)
            return digest.hexdigest(), printer_md5
        except BaseException:
            if os.path.exists(part_path):
                os.remove(part_path)
            raise
