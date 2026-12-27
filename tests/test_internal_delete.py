"""Tests for deleting from the internal storage, against a fake printer on localhost.

Run from the project folder:  python -m unittest discover -s tests -t . -v
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace

_tmp = tempfile.mkdtemp(prefix="tlm-test-")
os.environ["TLM_DATA_DIR"] = os.path.join(_tmp, "data")
os.environ["TLM_VIDEOS_DIR"] = os.path.join(_tmp, "videos")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.dirname(__file__))

import internal_delete  # noqa: E402
import store  # noqa: E402
from tunnel_client import TunnelError  # noqa: E402
from fake_printer import ACCESS_CODE, FakePrinter  # noqa: E402

PRINTER = "Test printer"
IP = "127.0.0.1"
INTERNAL_DIR = "/userdata/media/timelapse/"


def _file(name, data, when=1766512800):
    return {"name": name, "data": data, "time": when, "date": "2026-12-23 19:05:11"}


class InternalDeleteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        store.init()

    def setUp(self):
        self.videos = store.VIDEOS_DIR
        shutil.rmtree(self.videos, ignore_errors=True)
        os.makedirs(os.path.join(self.videos, PRINTER), exist_ok=True)
        with store.db() as conn:
            conn.execute("DELETE FROM printer_copies")
        self.printer = None

    def tearDown(self):
        if self.printer:
            self.printer.close()

    def start(self, files):
        self.printer = FakePrinter({INTERNAL_DIR + n: f for n, f in files.items()}, port=6000)
        return self.printer

    def save_copy(self, name, data=None, md5=None, size=None, local_data=None, printer_md5=True):
        """Records a saved copy as the app does after a download.

        printer_md5=False records a copy for which the printer sent no checksum.
        """
        data = data if data is not None else b"video-" + name.encode()
        path = INTERNAL_DIR + name
        local = os.path.join(self.videos, PRINTER, name)
        with open(local, "wb") as f:
            f.write(local_data if local_data is not None else data)
        sent = (md5 or hashlib.md5(data).hexdigest()) if printer_md5 else ""
        store.record_copy(PRINTER, "internal", path, size if size is not None else len(data), sent, local)
        return local

    # --- preview --------------------------------------------------------------------

    def test_preview_lists_only_verified_copies_with_reasons(self):
        ok_data = b"ok-data-1"
        self.start({
            "ok.mp4": _file("ok.mp4", ok_data),
            "not-saved.mp4": _file("not-saved.mp4", b"nothing-saved"),
            "local-gone.mp4": _file("local-gone.mp4", b"gone-local"),
            "bad-copy.mp4": _file("bad-copy.mp4", b"bad-copy-data"),
        })
        self.save_copy("ok.mp4", ok_data)
        self.save_copy("local-gone.mp4", b"gone-local")
        os.remove(os.path.join(self.videos, PRINTER, "local-gone.mp4"))
        self.save_copy("bad-copy.mp4", b"bad-copy-data", local_data=b"XXXXXXXXXXXXX")
        p = internal_delete.preview(PRINTER, IP, ACCESS_CODE, timeout=5)
        self.assertEqual(p["count"], 1)
        self.assertEqual(p["names"], ["ok.mp4"])
        reasons = {s["name"]: s["reason"] for s in p["skipped"]}
        self.assertEqual(reasons["not-saved.mp4"], "no_copy")
        self.assertEqual(reasons["local-gone.mp4"], "copy_missing")
        self.assertEqual(reasons["bad-copy.mp4"], "copy_md5")

    def test_copy_without_printer_checksum_is_never_deleted(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa")})
        self.save_copy("a.mp4", b"aaaa", printer_md5=False)
        p = internal_delete.preview(PRINTER, IP, ACCESS_CODE, timeout=5)
        self.assertEqual(p["count"], 0)
        self.assertEqual(p["skipped"][0]["reason"], "no_printer_md5")
        with self.assertRaises(internal_delete.CountChanged):
            internal_delete.delete_verified(PRINTER, IP, ACCESS_CODE, 1, timeout=5)
        self.assertEqual(self.printer.deleted_log, [])

    def test_preview_deletes_nothing(self):
        self.start({"ok.mp4": _file("ok.mp4", b"abc")})
        self.save_copy("ok.mp4", b"abc")
        internal_delete.preview(PRINTER, IP, ACCESS_CODE, timeout=5)
        self.assertEqual(self.printer.deleted_log, [])

    # --- delete ---------------------------------------------------------------------

    def test_delete_removes_exactly_the_verified_file(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa"), "b.mp4": _file("b.mp4", b"bbbb")})
        self.save_copy("a.mp4", b"aaaa")
        res = internal_delete.delete_verified(PRINTER, IP, ACCESS_CODE, 1, timeout=5)
        self.assertEqual(res["deleted"], ["a.mp4"])
        self.assertEqual(res["errors"], [])
        self.assertEqual(self.printer.deleted_log, [INTERNAL_DIR + "a.mp4"])
        self.assertIn(INTERNAL_DIR + "b.mp4", self.printer.files)
        self.assertNotIn(INTERNAL_DIR + "a.mp4", self.printer.files)

    def test_wrong_count_deletes_nothing(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa")})
        self.save_copy("a.mp4", b"aaaa")
        with self.assertRaises(internal_delete.CountChanged):
            internal_delete.delete_verified(PRINTER, IP, ACCESS_CODE, 3, timeout=5)
        self.assertEqual(self.printer.deleted_log, [])

    def test_refused_delete_is_reported_and_others_continue(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa"), "b.mp4": _file("b.mp4", b"bbbb")})
        self.save_copy("a.mp4", b"aaaa")
        self.save_copy("b.mp4", b"bbbb")
        self.printer.refuse_delete.add(INTERNAL_DIR + "a.mp4")
        res = internal_delete.delete_verified(PRINTER, IP, ACCESS_CODE, 2, timeout=5)
        self.assertEqual(res["deleted"], ["b.mp4"])
        self.assertEqual([e["name"] for e in res["errors"]], ["a.mp4"])
        self.assertEqual(res["errors"][0]["reason"], "refused")

    def test_file_still_listed_after_delete_is_not_counted(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa")})
        self.save_copy("a.mp4", b"aaaa")
        self.printer.keep_on_delete.add(INTERNAL_DIR + "a.mp4")
        res = internal_delete.delete_verified(PRINTER, IP, ACCESS_CODE, 1, timeout=5)
        self.assertEqual(res["deleted"], [])
        self.assertEqual(res["errors"][0]["reason"], "still_listed")

    def test_other_file_vanishing_stops_the_batch(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa"), "b.mp4": _file("b.mp4", b"bbbb"),
                    "c.mp4": _file("c.mp4", b"cccc")})
        for n, d in (("a.mp4", b"aaaa"), ("b.mp4", b"bbbb"), ("c.mp4", b"cccc")):
            self.save_copy(n, d)
        self.printer.vanish_with[INTERNAL_DIR + "a.mp4"] = INTERNAL_DIR + "b.mp4"
        res = internal_delete.delete_verified(PRINTER, IP, ACCESS_CODE, 3, timeout=5)
        self.assertEqual(res["errors"][-1]["reason"], "unexpected_loss")
        self.assertNotIn(INTERNAL_DIR + "c.mp4", self.printer.deleted_log)

    def test_connection_drop_stops_and_reports(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa"), "b.mp4": _file("b.mp4", b"bbbb")})
        self.save_copy("a.mp4", b"aaaa")
        self.save_copy("b.mp4", b"bbbb")
        self.printer.drop_on_delete.add(INTERNAL_DIR + "a.mp4")
        res = internal_delete.delete_verified(PRINTER, IP, ACCESS_CODE, 2, timeout=3)
        self.assertEqual(res["deleted"], [])
        self.assertEqual(res["errors"][0]["reason"], "connection")
        self.assertIn(INTERNAL_DIR + "b.mp4", self.printer.files)

    def test_wrong_access_code_is_an_error_not_a_delete(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa")})
        self.save_copy("a.mp4", b"aaaa")
        with self.assertRaises((OSError, EOFError, TunnelError)):
            internal_delete.delete_verified(PRINTER, IP, "WRONG000", 1, timeout=3)
        self.assertEqual(self.printer.deleted_log, [])

    # --- no duplicates ----------------------------------------------------------------

    def test_saved_video_is_recognised_so_it_is_not_saved_twice(self):
        self.save_copy("a.mp4", b"aaaa")
        self.assertTrue(internal_delete.is_saved(PRINTER, "internal", INTERNAL_DIR + "a.mp4", 4))
        self.assertFalse(internal_delete.is_saved(PRINTER, "internal", INTERNAL_DIR + "a.mp4", 5))
        self.assertFalse(internal_delete.is_saved(PRINTER, "internal", INTERNAL_DIR + "other.mp4", 4))
        os.remove(os.path.join(self.videos, PRINTER, "a.mp4"))
        self.assertFalse(internal_delete.is_saved(PRINTER, "internal", INTERNAL_DIR + "a.mp4", 4))

    def test_copy_outside_the_videos_folder_is_never_deleted(self):
        outside = os.path.join(_tmp, "outside.mp4")
        with open(outside, "wb") as f:
            f.write(b"aaaa")
        store.record_copy(PRINTER, "internal", INTERNAL_DIR + "a.mp4", 4, hashlib.md5(b"aaaa").hexdigest(), outside)
        self.start({"a.mp4": _file("a.mp4", b"aaaa")})
        p = internal_delete.preview(PRINTER, IP, ACCESS_CODE, timeout=5)
        self.assertEqual(p["count"], 0)
        self.assertEqual(p["skipped"][0]["reason"], "copy_outside_folder")


class DeleteOneTest(InternalDeleteTest):
    """Single-file delete: exactly the named file, checked right before and after."""

    def test_deletes_only_the_named_file(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa"), "b.mp4": _file("b.mp4", b"bbbb")})
        self.save_copy("a.mp4", b"aaaa")
        self.save_copy("b.mp4", b"bbbb")
        res = internal_delete.delete_one(PRINTER, IP, ACCESS_CODE, INTERNAL_DIR + "a.mp4", timeout=5)
        self.assertEqual(res["deleted"], "a.mp4")
        self.assertEqual(self.printer.deleted_log, [INTERNAL_DIR + "a.mp4"])
        self.assertIn(INTERNAL_DIR + "b.mp4", self.printer.files)

    def test_refuses_without_a_verified_copy(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa")})
        with self.assertRaises(internal_delete.NotDeletable) as ctx:
            internal_delete.delete_one(PRINTER, IP, ACCESS_CODE, INTERNAL_DIR + "a.mp4", timeout=5)
        self.assertEqual(ctx.exception.reason, "no_copy")
        self.assertEqual(self.printer.deleted_log, [])

    def test_refuses_when_local_copy_differs(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa")})
        self.save_copy("a.mp4", b"aaaa", local_data=b"xxxx")
        with self.assertRaises(internal_delete.NotDeletable) as ctx:
            internal_delete.delete_one(PRINTER, IP, ACCESS_CODE, INTERNAL_DIR + "a.mp4", timeout=5)
        self.assertEqual(ctx.exception.reason, "copy_md5")
        self.assertEqual(self.printer.deleted_log, [])

    def test_refuses_unknown_path(self):
        self.start({"a.mp4": _file("a.mp4", b"aaaa")})
        self.save_copy("a.mp4", b"aaaa")
        with self.assertRaises(internal_delete.NotDeletable):
            internal_delete.delete_one(PRINTER, IP, ACCESS_CODE, INTERNAL_DIR + "nope.mp4", timeout=5)
        self.assertEqual(self.printer.deleted_log, [])


class DownloadAndDedupeTest(unittest.TestCase):
    """Downloads are recorded with the printer's checksum, and saved videos are not taken twice."""

    @classmethod
    def setUpClass(cls):
        store.init()

    def setUp(self):
        shutil.rmtree(store.VIDEOS_DIR, ignore_errors=True)
        os.makedirs(os.path.join(store.VIDEOS_DIR, PRINTER), exist_ok=True)
        with store.db() as conn:
            conn.execute("DELETE FROM printer_copies")
        self.printer = FakePrinter({INTERNAL_DIR + "d.mp4": _file("d.mp4", b"download-me")}, port=6000)

    def tearDown(self):
        self.printer.close()

    def test_download_returns_the_printers_md5(self):
        from tunnel_client import PrinterTunnel
        dest = os.path.join(store.VIDEOS_DIR, PRINTER, "d.mp4")
        with PrinterTunnel(IP, ACCESS_CODE, timeout=5) as tunnel:
            md5, printer_md5 = tunnel.download(INTERNAL_DIR + "d.mp4", dest, 11)
        self.assertEqual(md5, hashlib.md5(b"download-me").hexdigest())
        self.assertEqual(printer_md5, md5)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"download-me")

    def test_saved_video_is_skipped_by_the_watcher_and_import(self):
        import service
        dest = os.path.join(store.VIDEOS_DIR, PRINTER, "d.mp4")
        store.record_copy(PRINTER, "internal", INTERNAL_DIR + "d.mp4", 11,
                          hashlib.md5(b"download-me").hexdigest(), dest)
        with open(dest, "wb") as f:
            f.write(b"download-me")
        worker = service.ManagedWorker.__new__(service.ManagedWorker)
        worker.label = PRINTER
        worker.list_internal = lambda: [SimpleNamespace(path=INTERNAL_DIR + "d.mp4", name="d.mp4", size=11,
                                                   storage="internal")]
        self.assertEqual(worker.list_internal_unsaved(), [])
        os.remove(dest)  # a deleted local copy is not "saved" any more
        self.assertEqual(len(worker.list_internal_unsaved()), 1)


class NamingAndOverwriteTest(unittest.TestCase):
    """Names are never overwritten, and names come from the print name and the printer's time."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tlm-names-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_download_refuses_to_overwrite(self):
        from tunnel_client import PrinterTunnel, TunnelError
        import ftp_client  # noqa: F401
        dest = os.path.join(self.dir, "keep.mp4")
        with open(dest, "wb") as f:
            f.write(b"mine")
        printer = FakePrinter({INTERNAL_DIR + "d.mp4": _file("d.mp4", b"download-me")}, port=6000)
        try:
            with PrinterTunnel(IP, ACCESS_CODE, timeout=5) as tunnel:
                with self.assertRaises(TunnelError):
                    tunnel.download(INTERNAL_DIR + "d.mp4", dest, 11)
        finally:
            printer.close()
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"mine")

    def test_name_is_print_name_and_printer_time(self):
        import main
        when = 1766512800  # 2026-12-23 19:20:00 in UTC; local time is what the app shows
        expected = main.datetime.fromtimestamp(when).strftime("%Y%m%d")
        from ftp_client import RemoteFile
        video = RemoteFile("video.mp4", 5, INTERNAL_DIR + "video.mp4", model_name="Würfel Test.gcode.3mf",
                           time=when, storage="internal")
        self.assertEqual(main.video_stem(video, "fallback"), f"{expected}_Würfel_Test")

    def test_name_falls_back_when_printer_gave_no_data(self):
        import main
        from ftp_client import RemoteFile
        video = RemoteFile("video.mp4", 5, "")
        self.assertEqual(main.video_stem(video, "fallback"), "fallback")

    def test_name_removes_forbidden_characters(self):
        import main
        self.assertEqual(main.file_stem('a/b:c*"d"', 1766512800).split("_", 1)[1], "b_c__d")

    def test_free_name_gets_a_suffix(self):
        import main
        open(os.path.join(self.dir, "x.mp4"), "wb").close()
        self.assertEqual(main.unique_stem(self.dir, "x"), "x_2")

    def test_library_reads_the_new_name(self):
        import service
        name, result, when = service._describe("20261223_Würfel", 0)
        self.assertEqual((name, result), ("Würfel", "imported"))
        self.assertTrue(when.startswith("2026-12-23T"))


def main_day(timestamp):
    import main
    return main.datetime.fromtimestamp(timestamp).strftime("%Y%m%d")


class CatchUpTest(unittest.TestCase):
    """Catch-up saves only videos finished after the cut-off, and never one that is saved already."""

    @classmethod
    def setUpClass(cls):
        store.init()

    def setUp(self):
        shutil.rmtree(store.VIDEOS_DIR, ignore_errors=True)
        os.makedirs(os.path.join(store.VIDEOS_DIR, PRINTER), exist_ok=True)
        with store.db() as conn:
            conn.execute("DELETE FROM printer_copies")
        self.printer = FakePrinter({
            INTERNAL_DIR + "old.mp4": _file("old.mp4", b"old-video", when=1000),
            INTERNAL_DIR + "new.mp4": _file("new.mp4", b"new-video", when=3000),
        }, port=6000)

    def tearDown(self):
        self.printer.close()

    def test_only_videos_after_the_cut_off_are_saved(self):
        import service
        worker = service.ManagedWorker.__new__(service.ManagedWorker)
        worker.label = PRINTER
        worker.printer = {"ip": IP, "access_code": ACCESS_CODE, "name": PRINTER}
        worker.out_dir = os.path.join(store.VIDEOS_DIR, PRINTER)
        worker.tunnel_ok = True
        saved = []
        original = service.processing.process_video
        service.processing.process_video = lambda src, converted, args, config, caption: src
        service.CATCH_UP_STABLE_SECONDS = 0
        try:
            ok = worker.import_storage(service.INTERNAL, SimpleNamespace(), saved.append, since=2000)
        finally:
            service.processing.process_video = original
        self.assertTrue(ok)
        self.assertEqual(len(saved), 1)
        self.assertTrue(os.path.basename(saved[0]).startswith(
            main_day(3000) + "_new.mp4"))
        with open(saved[0], "rb") as f:
            self.assertEqual(f.read(), b"new-video")
        # Second run: nothing new to save.
        service.processing.process_video = lambda src, converted, args, config, caption: src
        try:
            again = []
            worker.import_storage(service.INTERNAL, SimpleNamespace(), again.append, since=2000)
        finally:
            service.processing.process_video = original
        self.assertEqual(again, [])

    def test_video_finished_less_than_ten_minutes_ago_is_left_for_later(self):
        import service
        import time as _time
        recent = int(_time.time()) - 60
        self.printer.files[INTERNAL_DIR + "new.mp4"]["time"] = recent
        worker = service.ManagedWorker.__new__(service.ManagedWorker)
        worker.label = PRINTER
        worker.printer = {"ip": IP, "access_code": ACCESS_CODE, "name": PRINTER}
        worker.out_dir = os.path.join(store.VIDEOS_DIR, PRINTER)
        worker.tunnel_ok = True
        saved = []
        original = service.processing.process_video
        service.processing.process_video = lambda src, converted, args, config, caption: src
        service.CATCH_UP_STABLE_SECONDS = 0
        try:
            worker.import_storage(service.INTERNAL, SimpleNamespace(), saved.append, since=0)
        finally:
            service.processing.process_video = original
            service.CATCH_UP_STABLE_SECONDS = 30
        self.assertEqual(len(saved), 1)  # the old one is saved, the recent one is not
        self.assertTrue(os.path.basename(saved[0]).startswith(main_day(3000) + "_old.mp4"))

    def test_concurrent_download_of_one_video_saves_it_once(self):
        import service
        import threading
        worker = service.ManagedWorker.__new__(service.ManagedWorker)
        worker.label = PRINTER
        worker.printer = {"ip": IP, "access_code": ACCESS_CODE, "name": PRINTER}
        worker.out_dir = os.path.join(store.VIDEOS_DIR, PRINTER)
        worker.tunnel_ok = True
        video = SimpleNamespace(path=INTERNAL_DIR + "old.mp4", name="old.mp4", size=9, storage="internal",
                                time=3000, model_name="d", duration_ms=0)
        results = []

        def run(i):
            dest = os.path.join(worker.out_dir, f"copy_{i}.mp4")
            results.append(worker.download(video, dest))

        threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len([f for f in os.listdir(worker.out_dir) if f.endswith(".mp4")]), 1)


class PrintNameOnceTest(unittest.TestCase):
    def test_a_name_written_twice_is_shortened(self):
        import main
        self.assertEqual(main.print_name_once("Akari_Schichtnebel_Akari_Schichtnebel"), "Akari_Schichtnebel")
        self.assertEqual(main.print_name_once("Akari_Nahtstreifen_Test_Akari_Nahtstreifen_Test"),
                         "Akari_Nahtstreifen_Test")

    def test_other_names_are_kept(self):
        import main
        self.assertEqual(main.print_name_once("Bon_Bon"), "Bon_Bon")
        self.assertEqual(main.print_name_once("Akari_Kiesel_Test"), "Akari_Kiesel_Test")
        self.assertEqual(main.print_name_once("A_B_A_C"), "A_B_A_C")


class MigrateNamesTest(unittest.TestCase):
    """The one-time rename: only the app's own videos, same day numbered by time, database follows."""

    PRINTER_DIR = "Migration printer"

    @classmethod
    def setUpClass(cls):
        store.init()

    def setUp(self):
        self.folder = os.path.join(store.VIDEOS_DIR, self.PRINTER_DIR)
        shutil.rmtree(self.folder, ignore_errors=True)
        os.makedirs(self.folder, exist_ok=True)

    def write_app_video(self, stem, when, ext=".mp4"):
        import json
        path = os.path.join(self.folder, stem + ext)
        with open(path, "wb") as f:
            f.write(stem.encode())
        side = {"drucker": self.PRINTER_DIR, "datei": stem + ext, "pfad_am_drucker": "/x/" + stem + ext,
                "zeit_am_drucker": when}
        with open(os.path.join(self.folder, stem + ".json"), "w", encoding="utf-8") as f:
            json.dump(side, f)
        return path

    def test_app_videos_are_renamed_once_and_the_database_follows(self):
        import service
        late = self.write_app_video("Bon_Bon_2026-12-18_20-00-00", 1766084400)
        early = self.write_app_video("Bon_Bon_2026-12-18_09-00-00", 1766048400)
        other = os.path.join(self.folder, "Eigene_Datei.mp4")
        with open(other, "wb") as f:
            f.write(b"not ours")
        streamable = os.path.join(self.folder, "Bon_Bon_2026-12-18_09-00-00_streamable.mp4")
        with open(streamable, "wb") as f:
            f.write(b"converted")
        rel_early = os.path.relpath(early, store.VIDEOS_DIR).replace("\\", "/")
        store.upsert_video(rel_early, self.PRINTER_DIR, "Bon Bon", "completed", "2026-12-18T09:00:00", 5, None)

        renamed = service.migrate_names()

        self.assertEqual(renamed, 2)
        names = sorted(os.listdir(self.folder))
        self.assertIn("20261218_Bon_Bon.mp4", names)
        self.assertIn("20261218_Bon_Bon.json", names)
        self.assertIn("20261218_Bon_Bon_streamable.mp4", names)
        self.assertIn("20261218_Bon_Bon_2.mp4", names)
        self.assertIn("Eigene_Datei.mp4", names)  # not written by the app: untouched
        self.assertFalse(os.path.exists(late))
        with open(os.path.join(self.folder, "20261218_Bon_Bon.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["datei"], "20261218_Bon_Bon.mp4")
        self.assertIn(f"{self.PRINTER_DIR}/20261218_Bon_Bon.mp4", store.video_paths())
        self.assertNotIn(rel_early, store.video_paths())
        backups = os.listdir(os.path.join(store.DATA_DIR, "backup"))
        self.assertTrue(any(b.startswith("app-before-names-") for b in backups))

    def test_second_run_renames_nothing(self):
        import service
        self.write_app_video("Bon_Bon_2026-12-18_09-00-00", 1766048400)
        service.migrate_names()
        self.assertEqual(service.migrate_names(), 0)


if __name__ == "__main__":
    unittest.main()
