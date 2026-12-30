"""Delete timelapses from a printer's internal storage, but only copies that are verified.

A file is deleted from the printer only when all of these hold:

- the app saved it from this printer's internal storage (store.printer_copies),
- the printer reported an MD5 for it when it was saved (otherwise it cannot be checked),
- the printer still lists it with the same path and size,
- the saved copy is still on disk, inside the videos folder,
- the saved copy has the same size and the same MD5 the printer reported when it was saved.

Nothing is deleted automatically here. The web app first shows a preview, and the
user confirms the exact number. The delete only runs if that number still matches.

Reasons are identifiers (REASONS below); the web app translates them.
"""
import hashlib
import logging
import os
import threading

import store
from tunnel_client import INTERNAL, PrinterTunnel, TunnelError

log = logging.getLogger("internal_delete")

STORAGE = INTERNAL  # only the internal storage is handled here

REASONS = {
    "no_copy": "no saved copy recorded",
    "no_printer_md5": "the printer did not report a checksum when the copy was saved",
    "size_changed": "size on the printer changed since the copy was saved",
    "copy_outside_folder": "saved copy is outside the videos folder",
    "copy_missing": "saved copy is missing",
    "copy_size": "saved copy has a different size",
    "copy_md5": "saved copy does not match the printer's checksum",
    "still_listed": "still on the printer after the delete",
    "refused": "the printer refused the delete",
    "connection": "connection to the printer failed",
    "unexpected_loss": "another file that was not to be deleted is gone, batch stopped",
}

_locks = {}
_locks_guard = threading.Lock()


class CountChanged(Exception):
    """The number of deletable files is not the number the user confirmed."""

    def __init__(self, found):
        super().__init__(f"The number of deletable files is now {found}. Please check again.")
        self.found = found


def printer_lock(printer_name):
    """One lock per printer. Downloads and deletes share it, so they never overlap."""
    with _locks_guard:
        return _locks.setdefault(printer_name, threading.Lock())


def _md5_of_file(path):
    digest = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _inside_videos_folder(path):
    base = os.path.abspath(store.VIDEOS_DIR)
    return os.path.commonpath([base, os.path.abspath(path)]) == base


def _copy_check(printer_name, entry):
    """Returns (local path, "") if the entry may be deleted, else (None, reason id)."""
    copy = store.get_copy(printer_name, STORAGE, entry["path"])
    if not copy:
        return None, "no_copy"
    if not copy["printer_md5"]:
        return None, "no_printer_md5"
    if copy["printer_size"] != entry.get("size"):
        return None, "size_changed"
    local = copy["local_path"]
    if not _inside_videos_folder(local):
        return None, "copy_outside_folder"
    if not os.path.isfile(local):
        return None, "copy_missing"
    if os.path.getsize(local) != copy["printer_size"]:
        return None, "copy_size"
    if _md5_of_file(local) != copy["printer_md5"]:
        return None, "copy_md5"
    return local, ""


def _check_listing(printer_name, listed):
    deletable, skipped = [], []
    for entry in listed:
        if not entry.get("path") or not entry.get("name"):
            continue
        local, reason = _copy_check(printer_name, entry)
        if local:
            deletable.append(entry)
        else:
            skipped.append({"name": entry["name"], "reason": reason})
    return deletable, skipped


def is_saved(printer_name, storage, printer_path, printer_size):
    """True if this printer file was saved before and the saved copy is still on disk with the same size."""
    copy = store.get_copy(printer_name, storage, printer_path)
    if not copy or copy["printer_size"] != printer_size:
        return False
    local = copy["local_path"]
    return os.path.isfile(local) and os.path.getsize(local) == copy["printer_size"]


def _listing(tunnel):
    return tunnel.list_files("timelapse", STORAGE)


def preview(printer_name, ip, access_code, timeout=10):
    """Lists the internal storage and says what could be deleted. Deletes nothing."""
    with printer_lock(printer_name), PrinterTunnel(ip, access_code, timeout=timeout) as tunnel:
        listed = _listing(tunnel)
    deletable, skipped = _check_listing(printer_name, listed)
    return {
        "count": len(deletable),
        "names": [e["name"] for e in deletable],
        "files": [{"name": e["name"], "path": e["path"]} for e in deletable],
        "skipped": skipped,
    }


class NotDeletable(Exception):
    """The one file asked for may not be deleted. reason is an identifier from REASONS."""

    def __init__(self, reason, name=""):
        super().__init__(REASONS.get(reason, reason))
        self.reason = reason
        self.name = name


def delete_one(printer_name, ip, access_code, printer_path, timeout=10):
    """Deletes exactly one file, the one with printer_path, after the same checks as the batch.

    The file must be listed on the printer right now and have a verified saved copy.
    The copy is checked again just before the delete. After the delete the listing is
    read again: the file must be gone and every other file must still be there.

    Returns {"deleted": name, "errors": []}. Raises NotDeletable before anything is
    deleted if the file is not eligible. Nothing else is ever deleted here.
    """
    if not printer_path:
        raise NotDeletable("refused")
    with printer_lock(printer_name), PrinterTunnel(ip, access_code, timeout=timeout) as tunnel:
        listed = _listing(tunnel)
        matches = [f for f in listed if f.get("path") == printer_path]
        if len(matches) != 1:
            raise NotDeletable("no_copy")
        entry = matches[0]
        local, reason = _copy_check(printer_name, entry)
        if not local:
            raise NotDeletable(reason, entry.get("name", ""))
        others = {f.get("path") for f in listed if f.get("path") and f.get("path") != printer_path}
        try:
            tunnel.delete(printer_path)
        except TunnelError as e:
            log.warning("[%s] delete of %s refused: %s", printer_name, entry.get("name"), e)
            raise NotDeletable("refused", entry.get("name", ""))
        except (OSError, EOFError, ValueError) as e:
            log.warning("[%s] connection problem during delete: %s", printer_name, e)
            raise NotDeletable("connection", entry.get("name", ""))
        try:
            after = {f.get("path") for f in _listing(tunnel) if f.get("path")}
        except (OSError, EOFError, ValueError, TunnelError) as e:
            log.warning("[%s] listing after delete failed: %s", printer_name, e)
            raise NotDeletable("connection", entry.get("name", ""))
    if printer_path in after:
        raise NotDeletable("still_listed", entry.get("name", ""))
    if others - after:
        log.error("[%s] other file(s) are gone after deleting one file", printer_name)
        raise NotDeletable("unexpected_loss", entry.get("name", ""))
    log.info("[%s] deleted one file from the internal storage", printer_name)
    return {"deleted": entry.get("name", ""), "errors": []}


def delete_verified(printer_name, ip, access_code, expected_count, timeout=10):
    """Deletes the verified files, one by one, after a fresh listing and a count check.

    The whole internal listing is compared before and after every delete. A delete
    counts as done only if that file is gone and every other file that was on the
    printer is still there. The batch stops at the first problem, so that no file
    outside the confirmed list is lost.

    Returns {"deleted": [names], "errors": [{"name", "reason"}]}, reasons as in REASONS.
    Raises CountChanged before anything is deleted if the count differs from expected_count.
    """
    deleted, errors = [], []
    with printer_lock(printer_name), PrinterTunnel(ip, access_code, timeout=timeout) as tunnel:
        listed = _listing(tunnel)
        deletable, _skipped = _check_listing(printer_name, listed)
        if len(deletable) != expected_count:
            raise CountChanged(len(deletable))
        expected_paths = {f.get("path") for f in listed if f.get("path")}
        for entry in deletable:
            try:
                tunnel.delete(entry["path"])
            except TunnelError as e:
                log.warning("[%s] delete of %s refused: %s", printer_name, entry["name"], e)
                errors.append({"name": entry["name"], "reason": "refused"})
                continue
            except (OSError, EOFError, ValueError) as e:
                log.warning("[%s] connection problem during delete: %s", printer_name, e)
                errors.append({"name": entry["name"], "reason": "connection"})
                break
            try:
                after_listing = _listing(tunnel)
            except (OSError, EOFError, ValueError, TunnelError) as e:
                log.warning("[%s] listing after delete failed: %s", printer_name, e)
                errors.append({"name": entry["name"], "reason": "connection"})
                break
            after = {f.get("path") for f in after_listing if f.get("path")}
            expected_paths.discard(entry["path"])
            if entry["path"] in after:
                errors.append({"name": entry["name"], "reason": "still_listed"})
                continue
            lost = expected_paths - after
            if lost:
                log.error("[%s] %d file(s) that were not to be deleted are gone; batch stopped",
                          printer_name, len(lost))
                errors.append({"name": entry["name"], "reason": "unexpected_loss"})
                break
            deleted.append(entry["name"])
    log.info("[%s] deleted %d file(s) from the internal storage", printer_name, len(deleted))
    return {"deleted": deleted, "errors": errors}
