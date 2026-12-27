"""Web app: REST API + the built React UI.

Run with:  uvicorn webapp:app --host 0.0.0.0 --port 8080
"""
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from datetime import date
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

import internal_delete
import service
import store
from tunnel_client import TunnelError

log = logging.getLogger("timelapse.web")

_HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.environ.get("TLM_STATIC_DIR", os.path.join(_HERE, "frontend", "dist"))
# An existing config.json of the command-line tool; its printers are offered in the setup wizard.
IMPORT_CONFIG = os.environ.get("TLM_IMPORT_CONFIG", os.path.join(_HERE, "config.json"))
COOKIE = "tlm_session"

manager = service.Manager()


@asynccontextmanager
async def lifespan(app):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    store.init()
    try:
        renamed = service.migrate_names()
        if renamed:
            logging.getLogger("timelapse.service").info("renamed %d saved video(s) to the new names", renamed)
    except Exception:
        logging.getLogger("timelapse.service").exception("renaming the saved videos stopped; nothing else changed")
    service.capture_activity()
    service.remove_leftovers()
    threading.Thread(target=service.sync_library, daemon=True).start()
    manager.start_all()
    yield


app = FastAPI(title="Timelapse Manager", lifespan=lifespan, docs_url=None, redoc_url=None)


# --- helpers -----------------------------------------------------------------

def current_user(request: Request):
    user = store.session_user(request.cookies.get(COOKIE))
    if not user:
        raise HTTPException(401, "Not logged in")
    return user


def user_or_setup(request: Request):
    """Allowed for a logged-in user, and for anyone while the first-run setup is not done."""
    if store.has_user():
        return current_user(request)
    return None


def start_session(response: Response, user_id, request: Request):
    # Behind an HTTPS proxy the request arrives as http inside; uvicorn then sets the scheme
    # from X-Forwarded-Proto (see Dockerfile), so the cookie is marked Secure there.
    response.set_cookie(COOKIE, store.create_session(user_id), httponly=True,
                        samesite="lax", max_age=30 * 86400, secure=request.url.scheme == "https")


def config_printers():
    """Printers of an existing command-line config.json (may be empty)."""
    try:
        with open(IMPORT_CONFIG, encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, ValueError):
        return []
    printers = config.get("printers") or []
    if not printers and config.get("printer_ip"):
        printers = [{"ip": config["printer_ip"], "access_code": config.get("access_code"),
                     "serial": config.get("serial")}]
    return [p for p in printers if isinstance(p, dict) and p.get("ip") and p.get("access_code")]


def config_printer(ip):
    return next((p for p in config_printers() if p["ip"] == ip), {})


def public_probe(probe):
    """A test result as the UI sees it: without the serial number."""
    return {k: v for k, v in probe.items() if k != "serial"}


def public_settings():
    """The options as the UI sees them: without the Telegram token, only whether one is saved."""
    settings = store.get_settings()
    settings["telegram_bot_token_set"] = bool(settings["telegram_bot_token"])
    settings["telegram_bot_token"] = ""
    return settings


def public_printer(row, counts=None):
    """A printer as the UI sees it: never with the access code."""
    status = manager.status(row)  # may fill in the row's serial and model
    out = {k: row[k] for k in ("id", "name", "ip", "model")}
    out["status"] = status
    if counts is not None:
        out["saved_videos"] = counts.get(row["name"], 0)
    return out


def get_printer_or_404(printer_id):
    row = store.get_printer(printer_id)
    if not row:
        raise HTTPException(404, "Printer not found")
    return row


# --- session and setup -------------------------------------------------------

class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class PrinterIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    ip: str = Field(min_length=1, max_length=255)
    access_code: str = Field(default="", max_length=64)
    model: Optional[str] = None
    from_config: bool = False   # take the access code from the existing config.json
    force: bool = False         # add even when the printer cannot be reached


class SetupBody(Credentials):
    printers: list[PrinterIn] = []
    settings: dict = {}


@app.get("/api/state")
def state(request: Request):
    return {
        "setup_required": not store.has_user(),
        "user": store.session_user(request.cookies.get(COOKIE)),
        "videos_dir": store.VIDEOS_DIR,
    }


@app.get("/api/health")
def health():
    rows = store.list_printers()
    return {"status": "ok", "printers": len(rows),
            "connected": sum(1 for r in rows if manager.status(r).get("mqtt_connected"))}


@app.get("/api/setup/defaults")
def setup_defaults():
    if store.has_user():
        raise HTTPException(403, "Setup is already done")
    return {
        "printers": [{"name": p.get("name") or f"printer{i}", "ip": p["ip"], "from_config": True}
                     for i, p in enumerate(config_printers(), 1)],
        "settings": {k: v for k, v in store.DEFAULT_SETTINGS.items() if k not in store.SECRET_SETTINGS},
        "videos_dir": store.VIDEOS_DIR,
    }


@app.post("/api/setup")
def setup(body: SetupBody, response: Response, request: Request):
    if store.has_user():
        raise HTTPException(409, "Setup is already done")
    if len(body.password) < 8:
        raise HTTPException(422, "The password needs at least 8 characters")
    names = [p.name.strip() for p in body.printers]
    if len(set(names)) != len(names):
        raise HTTPException(422, "Printer names must be different")
    user_id = store.create_user(body.username.strip(), body.password)
    store.update_settings(clean_settings(body.settings))
    for p in body.printers:
        from_file = config_printer(p.ip.strip()) if p.from_config else {}
        code = p.access_code or from_file.get("access_code", "")
        if not code:
            continue
        printer_id = store.add_printer(p.name.strip(), p.ip.strip(), code, from_file.get("serial"), p.model)
        manager.start_printer(store.get_printer(printer_id))
    start_session(response, user_id, request)
    log.info("setup finished: user '%s', %d printers", body.username.strip(), len(body.printers))
    return {"ok": True}


@app.post("/api/login")
def login(body: Credentials, response: Response, request: Request):
    user_id = store.check_login(body.username.strip(), body.password)
    if not user_id:
        time.sleep(0.7)  # slows down password guessing
        raise HTTPException(401, "Wrong user name or password")
    start_session(response, user_id, request)
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    store.delete_session(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE)
    return {"ok": True}


class PasswordChange(BaseModel):
    current: str
    new: str = Field(min_length=8, max_length=256)


@app.post("/api/account/password")
def change_password(body: PasswordChange, response: Response, request: Request, user=Depends(current_user)):
    if not store.check_login(user["username"], body.current):
        raise HTTPException(422, "The current password is wrong")
    store.set_password(user["id"], body.new)
    start_session(response, user["id"], request)
    return {"ok": True}


# --- printers ----------------------------------------------------------------

class TestBody(BaseModel):
    id: Optional[int] = None
    ip: Optional[str] = None
    access_code: str = ""
    from_config: bool = False


@app.post("/api/printers/test")
def test_printer(body: TestBody, _=Depends(user_or_setup)):
    row = None
    if body.id is not None:
        row = get_printer_or_404(body.id)
        ip, code = row["ip"], row["access_code"]
    else:
        ip = (body.ip or "").strip()
        code = body.access_code or (config_printer(ip).get("access_code", "") if body.from_config else "")
    if not ip or not code:
        raise HTTPException(422, "IP address and access code are needed")
    probe = service.probe_printer(ip, code)
    if row:
        manager.note_probe(row, probe)
    return public_probe(probe)


@app.get("/api/printers")
def printers(_=Depends(current_user)):
    counts = store.video_counts_by_printer()
    return [public_printer(row, counts) for row in store.list_printers()]


@app.post("/api/printers")
def add_printer(body: PrinterIn, _=Depends(current_user)):
    probe = service.probe_printer(body.ip.strip(), body.access_code)
    if not probe["mqtt"] and not body.force:
        raise HTTPException(422, {"message": probe["mqtt_error"], "probe": public_probe(probe)})
    try:
        printer_id = store.add_printer(body.name.strip(), body.ip.strip(), body.access_code,
                                       probe["serial"], probe["model"] or body.model)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "A printer with this name already exists")
    row = store.get_printer(printer_id)
    manager.start_printer(row)
    log.info("[%s] printer added (%s)", row["name"], row["model"] or row["ip"])
    return {"printer": public_printer(row), "probe": public_probe(probe)}


class PrinterEdit(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    ip: str = Field(min_length=1, max_length=255)
    access_code: str = Field(default="", max_length=64)  # empty = keep the saved one


@app.put("/api/printers/{printer_id}")
def edit_printer(printer_id: int, body: PrinterEdit, _=Depends(current_user)):
    row = get_printer_or_404(printer_id)
    changes = {"name": body.name.strip(), "ip": body.ip.strip()}
    if body.access_code:
        changes["access_code"] = body.access_code
    if changes["ip"] != row["ip"]:
        changes.update(serial=None, model=None)  # may be a different printer now
    try:
        store.update_printer(printer_id, **changes)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "A printer with this name already exists")
    row = store.get_printer(printer_id)
    manager.restart_printer(row)
    log.info("[%s] printer settings changed", row["name"])
    return public_printer(row)


@app.delete("/api/printers/{printer_id}")
def remove_printer(printer_id: int, _=Depends(current_user)):
    row = get_printer_or_404(printer_id)
    manager.stop_printer(printer_id)
    store.delete_printer(printer_id)
    log.info("[%s] printer removed (its saved videos are kept)", row["name"])
    return {"ok": True}


@app.post("/api/printers/{printer_id}/import")
def import_printer_videos(printer_id: int, _=Depends(current_user)):
    row = get_printer_or_404(printer_id)
    if not manager.import_all(row):
        raise HTTPException(409, "An import is already running for this printer")
    return {"ok": True}


class InternalDeleteBody(BaseModel):
    count: int


@app.get("/api/printers/{printer_id}/internal-delete")
def internal_delete_preview(printer_id: int, _=Depends(current_user)):
    """What could be deleted from the printer's internal storage. Deletes nothing."""
    row = get_printer_or_404(printer_id)
    try:
        return internal_delete.preview(row["name"], row["ip"], row["access_code"])
    except (OSError, EOFError, ValueError, TunnelError) as e:
        raise HTTPException(502, f"The printer could not be read: {e}")


@app.post("/api/printers/{printer_id}/internal-delete")
def internal_delete_run(printer_id: int, body: InternalDeleteBody, _=Depends(current_user)):
    """Delete the verified files. body.count must match the current preview."""
    row = get_printer_or_404(printer_id)
    try:
        result = internal_delete.delete_verified(row["name"], row["ip"], row["access_code"], body.count)
    except internal_delete.CountChanged as e:
        raise HTTPException(409, str(e))
    except (OSError, EOFError, ValueError, TunnelError) as e:
        raise HTTPException(502, f"The printer could not be read: {e}")
    return result


class InternalDeleteOneBody(BaseModel):
    path: str
    count: int


@app.post("/api/printers/{printer_id}/internal-delete-one")
def internal_delete_one_run(printer_id: int, body: InternalDeleteOneBody, _=Depends(current_user)):
    """Delete exactly one verified file, named by its path on the printer. count must be 1."""
    if body.count != 1 or not body.path.strip():
        raise HTTPException(400, "Genau ein Video muss bestätigt werden.")
    row = get_printer_or_404(printer_id)
    try:
        return internal_delete.delete_one(row["name"], row["ip"], row["access_code"], body.path)
    except internal_delete.NotDeletable as e:
        raise HTTPException(409, {"reason": e.reason, "name": e.name})
    except (OSError, EOFError, ValueError, TunnelError) as e:
        raise HTTPException(502, f"The printer could not be read: {e}")


# --- videos ------------------------------------------------------------------

def video_filters(q: str = "", printer: str = "", result: str = "",
                  date_from: str = "", date_to: str = ""):
    return {"q": q.strip() or None, "printer": printer or None, "result": result or None,
            "date_from": date_from or None, "date_to": date_to or None}


@app.get("/api/videos")
def videos(filters=Depends(video_filters), sort: str = "newest", limit: int = 60, offset: int = 0,
           _=Depends(current_user)):
    return store.query_videos(sort=sort, limit=max(1, min(limit, 200)), offset=max(0, offset), **filters)


@app.get("/api/videos/zip")
def videos_zip(ids: str = "", filters=Depends(video_filters), _=Depends(current_user)):
    """Download several videos as one ZIP: the given ids, or everything that matches the filters."""
    if ids:
        try:
            filters = {"ids": [int(x) for x in ids.split(",") if x]}
        except ValueError:
            raise HTTPException(422, "Bad ids")
    rows = store.query_videos(limit=100000, **filters)["videos"]
    files = [(row, service.video_file(row)) for row in rows]
    files = [(row, path) for row, path in files if path]
    if not files:
        raise HTTPException(404, "No videos to download")
    tmp_dir = os.path.join(store.DATA_DIR, "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    fd, zip_path = tempfile.mkstemp(suffix=".zip", dir=tmp_dir)
    os.close(fd)
    # Videos are already compressed, so they are only stored in the ZIP.
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as archive:
        for row, path in files:
            archive.write(path, arcname=row["path"])
    return FileResponse(zip_path, media_type="application/zip",
                        filename=f"timelapses_{date.today().isoformat()}.zip",
                        background=BackgroundTask(os.remove, zip_path))


def get_video_or_404(video_id):
    row = store.get_video(video_id)
    if not row:
        raise HTTPException(404, "Video not found")
    return row


@app.get("/api/videos/{video_id}/file")
def video_download(video_id: int, download: int = 0, _=Depends(current_user)):
    row = get_video_or_404(video_id)
    path = service.video_file(row)
    if not path:
        raise HTTPException(404, "The video file is missing")
    name = os.path.basename(path)
    media = "video/mp4" if name.lower().endswith(".mp4") else "video/x-msvideo"
    return FileResponse(path, media_type=media, filename=name,
                        content_disposition_type="attachment" if download else "inline")


@app.get("/api/videos/{video_id}/thumb")
def video_thumb(video_id: int, _=Depends(current_user)):
    thumb = service.thumbnail(get_video_or_404(video_id))
    if not thumb:
        raise HTTPException(404, "No thumbnail")
    return FileResponse(thumb, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.delete("/api/videos/{video_id}")
def video_delete(video_id: int, _=Depends(current_user)):
    row = get_video_or_404(video_id)
    service.remove_video(row)
    log.info("[%s] video deleted from the library: %s", row["printer"], os.path.basename(row["path"]))
    return {"ok": True}


@app.post("/api/library/rescan")
def rescan(_=Depends(current_user)):
    service.sync_library()
    return {"ok": True}


# --- notifications -----------------------------------------------------------

@app.get("/api/notifications")
def notifications(limit: int = 50, _=Depends(current_user)):
    return store.list_notifications(max(1, min(limit, 200)))


@app.post("/api/notifications/read")
def notifications_read(_=Depends(current_user)):
    store.mark_notifications_read()
    return {"ok": True}


@app.delete("/api/notifications")
def notifications_clear(_=Depends(current_user)):
    store.clear_notifications()
    return {"ok": True}


# --- activity and settings ---------------------------------------------------

@app.get("/api/activity")
def activity(printer: str = "", problems: int = 0, q: str = "", limit: int = 200,
             _=Depends(current_user)):
    return store.query_activity(printer or None, bool(problems), q.strip() or None,
                                max(1, min(limit, 1000)))


def clean_settings(changes):
    """Keep only known settings, with the right types."""
    out = {}
    for key, default in store.DEFAULT_SETTINGS.items():
        if key not in changes:
            continue
        value = changes[key]
        if isinstance(default, bool):
            out[key] = bool(value)
        elif isinstance(default, float):
            try:
                out[key] = min(4.0, max(0.05, float(value)))
            except (TypeError, ValueError):
                raise HTTPException(422, f"{key} must be a number")
        else:
            out[key] = str(value).strip()
    return out


@app.get("/api/settings")
def get_settings(_=Depends(current_user)):
    return public_settings()


@app.put("/api/settings")
def put_settings(changes: dict, user=Depends(current_user)):
    cleaned = clean_settings(changes)
    # The token is never sent to the browser, so an empty one means "keep the saved token".
    if not cleaned.get("telegram_bot_token"):
        cleaned.pop("telegram_bot_token", None)
    if changes.get("telegram_bot_token_clear"):
        cleaned["telegram_bot_token"] = ""
    before = store.get_settings()
    # Only values that really change are saved, so an old open page cannot switch others back.
    cleaned = {k: v for k, v in cleaned.items() if before.get(k) != v}
    # Turning on deletion from the printer needs an explicit confirmation.
    if cleaned.get("delete_from_printer") and not before.get("delete_from_printer"):
        if not changes.get("confirm_delete_from_printer"):
            raise HTTPException(409, "Löschen vom Drucker einschalten braucht eine Bestätigung.")
    if cleaned:
        store.update_settings(cleaned)
        who = user.get("username", "angemeldet") if isinstance(user, dict) else "angemeldet"
        for k, v in cleaned.items():
            if k in store.SECRET_SETTINGS:
                log.info("Einstellung geändert: %s (Benutzer %s)", k, who)
            else:
                log.info("Einstellung geändert: %s: %s -> %s (Benutzer %s)", k, before.get(k), v, who)
    return public_settings()


class TelegramTest(BaseModel):
    telegram_bot_token: str = Field(default="", max_length=256)  # empty = the saved token
    telegram_channel_id: str = Field(default="", max_length=128)


@app.post("/api/telegram/test")
def telegram_test(body: TelegramTest, _=Depends(current_user)):
    """Check the token and channel typed in the form (they do not have to be saved yet)."""
    import processing
    token = body.telegram_bot_token.strip() or store.get_settings()["telegram_bot_token"]
    if not token:
        raise HTTPException(422, "A bot token is needed")
    return processing.check_telegram(token, body.telegram_channel_id)


# --- the React UI ------------------------------------------------------------

class UIFiles(StaticFiles):
    """The built UI. The page itself is checked with the server on every visit,
    so the browser never keeps showing an old version after an update; the files
    under assets/ have a new name on every build and can be kept."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if not path.startswith("assets"):
            response.headers["Cache-Control"] = "no-cache"
        return response


if os.path.isdir(STATIC_DIR):
    app.mount("/", UIFiles(directory=STATIC_DIR, html=True), name="ui")
