"""Download timelapse videos from Bambu Lab printers.

One-shot modes (--last / --all) copy what is already on the printer.
Watch mode (--watch) follows each printer over MQTT and saves the timelapse
when a print ends, named <printname>_<dd-mm-yy>_<event>.
"""
import argparse
import glob
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import mqtt_watch
import processing
from ftp_client import FTP_ERRORS, VIDEO_EXTENSIONS, PrinterFTP, RemoteFile
from tunnel_client import EXTERNAL, INTERNAL, TUNNEL_ERRORS, PrinterTunnel

log = logging.getLogger("timelapse")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# After a print ends the printer may need a while to finish writing the video.
VIDEO_WAIT_SECONDS = 10 * 60
VIDEO_POLL_SECONDS = 15
NO_THUMBNAIL_GRACE_SECONDS = 90
MAX_FTP_FAILURES = 4


# --- Optional HTTP status endpoint (--status-port) ---------------------------

_STATE_LOCK = threading.Lock()
_STATE = {
    "state": "starting",   # starting | idle | working | error
    "last_check": None,
    "last_success": None,
    "last_error": None,
    "current_file": None,
    "printers": {},        # name -> {"mqtt_connected": bool} (watch mode)
}


def _now_iso():
    return datetime.now().isoformat(timespec="seconds")


def set_state(**kwargs):
    with _STATE_LOCK:
        _STATE.update(kwargs)


def set_idle():
    set_state(state="idle", current_file=None, last_check=_now_iso(), last_success=_now_iso())


def set_error(message):
    set_state(state="error", current_file=None, last_check=_now_iso(), last_error=message)


class _StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.rstrip("/") not in ("", "/status", "/health"):
            self.send_response(404)
            self.end_headers()
            return
        with _STATE_LOCK:
            body = json.dumps(_STATE).encode()
            code = 503 if _STATE["state"] == "error" else 200
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # monitoring polls would spam the log


def start_status_server(port):
    server = HTTPServer(("0.0.0.0", port), _StatusHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Status server listening on :%d", port)


# --- Configuration -----------------------------------------------------------

def load_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, ValueError) as e:
        sys.exit(f"Cannot read config file {path}: {e}")

    printers = config.get("printers")
    if not printers and config.get("printer_ip"):
        # Single-printer layout of the original timelapse_downloader project.
        printers = [{
            "ip": config["printer_ip"],
            "access_code": config.get("access_code"),
            "serial": config.get("serial"),
        }]
    if not printers:
        sys.exit(f"{path}: no printers defined")

    for i, printer in enumerate(printers, 1):
        printer.setdefault("name", f"printer{i}")
        for key in ("ip", "access_code"):
            if not printer.get(key):
                sys.exit(f"{path}: printer '{printer['name']}' has no \"{key}\"")
    names = [p["name"] for p in printers]
    if len(set(names)) != len(names):
        sys.exit(f"{path}: printer names must be unique")
    config["printers"] = printers
    return config


def parse_args():
    parser = argparse.ArgumentParser(description="Download timelapse videos from Bambu Lab printers.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--last", action="store_true",
                       help="Download the latest timelapse video (default)")
    group.add_argument("--all", action="store_true",
                       help="Download all timelapse videos that are on the printer")
    parser.add_argument("--watch", action="store_true",
                        help="Stay connected to the printer (MQTT) and save the timelapse when a print ends")
    parser.add_argument("--save-all-events", action="store_true",
                        help="In watch mode also save timelapses of failed and cancelled prints "
                             "(default: only completed prints)")
    parser.add_argument("--do-not-delete", action="store_true",
                        help="Do not delete the video from the printer after download")
    parser.add_argument("--out", default=os.path.join(SCRIPT_DIR, "timelapse"),
                        help="Output folder (default: ./timelapse)")
    parser.add_argument("--config", default=os.path.join(SCRIPT_DIR, "config.json"),
                        help="Path of the config file (default: ./config.json)")
    parser.add_argument("--no-make-streamable", action="store_true",
                        help="Do not convert with ffmpeg, keep the video exactly as the printer made it")
    parser.add_argument("--upscale", action="store_true",
                        help="Scale the video to 1920x1080 during conversion")
    parser.add_argument("--no-gpu", action="store_true",
                        help="Convert on the CPU (libx265) instead of an NVIDIA GPU (hevc_nvenc)")
    parser.add_argument("--speed", type=float, default=0.3,
                        help="Frame-rate factor used in conversion: output fps = input fps x SPEED "
                             "(default 0.3)")
    parser.add_argument("--keep-after-upload", action="store_true",
                        help="Keep the local file after a successful Telegram upload (default: delete it)")
    parser.add_argument("--test", action="store_true",
                        help="Convert test_video.avi and upload it to Telegram, then exit")
    parser.add_argument("--status-port", type=int, default=None,
                        help="Serve a JSON status page on this port (HTTP 200, or 503 after an error)")
    return parser.parse_args()


# --- Downloading -------------------------------------------------------------

def fetch(ftp, video, dest, thumbnails, delete, label):
    """Download one video; delete it from the printer only after the size check passed."""
    ftp.download(video, dest)
    log.info("[%s] downloaded %s -> %s", label, video.name, dest)
    if not delete:
        return
    try:
        ftp.delete_video(video, thumbnails)
        log.info("[%s] deleted %s from the printer", label, video.name)
    except FTP_ERRORS as e:
        log.warning("[%s] could not delete %s from the printer: %s", label, video.name, e)


def caption_from_filename(filename):
    m = re.search(r"video_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})", filename)
    return f"Timelapse: {m[1]} {m[2]}:{m[3]}:{m[4]}" if m else "Timelapse"


def printer_folder(name):
    """Folder name for a printer: its name, without characters that folders cannot have."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ") or "printer"


def print_name_once(name):
    """"Akari_Kiesel_Akari_Kiesel" -> "Akari_Kiesel": a name written twice in a row, with several words.

    The printer sometimes sends the job name twice. A single repeated word ("Bon_Bon") is kept,
    because it can be a real name.
    """
    parts = name.split("_")
    half = len(parts) // 2
    if len(parts) >= 4 and len(parts) % 2 == 0 and parts[:half] == parts[half:]:
        return "_".join(parts[:half])
    return name


def file_stem(print_name, timestamp):
    """The name of a saved video: "<YYYYMMDD>_<print name>", the day from the printer's time.

    A second video of the same print on the same day gets _2, _3 ... (unique_stem), and the
    exact time stays in the JSON file next to it.
    """
    return f"{datetime.fromtimestamp(timestamp):%Y%m%d}_{print_name_once(mqtt_watch.clean_print_name(print_name))}"


def video_stem(video, fallback):
    """The name for a video found on the printer: its print name and the printer's time when both are known."""
    if video.model_name and video.time:
        return file_stem(video.model_name, video.time)
    return fallback


def unique_stem(directory, stem):
    """Add _2, _3, ... when a file with this name (any extension) already exists."""
    candidate, n = stem, 1
    while glob.glob(os.path.join(glob.escape(directory), glob.escape(candidate) + ".*")):
        n += 1
        candidate = f"{stem}_{n}"
    return candidate


def download_existing(printer, out_dir, args, config, only_latest, on_saved=None):
    """One-shot mode: copy the videos that are on the printer now, keeping their names.

    Only videos that already have a thumbnail are taken; the printer creates
    the thumbnail when the video is finished. A video that is already in
    out_dir with the same size is not downloaded again. on_saved(path) is
    called for each file that ends up on disk.
    """
    label = printer["name"]
    set_state(state="working", last_error=None)
    downloaded, error = [], None
    try:
        with PrinterFTP(printer["ip"], printer["access_code"]) as ftp:
            thumbnails = ftp.list_thumbnails()
            finished = {t.stem for t in thumbnails}
            videos = [v for v in ftp.list_videos() if v.stem in finished]
            if only_latest:
                videos = videos[-1:]
            if not videos:
                log.info("[%s] no timelapse videos on the printer", label)
            for video in reversed(videos):  # newest first
                set_state(current_file=video.name)
                dest = os.path.join(out_dir, video.name)
                converted = os.path.splitext(dest)[0] + "_streamable.mp4"
                if os.path.exists(converted) or (
                        os.path.exists(dest) and os.path.getsize(dest) == video.size):
                    log.info("[%s] %s is already downloaded, skipped", label, video.name)
                    continue
                fetch(ftp, video, dest, thumbnails, not args.do_not_delete, label)
                downloaded.append(dest)
    except FTP_ERRORS as e:
        error = f"[{label}] FTP error: {e}"
        log.error(error)

    for path in downloaded:
        converted = os.path.splitext(path)[0] + "_streamable.mp4"
        saved = processing.process_video(path, converted, args, config,
                                         caption_from_filename(os.path.basename(path)))
        if saved and on_saved:
            on_saved(saved)
    if error:
        set_error(error)
    else:
        set_idle()
    return error is None


# --- Watch mode --------------------------------------------------------------

class PrinterWorker(threading.Thread):
    """Handles the print events of one printer, one at a time."""

    def __init__(self, printer, out_dir, args, config):
        super().__init__(daemon=True, name=f"worker-{printer['name']}")
        self.printer = printer
        self.label = printer["name"]
        self.out_dir = out_dir
        self.args = args
        self.config = config
        self.events = queue.Queue()
        # name -> size of the videos that were on the printer before the
        # current print. The video of a print is the one that is new or has
        # grown compared to this.
        self.snapshot = {}            # external storage, seen over FTPS
        self.snapshot_internal = {}   # internal storage, seen over the file channel
        # Does this printer have the file channel (port 6000)? None = not tried yet.
        self.tunnel_ok = None
        # True while the external storage is read over the file channel because FTPS failed.
        self.using_backup = False

    def ftp(self):
        return PrinterFTP(self.printer["ip"], self.printer["access_code"])

    def tunnel(self):
        return PrinterTunnel(self.printer["ip"], self.printer["access_code"])

    def list_internal_unsaved(self):
        """Like list_internal, but without videos that are already saved (see ManagedWorker)."""
        return self.list_internal()

    def list_internal(self):
        """Timelapses on the printer's internal storage (see list_channel)."""
        return self.list_channel(INTERNAL)

    def list_channel(self, storage):
        """Timelapses on one storage of the printer, read over the file channel, oldest first.

        Returns [] for a printer without the file channel, and None when the
        channel exists but did not answer this time.
        """
        if self.tunnel_ok is False:
            return []
        try:
            with self.tunnel() as tunnel:
                files = tunnel.list_files("timelapse", storage)
        except TUNNEL_ERRORS as e:
            if self.tunnel_ok is None:
                # Older printers: the port is closed, or it is only the camera.
                self.tunnel_ok = False
                return []
            log.warning("[%s] could not list the printer's %s storage: %s", self.label, storage, e)
            return None
        self.tunnel_ok = True
        videos = [RemoteFile(f["name"], int(f.get("size") or 0), f["path"],
                             model_name=f.get("model_name") or "", time=int(f.get("time") or 0),
                             duration_ms=int(f.get("duration_ms") or 0), storage=storage)
                  for f in files if f["name"].lower().endswith(VIDEO_EXTENSIONS)]
        return sorted(videos, key=lambda v: v.name)

    def run(self):
        if self.args.all:
            download_existing(self.printer, self.out_dir, self.args, self.config, only_latest=False)
        self.take_snapshot()
        set_idle()
        while True:
            event = self.events.get()
            if event is None:  # stop request
                return
            try:
                if event.kind == mqtt_watch.STARTED:
                    self.take_snapshot()
                else:
                    self.handle_print_end(event)
            except Exception as e:
                log.exception("[%s] error while handling '%s'", self.label, event.kind)
                set_error(f"[{self.label}] {e}")

    def take_snapshot(self):
        """Remember which videos are on the printer now. Returns False when FTP failed."""
        if self.tunnel_ok is False:
            self.tunnel_ok = None  # look again: the printer may have been off last time
        internal = self.list_internal()
        if internal is not None:  # on a failed listing keep what we knew
            self.snapshot_internal = {v.name: v.size for v in internal}
        for attempt in range(2):
            if attempt:
                time.sleep(10)
            try:
                with self.ftp() as ftp:
                    self.snapshot = {v.name: v.size for v in ftp.list_videos()}
                self.using_backup = False
                return True
            except FTP_ERRORS as e:
                log.warning("[%s] could not list the printer's videos "
                            "(its file service did not answer): %s", self.label, e)
        # Backup: newer printers show the same storage over the file channel.
        external = self.list_channel(EXTERNAL) if self.tunnel_ok else None
        self.using_backup = external is not None
        if self.using_backup:
            self.snapshot = {v.name: v.size for v in external}
            log.info("[%s] using the backup file channel (port 6000) instead of FTP", self.label)
        return False

    def video_saved(self, event, path):
        """Called after the timelapse of a print was fetched. Hook for subclasses.

        path is where it was saved, or None when the file was removed again
        after a successful Telegram upload.
        """

    def handle_print_end(self, event):
        if event.kind != mqtt_watch.COMPLETED and not self.args.save_all_events:
            log.info("[%s] print %s: timelapse not saved (use --save-all-events to save it)",
                     self.label, event.kind)
            return

        base_stem = file_stem(event.print_name, datetime.now().timestamp())
        set_state(state="working", last_error=None, current_file=base_stem)

        result = self.wait_and_fetch(base_stem)
        if result:
            path, stem = result
            saved = processing.process_video(
                path, os.path.join(self.out_dir, stem + ".mp4"), self.args, self.config,
                caption=f"{event.print_name} - {event.kind} ({self.label})",
            )
            self.video_saved(event, saved)
        self.take_snapshot()
        set_idle()

    def download(self, video, dest):
        """Download one video from wherever it is on the printer. Raises on any problem."""
        if video.path:
            with self.tunnel() as tunnel:
                tunnel.download(video.path, dest, video.size)
            log.info("[%s] downloaded %s over the file channel -> %s", self.label, video.name, dest)
            if not self.args.do_not_delete:
                log.info("[%s] %s stays on the printer: deleting over the file channel "
                         "is not supported", self.label, video.name)
        else:
            with self.ftp() as ftp:
                fetch(ftp, video, dest, ftp.list_thumbnails(), not self.args.do_not_delete, self.label)

    def wait_and_fetch(self, base_stem):
        """Wait until the print's video stops growing, then download it.

        Looks on the external storage (FTPS) and, on printers that have it, on
        the internal storage. Returns (local path, file name without extension) or None.
        """
        deadline = time.monotonic() + VIDEO_WAIT_SECONDS
        previous, stable_since = None, None
        ftp_failures = 0
        while True:
            candidates, with_thumbnail = [], set()
            ftp_answered = False
            if ftp_failures < MAX_FTP_FAILURES:
                try:
                    with self.ftp() as ftp:
                        external = ftp.list_videos()
                        with_thumbnail = {t.stem for t in ftp.list_thumbnails()}
                    ftp_failures = 0
                    ftp_answered = True
                    candidates += [v for v in external
                                   if v.size > 0 and self.snapshot.get(v.name) != v.size]
                except FTP_ERRORS as e:
                    ftp_failures += 1
                    # A printer whose file service is stuck keeps every attempt open
                    # for a while, so do not pile up connections on it.
                    if ftp_failures < MAX_FTP_FAILURES:
                        log.warning("[%s] FTP problem, will retry: %s", self.label, e)
                    else:
                        log.error("[%s] the printer's file service failed %d times in a row, "
                                  "not trying it again for this print. Last error: %s",
                                  self.label, ftp_failures, e)
            internal = self.list_internal_unsaved()
            if internal:
                candidates += [v for v in internal
                               if v.size > 0 and self.snapshot_internal.get(v.name) != v.size]
            if not ftp_answered and self.tunnel_ok:
                # Backup for a failing FTP: read the external storage over the file channel.
                backup = self.list_channel(EXTERNAL)
                if backup:
                    candidates += [v for v in backup
                                   if v.size > 0 and self.snapshot.get(v.name) != v.size]
            if ftp_failures >= MAX_FTP_FAILURES and not self.tunnel_ok:
                log.error("[%s] cannot reach the printer's files, giving up. "
                          "The video stays on the printer.", self.label)
                return None

            newest = max(candidates, key=lambda v: v.name) if candidates else None
            if newest != previous:
                previous, stable_since = newest, time.monotonic()
            elif newest:
                # The size did not change since the last poll. On the external
                # storage the printer creates a thumbnail when the video is
                # finished; otherwise a longer time without growth counts.
                finished = not newest.path and newest.stem in with_thumbnail
                if finished or time.monotonic() - stable_since >= NO_THUMBNAIL_GRACE_SECONDS:
                    stem = unique_stem(self.out_dir, video_stem(newest, base_stem))
                    dest = os.path.join(self.out_dir, stem + os.path.splitext(newest.name)[1])
                    try:
                        if self.download(newest, dest) is False:
                            return None  # saved before by another path; nothing new to process
                        return dest, stem
                    except FTP_ERRORS + TUNNEL_ERRORS as e:
                        log.warning("[%s] download of %s failed, will retry: %s",
                                    self.label, newest.name, e)
            if time.monotonic() >= deadline:
                log.warning("[%s] no timelapse video appeared for this print "
                            "(was timelapse enabled for it?)", self.label)
                return None
            time.sleep(VIDEO_POLL_SECONDS)

def watch(printers, out_dirs, args, config):
    for printer in printers:
        name = printer["name"]
        worker = PrinterWorker(printer, out_dirs[name], args, config)
        worker.start()

        def on_connection_change(connected, name=name):
            with _STATE_LOCK:
                _STATE["printers"][name] = {"mqtt_connected": connected}

        on_connection_change(False)
        mqtt_watch.start_mqtt(printer, worker.events.put, on_connection_change)

    log.info("Watching %d printer(s). Waiting for prints to end...", len(printers))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        while not stop.wait(1):
            pass
    except KeyboardInterrupt:
        pass
    log.info("Stopping")


# --- Entry point -------------------------------------------------------------

def run_test(args, config):
    test_video = os.path.join(SCRIPT_DIR, "test_video.avi")
    if not os.path.exists(test_video):
        sys.exit(f"Test video not found: {test_video}")
    converted = os.path.splitext(test_video)[0] + "_streamable.mp4"
    if not processing.convert(test_video, converted, speed=args.speed,
                              upscale=args.upscale, no_gpu=args.no_gpu):
        sys.exit(1)
    uploaded = processing.upload_to_telegram(
        config, converted, f"Test Video: {os.path.basename(test_video)} (Speed: {args.speed}x)")
    os.remove(converted)
    sys.exit(0 if uploaded else 1)


def main():
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    config = load_config(args.config)

    if not args.no_make_streamable and not processing.ffmpeg_available():
        sys.exit("ffmpeg and ffprobe were not found in PATH. "
                 "Install ffmpeg or use --no-make-streamable.")
    if args.status_port:
        start_status_server(args.status_port)
    if args.test:
        run_test(args, config)

    printers = config["printers"]
    # With several printers each one gets its own subfolder.
    out_dirs = {
        p["name"]: args.out if len(printers) == 1 else os.path.join(args.out, printer_folder(p["name"]))
        for p in printers
    }
    for directory in out_dirs.values():
        os.makedirs(directory, exist_ok=True)

    if args.watch:
        watch(printers, out_dirs, args, config)
    else:
        results = [
            download_existing(p, out_dirs[p["name"]], args, config, only_latest=not args.all)
            for p in printers
        ]
        sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
