"""Background side of the web app: one watcher per printer, the video index, printer tests."""
import json
import logging
import os
import re
import ssl
import subprocess
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import paho.mqtt.client as mqtt

import main as cli
import mqtt_watch
import processing
import store
from ftp_client import FTP_ERRORS, PrinterFTP
import internal_delete
from tunnel_client import EXTERNAL, INTERNAL, TUNNEL_ERRORS, PrinterTunnel

log = logging.getLogger("timelapse.service")

VIDEO_EXTENSIONS = (".mp4", ".avi")


# --- activity log ------------------------------------------------------------

class ActivityHandler(logging.Handler):
    """Copies the watcher's log lines into the activity table shown in the UI."""

    def emit(self, record):
        try:
            message = record.getMessage()
            m = re.match(r"\[(.+?)\] (.*)", message, re.S)
            printer, text = (m[1], m[2]) if m else (None, message)
            store.add_activity(record.levelname.lower(), printer, text)
        except Exception:
            self.handleError(record)


def capture_activity():
    handler = ActivityHandler(level=logging.INFO)
    for name in ("timelapse", "mqtt_watch", "processing"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)


# --- settings as the watcher's options --------------------------------------

def current_args():
    """The saved settings in the shape of main.py's command-line flags."""
    s = store.get_settings()
    return SimpleNamespace(
        all=False,
        save_all_events=s["save_all_events"],
        do_not_delete=not s["delete_from_printer"],
        no_make_streamable=not s["convert"],
        no_gpu=not s["use_gpu"],
        upscale=s["upscale"],
        speed=float(s["speed"]),
        keep_after_upload=s["keep_after_upload"],
    )


def telegram_config():
    s = store.get_settings()
    return {"telegram_bot_token": s["telegram_bot_token"],
            "telegram_channel_id": s["telegram_channel_id"]}


# --- video index -------------------------------------------------------------

SAVED_NAME = re.compile(
    r"^(?P<name>.+)_(?P<d>\d{2})-(?P<m>\d{2})-(?P<y>\d{2})_(?P<result>completed|failed|cancelled)(?:_\d+)?$")
DAY_NAME = re.compile(r"^(?P<d>\d{4})(?P<m>\d{2})(?P<day>\d{2})_(?P<name>.+)$")
OLD_NAME = re.compile(
    r"^(?P<name>.+)_(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})_(?P<h>\d{2})-(?P<mi>\d{2})-(?P<s>\d{2})$")
PRINTER_NAME = re.compile(r"^video_(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})")


def _describe(stem, mtime):
    """Print name, result and time of a video, worked out from its file name."""
    modified = datetime.fromtimestamp(mtime)
    m = DAY_NAME.match(stem)
    if m:
        day = modified.replace(year=int(m["d"]), month=int(m["m"]), day=int(m["day"]))
        return m["name"], "imported", day.isoformat(timespec="seconds")
    m = OLD_NAME.match(stem)
    if m:
        y, mo, d, h, mi, s = (m[k] for k in ("y", "m", "d", "h", "mi", "s"))
        return m["name"], "imported", f"{y}-{mo}-{d}T{h}:{mi}:{s}"
    m = SAVED_NAME.match(stem)
    if m:
        try:
            day = modified.replace(year=2000 + int(m["y"]), month=int(m["m"]), day=int(m["d"]))
        except ValueError:
            day = modified
        return m["name"], m["result"], day.isoformat(timespec="seconds")
    m = PRINTER_NAME.match(stem)
    if m:
        y, mo, d, h, mi, s = m.groups()
        return stem, "imported", f"{y}-{mo}-{d}T{h}:{mi}:{s}"
    return stem, "imported", modified.isoformat(timespec="seconds")


def read_sidecar(video_path):
    """The JSON data written next to a video by the app, or None."""
    side = os.path.splitext(video_path)[0] + ".json"
    try:
        with open(side, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def index_file(path, printer, print_name=None, result=None, finished_at=None):
    """Add (or refresh) one video file in the library."""
    rel = os.path.relpath(path, store.VIDEOS_DIR).replace("\\", "/")
    if print_name is None:
        stem = os.path.splitext(os.path.basename(path))[0]
        print_name, result, finished_at = _describe(stem, os.path.getmtime(path))
        side = read_sidecar(path)
        if side and isinstance(side.get("zeit_am_drucker"), int):
            # The exact time from the printer, written next to the video when it was saved.
            finished_at = datetime.fromtimestamp(side["zeit_am_drucker"]).isoformat(timespec="seconds")
    duration = processing.get_duration(path) if processing.ffmpeg_available() else None
    store.upsert_video(rel, printer, print_name, result, finished_at, os.path.getsize(path), duration)


def remove_leftovers():
    """Report half-written files of an interrupted download or conversion. Never deletes them.

    The videos folder can be shared with other programs, which may have files with the
    same endings. So the app only names them in the log; the user decides what to remove.
    """
    for root, _, files in os.walk(store.VIDEOS_DIR):
        for name in files:
            if name.endswith((".part", ".converting.mp4")):
                log.warning("unfinished file left in the videos folder (not removed): %s",
                            os.path.join(root, name))


def migrate_names():
    """One-time rename of the app's own videos to "<YYYYMMDD>_<print name>".

    Only videos the app saved are touched: the video has a JSON file next to it that
    records the printer path. The database is copied first, and if that copy fails
    nothing is renamed. Same day, same name: _2, _3 ..., in order of the printer's time.
    Returns the number of renamed videos.
    """
    plans = []
    for root, _, files in os.walk(store.VIDEOS_DIR):
        for name in files:
            stem, ext = os.path.splitext(name)
            if ext.lower() not in (".mp4", ".avi"):
                continue
            m = OLD_NAME.match(stem)
            if not m:
                continue
            base = os.path.join(root, stem)
            side = read_sidecar(base + ext)
            if not side or "pfad_am_drucker" not in side:
                continue  # not written by the app
            when = datetime(int(m["y"]), int(m["m"]), int(m["d"]), int(m["h"]), int(m["mi"]), int(m["s"]))
            plans.append((when, root, stem, m["name"], f"{m['y']}{m['m']}{m['d']}"))
    if not plans:
        return 0
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    store.backup_db(os.path.join(store.DATA_DIR, "backup", f"app-before-names-{stamp}.db"))
    renamed = 0
    for _, root, old_stem, name, day in sorted(plans, key=lambda p: p[0]):
        new_stem = cli.unique_stem(root, f"{day}_{cli.print_name_once(mqtt_watch.clean_print_name(name))}")
        moves = []
        for suffix in ("", "_streamable"):
            for ext in (".mp4", ".avi", ".json"):
                old = os.path.join(root, old_stem + suffix + ext)
                if not os.path.isfile(old):
                    continue
                if suffix and ext == ".avi":
                    continue
                new = os.path.join(root, new_stem + suffix + ext)
                if os.path.exists(new):
                    raise RuntimeError(f"not renaming {old}: {new} exists")
                os.rename(old, new)
                moves.append((old, new))
        for old, new in moves:
            if new.endswith(".json"):
                _rewrite_name(new, old_stem, new_stem)
        store.move_video_files([(o, n) for o, n in moves if not n.endswith(".json")])
        renamed += 1
        log.info("renamed %s -> %s", old_stem, new_stem)
    return renamed


def _rewrite_name(json_path, old_stem, new_stem):
    """Keep the "datei" field in the JSON file equal to the renamed video."""
    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("datei"), str):
            data["datei"] = data["datei"].replace(old_stem, new_stem, 1)
        tmp = json_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, json_path)
    except (OSError, ValueError):
        log.warning("could not update the file name in %s", json_path)


def sync_library():
    """Make the library match the videos folder: index new files, forget deleted ones."""
    known = store.video_paths()
    folders = {cli.printer_folder(p["name"]): p["name"] for p in store.list_printers()}
    seen = set()
    for root, _, files in os.walk(store.VIDEOS_DIR):
        for name in files:
            if not name.lower().endswith(VIDEO_EXTENSIONS) or name.endswith(".converting.mp4"):
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, store.VIDEOS_DIR).replace("\\", "/")
            seen.add(rel)
            if rel not in known:
                folder = rel.split("/")[0] if "/" in rel else ""
                try:
                    index_file(full, folders.get(folder, folder or "unknown"))
                except OSError as e:
                    log.warning("could not index %s: %s", rel, e)
    for rel, video_id in known.items():
        if rel not in seen:
            store.delete_video(video_id)


def video_file(video):
    """Absolute path of a library video, or None when it is outside the videos folder or gone."""
    base = os.path.realpath(store.VIDEOS_DIR)
    full = os.path.realpath(os.path.join(base, video["path"]))
    if not full.startswith(base + os.sep) or not os.path.isfile(full):
        return None
    return full


def thumbnail(video):
    """Path of a JPEG made from the last second of the video (created on first use)."""
    thumb = os.path.join(store.THUMBS_DIR, f"{video['id']}.jpg")
    if os.path.exists(thumb):
        return thumb
    source = video_file(video)
    if not source or not processing.ffmpeg_available():
        return None
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-1", "-i", source,
         "-vf", "scale=480:-2", "-update", "1", "-q:v", "5", thumb],
        capture_output=True)
    return thumb if result.returncode == 0 and os.path.exists(thumb) else None


def remove_video(video):
    """Remove a video from the library. The file itself is deleted only if the app saved it.

    The videos folder can be shared with other programs, so files the app did not save stay.
    """
    source = video_file(video)
    if source and store.is_app_copy(os.path.abspath(source)):
        os.remove(source)
    elif source:
        log.info("file kept (not saved by this app): %s", source)
    thumb = os.path.join(store.THUMBS_DIR, f"{video['id']}.jpg")
    if os.path.exists(thumb):
        os.remove(thumb)
    store.delete_video(video["id"])


# --- watchers ----------------------------------------------------------------

def write_sidecar(dest, printer_name, video, md5):
    """Write the print data next to a saved video, as JSON. No serial number, no access code."""
    info = {
        "drucker": printer_name,
        "datei": os.path.basename(dest),
        "speicher_am_drucker": "intern" if getattr(video, "storage", "") == "internal" else "USB",
        "pfad_am_drucker": video.path,
        "groesse": video.size,
        "md5_am_drucker": md5,
        "gespeichert_am": datetime.now().isoformat(timespec="seconds"),
        "druckname": getattr(video, "model_name", None) or None,
        "dauer_ms": getattr(video, "duration_ms", None),
        "zeit_am_drucker": getattr(video, "time", None) or None,
    }
    side = os.path.splitext(dest)[0] + ".json"
    tmp = side + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2, ensure_ascii=False)
    os.replace(tmp, side)


# Catch-up saves a video only when it is this old and its size did not change in between.
CATCH_UP_MIN_AGE_SECONDS = 600
CATCH_UP_STABLE_SECONDS = 30


class ManagedWorker(cli.PrinterWorker):
    """The command-line watcher, reading its options from the saved settings."""

    def __init__(self, row):
        self.ftp_ok = None
        self.videos_on_printer = None
        self.videos_internal = None   # None = this printer has no file channel
        self.print_tracker = None     # set by Manager.start_printer; used to avoid deleting during a print
        self.is_connected = lambda: False  # set by Manager.start_printer
        self._kept_notified = set()   # local paths already reported as kept, so the hourly retry does not repeat
        printer = {k: row[k] for k in ("name", "ip", "access_code", "serial")}
        out_dir = os.path.join(store.VIDEOS_DIR, cli.printer_folder(row["name"]))
        os.makedirs(out_dir, exist_ok=True)
        super().__init__(printer, out_dir, None, None)

    # Settings can change while the worker runs, so they are read on every use.
    args = property(lambda self: current_args(), lambda self, value: None)
    config = property(lambda self: telegram_config(), lambda self, value: None)

    def printer_names(self):
        """File name -> (print name, finish time) for the videos on the printer.

        Comes from the file channel, so it is empty for printers without one.
        """
        if not self.tunnel_ok:
            return {}
        names = {}
        with self.tunnel() as tunnel:
            for storage in (EXTERNAL, INTERNAL):
                for f in tunnel.list_files("timelapse", storage):
                    stem = os.path.splitext(f["name"])[0]
                    title = mqtt_watch.clean_print_name(f.get("model_name")) if f.get("model_name") else stem
                    when = (datetime.fromtimestamp(f["time"]).isoformat(timespec="seconds")
                            if f.get("time") else None)
                    names[stem] = (title, when)
        return names

    def name_imported_videos(self):
        """Replace the file-name titles of imported videos with their real print names."""
        try:
            for stem, (title, when) in self.printer_names().items():
                if title != stem and when:
                    store.name_imported_video(self.label, stem, title, when)
        except TUNNEL_ERRORS as e:
            log.warning("[%s] could not read the print names from the printer: %s", self.label, e)

    def already_saved(self, video):
        """True if this printer file was saved before and the saved copy is still there."""
        return bool(video.path) and internal_delete.is_saved(
            self.label, video.storage or INTERNAL, video.path, video.size)

    def list_internal_unsaved(self):
        """Internal videos the watcher still has to save. Saved ones are skipped, so none is saved twice."""
        files = self.list_internal()
        if files is None:
            return None
        return [v for v in files if not self.already_saved(v)]

    def download(self, video, dest):
        """Download over the file channel and record where the copy is, for later checks.

        Returns True when the file was saved now, False when it was saved before (by the
        watcher or by catch-up while this one waited for the lock). Nothing is saved twice.
        """
        if not video.path:
            return super().download(video, dest)
        with internal_delete.printer_lock(self.label):
            if self.already_saved(video):  # checked again under the lock, against the fresh record
                log.info("[%s] %s was saved already, not downloaded again", self.label, video.name)
                return False
            with self.tunnel() as tunnel:
                md5, printer_md5 = tunnel.download(video.path, dest, video.size)
            store.record_copy(self.label, video.storage or INTERNAL, video.path, video.size, printer_md5, dest)
            write_sidecar(dest, self.label, video, md5)
        log.info("[%s] downloaded %s over the file channel -> %s", self.label, video.name, dest)
        if (video.storage or INTERNAL) == INTERNAL and store.get_settings()["delete_from_printer"]:
            self.delete_saved_copy(video.path, dest)
        return True

    def settled_since(self, videos, since):
        """Videos finished at or after since, old enough, and not growing any more.

        The printer may still be writing a video right after the print ends, so the size
        must be the same in two listings a little apart.
        """
        now = time.time()
        candidates = [v for v in videos if (v.time or 0) >= since
                      and now - (v.time or 0) >= CATCH_UP_MIN_AGE_SECONDS]
        if not candidates:
            return []
        time.sleep(CATCH_UP_STABLE_SECONDS)
        again = {v.path: v.size for v in (self.list_channel(candidates[0].storage or INTERNAL) or [])}
        return [v for v in candidates if v.path in again and again[v.path] == v.size]

    def import_storage(self, storage, args, on_saved, since=None):
        """Copy the videos of one storage into the library over the file channel.

        With since (epoch seconds), only videos the printer finished at or after that time.
        Returns False on a problem.
        """
        videos = self.list_channel(storage)
        if not videos:
            return videos is not None
        if since is not None:
            videos = self.settled_since(videos, since)
            if not videos:
                return True
        downloaded, ok = [], True
        try:
            with internal_delete.printer_lock(self.label), self.tunnel() as tunnel:
                for video in videos:  # oldest first, so that _2, _3 follow the time of day
                    if video.size == 0 or self.already_saved(video):
                        continue  # empty on the printer, or saved before
                    stem = cli.unique_stem(self.out_dir, cli.video_stem(video, video.stem))
                    dest = os.path.join(self.out_dir, stem + os.path.splitext(video.name)[1])
                    converted = os.path.splitext(dest)[0] + "_streamable.mp4"
                    md5, printer_md5 = tunnel.download(video.path, dest, video.size)
                    store.record_copy(self.label, storage, video.path, video.size, printer_md5, dest)
                    write_sidecar(dest, self.label, video, md5)
                    log.info("[%s] downloaded %s from the %s storage", self.label, video.name, storage)
                    downloaded.append((dest, video.path))
        except TUNNEL_ERRORS as e:
            log.error("[%s] import from the %s storage stopped: %s", self.label, storage, e)
            ok = False
        for path, _printer_path in downloaded:
            converted = os.path.splitext(path)[0] + "_streamable.mp4"
            saved = processing.process_video(path, converted, args, {}, None)
            if saved:
                on_saved(saved)
        # Only after the copies are saved and the lock is free: delete from the internal storage if on.
        if storage == INTERNAL and store.get_settings()["delete_from_printer"]:
            for path, printer_path in downloaded:
                self.delete_saved_copy(printer_path, path)
        return ok

    def delete_saved_copy(self, printer_path, local_path):
        """Deletes one printer video that this app saved, after the same checks as the manual delete.

        Never while the printer is printing. A refused check leaves the video on the printer
        and adds a notification, so nothing is lost silently.
        """
        tracker = self.print_tracker
        state = tracker.state if tracker is not None else None
        if not state:
            log.info("[%s] printer status not known yet, %s stays on the printer", self.label, local_path)
            return False
        if state in mqtt_watch.ACTIVE_STATES:
            log.info("[%s] printer is printing, %s stays on the printer for now", self.label, local_path)
            return False
        if not self.is_connected():
            log.info("[%s] printer not connected, %s stays on the printer for now", self.label, local_path)
            return False
        try:
            internal_delete.delete_one(self.label, self.printer["ip"], self.printer["access_code"], printer_path)
            log.info("[%s] %s deleted from the internal storage after saving", self.label, local_path)
            return True
        except internal_delete.NotDeletable as e:
            self._kept(local_path, e.reason, e.name)
            return False
        except TUNNEL_ERRORS as e:
            log.warning("[%s] %s stays on the printer, connection problem: %s", self.label, local_path, e)
            self._kept(local_path, "connection", local_path)
            return False

    def _kept(self, local_path, reason, name):
        """Logs why a saved video stays on the printer; the notification comes once per video."""
        log.warning("[%s] %s stays on the printer: %s", self.label, local_path, reason)
        if local_path not in self._kept_notified:
            self._kept_notified.add(local_path)
            store.add_notification("internal_delete_kept", self.label, reason=reason, name=name or local_path)

    def retry_internal_deletes(self):
        """Hourly: delete the saved internal videos that were kept earlier, if the printer is idle now.

        Only files that are listed on the printer and have a verified copy are tried, one by one,
        through delete_saved_copy (same checks, same print and connection rules).
        """
        if not store.get_settings()["delete_from_printer"] or not self.tunnel_ok:
            return 0
        try:
            with internal_delete.printer_lock(self.label), self.tunnel() as tunnel:
                listed = internal_delete._listing(tunnel)
        except TUNNEL_ERRORS:
            return 0
        deletable, _skipped = internal_delete._check_listing(self.label, listed)
        done = 0
        for entry in deletable:
            copy = store.get_copy(self.label, INTERNAL, entry["path"])
            if copy and self.delete_saved_copy(entry["path"], copy["local_path"]):
                done += 1
        return done

    def take_snapshot(self):
        before = self.ftp_ok
        self.ftp_ok = super().take_snapshot()
        self.videos_internal = len(self.snapshot_internal) if self.tunnel_ok else None
        self.name_imported_videos()
        if self.ftp_ok:
            self.videos_on_printer = len(self.snapshot)
            if before is False:
                store.add_notification("file_access_restored", self.label)
        elif before is not False:
            store.add_notification("file_access_backup" if self.using_backup else "file_access_failed",
                                   self.label)
        if self.using_backup:
            self.videos_on_printer = len(self.snapshot)
        return self.ftp_ok

    def handle_print_end(self, event):
        self._fetched = False
        super().handle_print_end(event)
        if self._fetched:
            return
        if event.kind != mqtt_watch.COMPLETED and not self.args.save_all_events:
            # Not saved because of the options; still worth telling the user.
            store.add_notification("print_ended", self.label, name=event.print_name, result=event.kind)
        else:
            store.add_notification("video_missing", self.label, name=event.print_name, result=event.kind)

    def video_saved(self, event, path):
        self._fetched = True
        if path:
            index_file(path, self.label, event.print_name, event.kind, store.now_iso())
        store.add_notification("video_saved", self.label, name=event.print_name, result=event.kind)


class Manager:
    """Starts and stops one MQTT client + worker per printer."""

    def __init__(self):
        self.units = {}       # printer id -> SimpleNamespace(worker, client, tracker, connected)
        self.importing = set()

    def start_all(self):
        for row in store.list_printers():
            self.start_printer(row)
        threading.Thread(target=self._catch_up_loop, daemon=True, name="catch-up").start()

    def _catch_up_loop(self):
        """Save finished videos that were missed (app was off, watcher missed the end). First run after 2 minutes, then hourly."""
        since = store.catch_up_since()
        time.sleep(120)
        while True:
            try:
                self.catch_up_now(since)
            except Exception:
                log.exception("catch-up failed")
            try:
                self.retry_deletes()
            except Exception:
                log.exception("retry of deletes failed")
            time.sleep(3600)

    def retry_deletes(self):
        """Deletes kept videos where the printer is idle now. Skips printers that are importing."""
        for row in store.list_printers():
            unit = self.units.get(row["id"])
            if not unit or row["id"] in self.importing:
                continue
            unit.worker.retry_internal_deletes()

    def catch_up_now(self, since):
        """Copy unsaved finished videos from the internal storage. Skips printers that are printing."""
        if not store.get_settings()["catch_up"]:
            return
        for row in store.list_printers():
            unit = self.units.get(row["id"])
            if not unit or row["id"] in self.importing:
                continue
            if unit.tracker.state in mqtt_watch.ACTIVE_STATES:
                log.info("[%s] catch-up later: a print is running", row["name"])
                continue
            saved = []

            def on_saved(path, name=row["name"]):
                index_file(path, name)
                saved.append(path)

            unit.worker.import_storage(INTERNAL, current_args(), on_saved, since=since)
            if saved:
                log.info("[%s] catch-up saved %d video(s)", row["name"], len(saved))
                store.add_notification("import_finished", row["name"], count=len(saved))

    def start_printer(self, row):
        worker = ManagedWorker(row)
        unit = SimpleNamespace(worker=worker, tracker=mqtt_watch.PrintTracker(), connected=False,
                               was_connected=False, client=None)
        worker.print_tracker = unit.tracker
        worker.is_connected = lambda: unit.connected

        def on_connection_change(connected):
            # The printer came back (for example after a restart): if its file
            # service was failing, check it again.
            if connected and unit.was_connected and worker.ftp_ok is False:
                worker.events.put(mqtt_watch.PrintEvent(mqtt_watch.STARTED, ""))
            unit.connected = connected
            unit.was_connected = unit.was_connected or connected

        unit.client = mqtt_watch.start_mqtt(worker.printer, worker.events.put,
                                            on_connection_change, unit.tracker)
        worker.start()
        self.units[row["id"]] = unit

    def stop_printer(self, printer_id):
        unit = self.units.pop(printer_id, None)
        if unit:
            unit.client.disconnect()
            unit.client.loop_stop()
            unit.worker.events.put(None)

    def restart_printer(self, row):
        self.stop_printer(row["id"])
        self.start_printer(row)

    def status(self, row):
        unit = self.units.get(row["id"])
        if not unit:
            return {"mqtt_connected": False}
        tracker, live = unit.tracker, unit.connected
        # Serial and model are found over MQTT; remember them.
        for key, detected in (("serial", unit.worker.printer.get("serial")), ("model", tracker.info.get("model"))):
            if detected and not row[key]:
                store.update_printer(row["id"], **{key: detected})
                row[key] = detected
        return {
            "mqtt_connected": live,
            "state": tracker.state if live else None,
            "print_name": mqtt_watch.clean_print_name(tracker.job_name) if live and tracker.job_name else None,
            "percent": tracker.info.get("percent") if live else None,
            "remaining_minutes": tracker.info.get("remaining_minutes") if live else None,
            "timelapse": tracker.info.get("timelapse") if live else None,
            "ftp_ok": unit.worker.ftp_ok,
            "videos_on_printer": unit.worker.videos_on_printer,
            "videos_internal": unit.worker.videos_internal,
            "file_backup": unit.worker.ftp_ok is False and unit.worker.using_backup,
            "importing": row["id"] in self.importing,
        }

    def note_probe(self, row, probe):
        """Show the result of a manual test on the printer's card, without connecting again."""
        unit = self.units.get(row["id"])
        if unit:
            if probe["ftp"] and unit.worker.ftp_ok is False:
                store.add_notification("file_access_restored", row["name"])
                unit.worker.using_backup = False
            unit.worker.ftp_ok = probe["ftp"]
            if probe["ftp"]:
                unit.worker.videos_on_printer = probe["videos"]
            if probe["videos_internal"] is not None:
                unit.worker.videos_internal = probe["videos_internal"]

    def import_all(self, row):
        """Copy every finished video that is on the printer into the library (like --all)."""
        unit = self.units.get(row["id"])
        if not unit or row["id"] in self.importing:
            return False
        self.importing.add(row["id"])
        name = row["name"]

        def job():
            try:
                log.info("[%s] importing the videos that are on the printer", name)
                args = current_args()
                args.all = True
                saved = []

                def on_saved(path):
                    index_file(path, name)
                    saved.append(path)

                # Old videos are not sent to Telegram: an import would flood the channel.
                ok = cli.download_existing(unit.worker.printer, unit.worker.out_dir, args, {},
                                           only_latest=False, on_saved=on_saved)
                if not ok and unit.worker.tunnel_ok:
                    log.info("[%s] FTP failed; importing the USB videos over the backup file channel", name)
                    ok = unit.worker.import_storage(EXTERNAL, args, on_saved)
                ok = unit.worker.import_storage(INTERNAL, args, on_saved) and ok
                if ok:
                    log.info("[%s] import finished: %d new videos", name, len(saved))
                else:
                    log.error("[%s] import stopped early after %d new videos", name, len(saved))
                store.add_notification("import_finished" if ok else "import_failed", name, count=len(saved))
                unit.worker.take_snapshot()
            except Exception:
                log.exception("[%s] import failed", name)
                store.add_notification("import_failed", name, count=0)
            finally:
                self.importing.discard(row["id"])

        threading.Thread(target=job, daemon=True, name=f"import-{name}").start()
        return True


# --- testing a printer -------------------------------------------------------

def probe_printer(ip, access_code, timeout=8):
    """Try both connections to a printer and report what was found. Changes nothing."""
    found = {"mqtt": False, "ftp": False, "serial": None, "model": None, "state": None,
             "timelapse": None, "videos": None, "videos_internal": None,
             "mqtt_error": None, "ftp_error": None}
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    done = threading.Event()

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            found["mqtt_error"] = f"The printer refused the access code ({reason_code})"
            done.set()
            return
        found["mqtt"] = True
        client.subscribe("device/+/report")

    def on_message(client, userdata, message):
        try:
            if not found["serial"]:
                found["serial"] = message.topic.split("/")[1]
                topic = f"device/{found['serial']}/request"
                client.publish(topic, json.dumps({"info": {"sequence_id": "0", "command": "get_version"}}))
                client.publish(topic, json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))
            data = json.loads(message.payload)
            for module in (data.get("info") or {}).get("module") or []:
                if module.get("name") == "ota" and module.get("product_name"):
                    found["model"] = module["product_name"]
            report = data.get("print") or {}
            if "gcode_state" in report:
                found["state"] = report["gcode_state"]
                ipcam = report.get("ipcam") or {}
                if "timelapse" in ipcam:
                    found["timelapse"] = ipcam["timelapse"] == "enable"
            if found["model"] and found["state"]:
                done.set()
        except Exception:
            pass  # a message we cannot read is not a failed test

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.username_pw_set("bblp", access_code)
    client.tls_set_context(context)
    client.on_connect, client.on_message = on_connect, on_message
    client.connect_timeout = 5
    try:
        client.connect(ip, 8883, keepalive=30)
        client.loop_start()
        done.wait(timeout)
        client.disconnect()
        client.loop_stop()
        if not found["mqtt"] and not found["mqtt_error"]:
            found["mqtt_error"] = "The printer did not answer"
    except (OSError, ValueError) as e:
        found["mqtt_error"] = f"Cannot reach the printer at {ip}: {e}"

    try:
        with PrinterFTP(ip, access_code, timeout=10) as ftp:
            found["videos"] = len(ftp.list_videos())
            found["ftp"] = True
    except FTP_ERRORS as e:
        found["ftp_error"] = str(e)

    if found["mqtt"]:
        # Newer printers also keep videos on internal storage, which FTP does not show.
        # Stays None on printers without the file channel (port 6000).
        try:
            with PrinterTunnel(ip, access_code, timeout=5) as tunnel:
                found["videos_internal"] = len(tunnel.list_files("timelapse", INTERNAL))
        except TUNNEL_ERRORS:
            pass
    return found
