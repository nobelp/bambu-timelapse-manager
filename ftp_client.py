"""FTPS access to the timelapse folder of a Bambu Lab printer."""
import ftplib
import os
import ssl
from dataclasses import dataclass

from tqdm import tqdm

TIMELAPSE_DIR = "/timelapse"
THUMBNAIL_DIR = "/timelapse/thumbnail"
VIDEO_EXTENSIONS = (".avi", ".mp4")

FTP_ERRORS = ftplib.all_errors  # includes OSError (network problems) and EOFError


class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS that speaks TLS from the first byte (implicit FTPS, port 990)."""

    _sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        # Some printer firmwares refuse a data connection that does not reuse
        # the TLS session of the control connection.
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(
                conn, server_hostname=self.host, session=self.sock.session
            )
        return conn, size


@dataclass(frozen=True)
class RemoteFile:
    name: str
    size: int
    # Set for a file on the printer's internal storage, which is reached over
    # the file channel (tunnel_client) and not over FTPS.
    path: str = ""
    # Print data from the printer (internal storage only; "" or 0 when unknown).
    model_name: str = ""
    time: int = 0
    duration_ms: int = 0
    storage: str = ""

    @property
    def stem(self):
        return os.path.splitext(self.name)[0]


def _parse_list_line(line):
    """Parse one line of a unix-style LIST reply. Returns None for directories."""
    parts = line.split(maxsplit=8)
    if len(parts) < 9 or parts[0].startswith("d"):
        return None
    try:
        return RemoteFile(name=parts[8], size=int(parts[4]))
    except ValueError:
        return None


class PrinterFTP:
    """Context manager around one FTPS session with a printer."""

    def __init__(self, ip, access_code, timeout=30):
        self.ip = ip
        self.access_code = access_code
        self.timeout = timeout
        self.ftp = None

    def __enter__(self):
        # The printer uses a self-signed certificate, so it cannot be verified.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        ftp = ImplicitFTP_TLS(context=context)
        try:
            try:
                ftp.connect(host=self.ip, port=990, timeout=self.timeout)
            except ssl.SSLError as e:
                if "WRONG_VERSION_NUMBER" not in str(e):
                    raise
                # The printer answered in plain text instead of starting TLS. It does
                # that to refuse a connection ("421 too many connections").
                raise ConnectionError(
                    "the printer refused the file connection, most likely because it has "
                    "too many open connections; restart the printer") from e
            except TimeoutError as e:
                raise TimeoutError(
                    "the printer accepted the file connection but did not answer") from e
            ftp.login("bblp", self.access_code)
            ftp.prot_p()
            ftp.set_pasv(True)
        except BaseException:
            ftp.close()
            raise
        self.ftp = ftp
        return self

    def __exit__(self, *exc):
        try:
            self.ftp.quit()
        except FTP_ERRORS:
            self.ftp.close()
        return False

    def _list(self, directory):
        lines = []
        self.ftp.retrlines(f"LIST {directory}", lines.append)
        return [f for f in map(_parse_list_line, lines) if f]

    def list_videos(self):
        """Timelapse videos on the printer, oldest first.

        File names are video_YYYY-MM-DD_HH-MM-SS.<ext>, so sorting by name
        sorts by time.
        """
        videos = [
            f for f in self._list(TIMELAPSE_DIR)
            if f.name.lower().endswith(VIDEO_EXTENSIONS)
        ]
        return sorted(videos, key=lambda f: f.name)

    def list_thumbnails(self):
        try:
            return self._list(THUMBNAIL_DIR)
        except ftplib.error_perm:
            return []

    def download(self, remote, dest_path):
        """Download a video and verify its size. Raises on any problem."""
        part_path = dest_path + ".part"
        try:
            with open(part_path, "wb") as f, tqdm(
                total=remote.size, unit="B", unit_scale=True,
                desc=f"Downloading {remote.name}",
                disable=None,  # no progress bar when not on a terminal (docker logs)
            ) as bar:
                def write(chunk):
                    f.write(chunk)
                    bar.update(len(chunk))

                self.ftp.retrbinary(f"RETR {TIMELAPSE_DIR}/{remote.name}", write)
            got = os.path.getsize(part_path)
            if got != remote.size:
                raise IOError(
                    f"incomplete download of {remote.name}: got {got} of {remote.size} bytes"
                )
            os.replace(part_path, dest_path)
        except BaseException:
            if os.path.exists(part_path):
                os.remove(part_path)
            raise

    def delete_video(self, remote, thumbnails):
        """Delete a video and its thumbnail from the printer."""
        self.ftp.delete(f"{TIMELAPSE_DIR}/{remote.name}")
        for thumb in thumbnails:
            # Some printers keep a second, small thumbnail: <name>_mini.jpg
            if thumb.stem in (remote.stem, remote.stem + "_mini"):
                try:
                    self.ftp.delete(f"{THUMBNAIL_DIR}/{thumb.name}")
                except FTP_ERRORS:
                    pass  # the video is gone; a leftover thumbnail is harmless
