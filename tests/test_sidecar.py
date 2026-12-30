"""The JSON file written next to each saved video holds the print data, but no secrets."""
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


class SidecarTest(unittest.TestCase):
    def test_sidecar_has_data_and_no_secrets(self):
        import service
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "Demo.mp4")
            open(dest, "wb").close()
            video = SimpleNamespace(path="/userdata/media/timelapse/Demo.mp4", name="Demo.mp4",
                                    size=12, storage="internal", model_name="Demo", duration_ms=5000, time=1766512800)
            service.write_sidecar(dest, "Testdrucker", video, "0" * 32)
            with open(os.path.join(tmp, "Demo.json"), encoding="utf-8") as f:
                info = json.load(f)
            self.assertEqual(info["drucker"], "Testdrucker")
            self.assertEqual(info["speicher_am_drucker"], "intern")
            self.assertEqual(info["md5_am_drucker"], "0" * 32)
            self.assertEqual(info["druckname"], "Demo")
            text = json.dumps(info)
            self.assertNotIn("access", text.lower())
            self.assertNotIn("serial", text.lower())


if __name__ == "__main__":
    unittest.main()
