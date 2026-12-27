"""The automatic delete after saving and the hourly retry: printer state gates, the same checks as delete_one."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

# The store reads its folders when it is imported: keep this run's data out of the project folder.
_tmp = tempfile.mkdtemp(prefix="tlm-gate-")
os.environ.setdefault("TLM_DATA_DIR", os.path.join(_tmp, "data"))
os.environ.setdefault("TLM_VIDEOS_DIR", os.path.join(_tmp, "videos"))

import internal_delete  # noqa: E402
import mqtt_watch  # noqa: E402
import service  # noqa: E402

ENTRY = {"name": "a.mp4", "path": "/p/a.mp4"}


def make_worker(state, connected=True):
    """A real ManagedWorker without the printer connection, so the real methods run."""
    w = object.__new__(service.ManagedWorker)
    w.label = "P2S"
    w.printer = {"ip": "10.0.0.1", "access_code": "x"}
    w.print_tracker = SimpleNamespace(state=state)
    w.is_connected = lambda: connected
    w._kept_notified = set()
    w.tunnel_ok = True
    return w


def idle_state():
    return "IDLE_NOT_ACTIVE"


class DeleteAfterSaveTest(unittest.TestCase):
    def test_not_deleted_while_printing(self):
        w = make_worker(sorted(mqtt_watch.ACTIVE_STATES)[0])
        with mock.patch.object(internal_delete, "delete_one") as delete_one:
            self.assertFalse(w.delete_saved_copy("/p/a.mp4", "/l/a.mp4"))
        delete_one.assert_not_called()

    def test_unknown_status_never_deletes(self):
        for state in (None, ""):
            w = make_worker(state)
            with mock.patch.object(internal_delete, "delete_one") as delete_one:
                self.assertFalse(w.delete_saved_copy("/p/a.mp4", "/l/a.mp4"))
            delete_one.assert_not_called()

    def test_not_connected_never_deletes(self):
        w = make_worker(idle_state(), connected=False)
        with mock.patch.object(internal_delete, "delete_one") as delete_one:
            self.assertFalse(w.delete_saved_copy("/p/a.mp4", "/l/a.mp4"))
        delete_one.assert_not_called()

    def test_deleted_through_delete_one_when_idle(self):
        w = make_worker(idle_state())
        with mock.patch.object(internal_delete, "delete_one", return_value={"deleted": "a.mp4"}) as delete_one:
            self.assertTrue(w.delete_saved_copy("/p/a.mp4", "/l/a.mp4"))
        delete_one.assert_called_once_with("P2S", "10.0.0.1", "x", "/p/a.mp4")

    def test_refused_check_keeps_video_and_notifies_once(self):
        w = make_worker(idle_state())
        err = internal_delete.NotDeletable("copy_md5", "a.mp4")
        with mock.patch.object(internal_delete, "delete_one", side_effect=err), \
                mock.patch.object(service.store, "add_notification") as notify:
            self.assertFalse(w.delete_saved_copy("/p/a.mp4", "/l/a.mp4"))
            self.assertFalse(w.delete_saved_copy("/p/a.mp4", "/l/a.mp4"))
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(notify.call_args[0][0], "internal_delete_kept")


class RetryTest(unittest.TestCase):
    def run_retry(self, state, connected=True):
        w = make_worker(state, connected)
        w.tunnel = mock.MagicMock()
        w.tunnel.return_value.__enter__.return_value = None
        w.tunnel.return_value.__exit__.return_value = False
        with mock.patch.object(internal_delete, "_listing", return_value=[ENTRY]), \
                mock.patch.object(internal_delete, "_check_listing", return_value=([ENTRY], [])), \
                mock.patch.object(service.store, "get_settings", return_value={"delete_from_printer": True}), \
                mock.patch.object(service.store, "get_copy", return_value={"local_path": "/l/a.mp4"}), \
                mock.patch.object(internal_delete, "delete_one", return_value={"deleted": "a.mp4"}) as delete_one:
            done = w.retry_internal_deletes()
        return done, delete_one

    def test_kept_video_is_retried_when_idle(self):
        done, delete_one = self.run_retry(idle_state())
        self.assertEqual(done, 1)
        delete_one.assert_called_once()

    def test_kept_video_is_not_retried_while_printing(self):
        done, delete_one = self.run_retry(sorted(mqtt_watch.ACTIVE_STATES)[0])
        self.assertEqual(done, 0)
        delete_one.assert_not_called()

    def test_nothing_when_switch_is_off(self):
        w = make_worker(idle_state())
        w.tunnel = mock.MagicMock()
        with mock.patch.object(service.store, "get_settings", return_value={"delete_from_printer": False}), \
                mock.patch.object(internal_delete, "delete_one") as delete_one:
            self.assertEqual(w.retry_internal_deletes(), 0)
        delete_one.assert_not_called()


if __name__ == "__main__":
    unittest.main()
