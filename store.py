"""SQLite storage of the web app: users, sessions, settings, printers, videos, activity.

Secrets (printer access codes, serial numbers, the Telegram bot token) are
stored encrypted. The key comes from the TLM_SECRET_KEY environment variable,
or from the file secret.key in the data folder, which is created on first run.
"""
import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken

_HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("TLM_DATA_DIR", os.path.join(_HERE, "data"))
VIDEOS_DIR = os.environ.get("TLM_VIDEOS_DIR", os.path.join(_HERE, "timelapse"))
DB_PATH = os.path.join(DATA_DIR, "app.db")
THUMBS_DIR = os.path.join(DATA_DIR, "thumbs")

ACTIVITY_KEEP = 5000  # older activity rows are removed
NOTIFICATIONS_KEEP = 200

# The options of the watcher. Each one corresponds to a command-line flag of main.py.
DEFAULT_SETTINGS = {
    "save_all_events": False,      # --save-all-events
    "delete_from_printer": False,  # off = --do-not-delete
    "convert": False,              # off = --no-make-streamable
    "use_gpu": False,              # off = --no-gpu
    "upscale": False,              # --upscale
    "speed": 1.0,                  # --speed
    "keep_after_upload": True,     # --keep-after-upload
    "catch_up": True,              # save finished videos missed while the app was not running (hourly, not during a print)
    "telegram_bot_token": "",
    "telegram_channel_id": "",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS printers (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, ip TEXT NOT NULL,
    access_code TEXT NOT NULL, serial TEXT, model TEXT);
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, printer TEXT NOT NULL,
    print_name TEXT NOT NULL, result TEXT NOT NULL, finished_at TEXT NOT NULL,
    size INTEGER NOT NULL, duration REAL);
CREATE INDEX IF NOT EXISTS videos_finished ON videos (finished_at);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, level TEXT NOT NULL,
    printer TEXT, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS printer_copies (
    id INTEGER PRIMARY KEY, printer TEXT NOT NULL, storage TEXT NOT NULL, printer_path TEXT NOT NULL,
    printer_size INTEGER NOT NULL, printer_md5 TEXT NOT NULL, local_path TEXT NOT NULL,
    saved_at TEXT NOT NULL, UNIQUE (printer, storage, printer_path));
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL,
    printer TEXT, data TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0);
"""


@contextlib.contextmanager
def db():
    """One short-lived connection per operation; safe to use from any thread."""
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(THUMBS_DIR, exist_ok=True)
    os.makedirs(VIDEOS_DIR, exist_ok=True)
    _cipher()  # creates the key file on first run
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        rewritten = _encrypt_existing(conn)
    if rewritten:
        # SQLite keeps old row contents in unused pages and in the write-ahead
        # log; rebuild the file so the clear text is really gone from the disk.
        conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()


# --- encryption of secrets ---------------------------------------------------

ENCRYPTED = "enc:v1:"
SECRET_SETTINGS = ("telegram_bot_token",)
_cipher_instance = None


def _cipher():
    global _cipher_instance
    if _cipher_instance is None:
        passphrase = os.environ.get("TLM_SECRET_KEY")
        if passphrase:
            key = base64.urlsafe_b64encode(hashlib.sha256(passphrase.encode()).digest())
        else:
            key_path = os.path.join(DATA_DIR, "secret.key")
            if not os.path.exists(key_path):
                with open(key_path, "wb") as f:
                    f.write(Fernet.generate_key())
                try:
                    os.chmod(key_path, 0o600)
                except OSError:
                    pass  # not supported on this file system
            with open(key_path, "rb") as f:
                key = f.read().strip()
        _cipher_instance = Fernet(key)
    return _cipher_instance


def encrypt(text):
    """Encrypt a secret for storage. Empty values stay as they are."""
    if not text or text.startswith(ENCRYPTED):
        return text
    return ENCRYPTED + _cipher().encrypt(text.encode()).decode()


def decrypt(value):
    """The clear text of a stored secret; '' when the key no longer matches."""
    if not value or not value.startswith(ENCRYPTED):
        return value
    try:
        return _cipher().decrypt(value[len(ENCRYPTED):].encode()).decode()
    except InvalidToken:
        return ""


def _encrypt_existing(conn):
    """Encrypt secrets that an older version of the app stored as clear text.

    Returns True when something had to be rewritten.
    """
    rewritten = False
    for row in conn.execute("SELECT id, access_code, serial FROM printers").fetchall():
        code, serial = encrypt(row["access_code"]), encrypt(row["serial"])
        if (code, serial) != (row["access_code"], row["serial"]):
            conn.execute("UPDATE printers SET access_code = ?, serial = ? WHERE id = ?",
                         (code, serial, row["id"]))
            rewritten = True
    for key in SECRET_SETTINGS:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row and encrypt(json.loads(row["value"])) != json.loads(row["value"]):
            conn.execute("UPDATE settings SET value = ? WHERE key = ?",
                         (json.dumps(encrypt(json.loads(row["value"]))), key))
            rewritten = True
    # Older versions wrote the serial number into the activity log.
    deleted = conn.execute("DELETE FROM activity WHERE message LIKE 'detected serial number %'")
    return rewritten or deleted.rowcount > 0


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


# --- users and sessions ------------------------------------------------------

def _hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def has_user():
    with db() as conn:
        return conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def create_user(username, password):
    with db() as conn:
        cur = conn.execute("INSERT INTO users (username, password_hash) VALUES (?, ?)",
                           (username, _hash_password(password)))
        return cur.lastrowid


def check_login(username, password):
    """Returns the user id, or None when the name or password is wrong."""
    with db() as conn:
        row = conn.execute("SELECT id, password_hash FROM users WHERE username = ?",
                           (username,)).fetchone()
    if not row:
        return None
    _, salt_hex, _ = row["password_hash"].split("$")
    expected = _hash_password(password, bytes.fromhex(salt_hex))
    return row["id"] if hmac.compare_digest(expected, row["password_hash"]) else None


def set_password(user_id, password):
    with db() as conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                     (_hash_password(password), user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def create_session(user_id):
    token = secrets.token_urlsafe(32)
    with db() as conn:
        conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
                     (token, user_id, now_iso()))
    return token


def session_user(token):
    if not token:
        return None
    with db() as conn:
        row = conn.execute(
            "SELECT users.id, users.username FROM sessions JOIN users ON users.id = sessions.user_id "
            "WHERE sessions.token = ?", (token,)).fetchone()
    return dict(row) if row else None


def delete_session(token):
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


# --- settings ----------------------------------------------------------------

def get_settings():
    settings = dict(DEFAULT_SETTINGS)
    with db() as conn:
        for row in conn.execute("SELECT key, value FROM settings"):
            if row["key"] in settings:
                settings[row["key"]] = json.loads(row["value"])
    for key in SECRET_SETTINGS:
        settings[key] = decrypt(settings[key])
    return settings


def catch_up_since():
    """Epoch seconds from which catch-up saves videos: the first start of the app.

    Videos finished before that are not saved automatically, so a new install does not
    copy the whole backlog of the printer.
    """
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'catch_up_since'").fetchone()
        if row is None:
            conn.execute("INSERT INTO settings (key, value) VALUES ('catch_up_since', ?)",
                         (json.dumps(now_iso()),))
            value = now_iso()
        else:
            value = json.loads(row["value"])
    return datetime.fromisoformat(value).timestamp()


def update_settings(changes):
    with db() as conn:
        for key, value in changes.items():
            if key in SECRET_SETTINGS:
                value = encrypt(value)
            if key in DEFAULT_SETTINGS:
                conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                             (key, json.dumps(value)))


# --- printers ----------------------------------------------------------------

PRINTER_SECRETS = ("access_code", "serial")


def _printer(row):
    """A printer row with its secrets in clear text, for the code that connects to it."""
    printer = dict(row)
    for key in PRINTER_SECRETS:
        printer[key] = decrypt(printer[key])
    return printer


def list_printers():
    with db() as conn:
        return [_printer(r) for r in conn.execute("SELECT * FROM printers ORDER BY name COLLATE NOCASE")]


def get_printer(printer_id):
    with db() as conn:
        row = conn.execute("SELECT * FROM printers WHERE id = ?", (printer_id,)).fetchone()
    return _printer(row) if row else None


def add_printer(name, ip, access_code, serial=None, model=None):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO printers (name, ip, access_code, serial, model) VALUES (?, ?, ?, ?, ?)",
            (name, ip, encrypt(access_code), encrypt(serial or None), model or None))
        return cur.lastrowid


def update_printer(printer_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in ("name", "ip", "access_code", "serial", "model")}
    if not allowed:
        return
    for key in PRINTER_SECRETS:
        if key in allowed:
            allowed[key] = encrypt(allowed[key])
    with db() as conn:
        old = conn.execute("SELECT name FROM printers WHERE id = ?", (printer_id,)).fetchone()
        sets = ", ".join(f"{k} = ?" for k in allowed)
        conn.execute(f"UPDATE printers SET {sets} WHERE id = ?", (*allowed.values(), printer_id))
        if old and "name" in allowed and allowed["name"] != old["name"]:
            conn.execute("UPDATE videos SET printer = ? WHERE printer = ?", (allowed["name"], old["name"]))


def delete_printer(printer_id):
    with db() as conn:
        conn.execute("DELETE FROM printers WHERE id = ?", (printer_id,))


# --- videos ------------------------------------------------------------------

def upsert_video(path, printer, print_name, result, finished_at, size, duration):
    with db() as conn:
        conn.execute(
            "INSERT INTO videos (path, printer, print_name, result, finished_at, size, duration) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET printer = excluded.printer, "
            "print_name = excluded.print_name, result = excluded.result, "
            "finished_at = excluded.finished_at, size = excluded.size, duration = excluded.duration",
            (path, printer, print_name, result, finished_at, size, duration))


def video_paths():
    with db() as conn:
        return {r["path"]: r["id"] for r in conn.execute("SELECT id, path FROM videos")}


def get_video(video_id):
    with db() as conn:
        row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
    return dict(row) if row else None


def backup_db(dest):
    """Copy the whole database to dest (SQLite backup API). Raises if that fails."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    src = sqlite3.connect(DB_PATH, timeout=15)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()


def move_video_files(moves):
    """Follow renamed files in the database. moves: (old absolute path, new absolute path)."""
    with db() as conn:
        for old, new in moves:
            rel_old = os.path.relpath(old, VIDEOS_DIR).replace("\\", "/")
            rel_new = os.path.relpath(new, VIDEOS_DIR).replace("\\", "/")
            conn.execute("UPDATE videos SET path = ? WHERE path = ?", (rel_new, rel_old))
            conn.execute("UPDATE printer_copies SET local_path = ? WHERE local_path = ?", (new, old))


def delete_video(video_id):
    with db() as conn:
        conn.execute("DELETE FROM videos WHERE id = ?", (video_id,))


# --- copies of printer files ---------------------------------------------------
# Where each file from the printer's internal storage was saved, and the MD5 the
# printer reported for it. Deleting on the printer checks against this record,
# so it does not rely on file names, which can change.

def record_copy(printer, storage, printer_path, printer_size, printer_md5, local_path):
    """Record where a printer file was saved. printer_md5 is "" if the printer did not report one."""
    with db() as conn:
        conn.execute(
            "INSERT INTO printer_copies (printer, storage, printer_path, printer_size, printer_md5, local_path, saved_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(printer, storage, printer_path) DO UPDATE SET "
            "printer_size = excluded.printer_size, printer_md5 = excluded.printer_md5, "
            "local_path = excluded.local_path, saved_at = excluded.saved_at",
            (printer, storage, printer_path, printer_size, printer_md5 or "", local_path, now_iso()))


def is_app_copy(local_path):
    """True if the app itself downloaded this local file. Only such files may be deleted."""
    with db() as conn:
        row = conn.execute("SELECT 1 FROM printer_copies WHERE local_path = ?", (local_path,)).fetchone()
    return row is not None


def get_copy(printer, storage, printer_path):
    with db() as conn:
        row = conn.execute("SELECT * FROM printer_copies WHERE printer = ? AND storage = ? AND printer_path = ?",
                           (printer, storage, printer_path)).fetchone()
    return dict(row) if row else None


SORTS = {
    "newest": "finished_at DESC, id DESC",
    "oldest": "finished_at ASC, id ASC",
    "largest": "size DESC",
    "name": "print_name COLLATE NOCASE ASC, finished_at DESC",
}


def _video_filter(q=None, printer=None, result=None, date_from=None, date_to=None, ids=None):
    where, params = [], []
    if ids is not None:
        where.append(f"id IN ({','.join('?' * len(ids))})")
        params += ids
    if q:
        where.append("print_name LIKE ? ESCAPE '\\'")
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{escaped}%")
    if printer:
        where.append("printer = ?")
        params.append(printer)
    if result:
        where.append("result = ?")
        params.append(result)
    if date_from:
        where.append("finished_at >= ?")
        params.append(date_from)
    if date_to:
        where.append("finished_at <= ?")
        params.append(date_to + "T23:59:59")
    return (" WHERE " + " AND ".join(where)) if where else "", params


def query_videos(sort="newest", limit=60, offset=0, **filters):
    where, params = _video_filter(**filters)
    order = SORTS.get(sort, SORTS["newest"])
    with db() as conn:
        rows = conn.execute(f"SELECT * FROM videos{where} ORDER BY {order} LIMIT ? OFFSET ?",
                            (*params, limit, offset)).fetchall()
        totals = conn.execute(f"SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS bytes FROM videos{where}",
                              params).fetchone()
        all_count = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
    return {"videos": [dict(r) for r in rows], "matching": totals["n"],
            "matching_bytes": totals["bytes"], "total": all_count}


def video_counts_by_printer():
    with db() as conn:
        return {r["printer"]: r["n"] for r in
                conn.execute("SELECT printer, COUNT(*) AS n FROM videos GROUP BY printer")}


# --- activity ----------------------------------------------------------------

def add_activity(level, printer, message):
    with db() as conn:
        cur = conn.execute("INSERT INTO activity (ts, level, printer, message) VALUES (?, ?, ?, ?)",
                           (now_iso(), level, printer, message))
        if cur.lastrowid % 200 == 0:
            conn.execute("DELETE FROM activity WHERE id <= ?", (cur.lastrowid - ACTIVITY_KEEP,))


def query_activity(printer=None, problems_only=False, q=None, limit=200):
    where, params = [], []
    if printer:
        where.append("printer = ?")
        params.append(printer)
    if problems_only:
        where.append("level IN ('warning', 'error')")
    if q:
        where.append("message LIKE ?")
        params.append(f"%{q}%")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with db() as conn:
        rows = conn.execute(f"SELECT * FROM activity{clause} ORDER BY id DESC LIMIT ?",
                            (*params, limit)).fetchall()
    return [dict(r) for r in rows]


# --- notifications -----------------------------------------------------------
# Important events for the user. The UI builds the text from kind + data, so it
# can show it in the user's language.

def add_notification(kind, printer=None, **data):
    with db() as conn:
        cur = conn.execute("INSERT INTO notifications (ts, kind, printer, data) VALUES (?, ?, ?, ?)",
                           (now_iso(), kind, printer, json.dumps(data)))
        conn.execute("DELETE FROM notifications WHERE id <= ?", (cur.lastrowid - NOTIFICATIONS_KEEP,))


def list_notifications(limit=50):
    with db() as conn:
        rows = conn.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        unread = conn.execute("SELECT COUNT(*) FROM notifications WHERE read = 0").fetchone()[0]
    items = [{**dict(r), "data": json.loads(r["data"]), "read": bool(r["read"])} for r in rows]
    return {"items": items, "unread": unread}


def mark_notifications_read():
    with db() as conn:
        conn.execute("UPDATE notifications SET read = 1 WHERE read = 0")


def clear_notifications():
    with db() as conn:
        conn.execute("DELETE FROM notifications")


def name_imported_video(printer, file_stem, print_name, finished_at):
    """Give an imported video its real print name (it was indexed under its file name)."""
    with db() as conn:
        conn.execute(
            "UPDATE videos SET print_name = ?, finished_at = ? WHERE printer = ? AND result = 'imported' "
            "AND print_name IN (?, ?)",
            (print_name, finished_at, printer, file_stem, file_stem + "_streamable"))
