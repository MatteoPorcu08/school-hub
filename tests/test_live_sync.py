import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from live_sync import inventory, snapshot, decision, upload_batch
from workspace_binding import FolderWorkspace

class LiveTests(unittest.TestCase):
    def test_inventory_and_stable_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            root = base/"docs"; root.mkdir()
            (root/"lesson.txt").write_text("abc")
            (root/"~$lesson.docx").write_text("temp")
            (root/"part.tmp").write_text("temp")
            found = inventory(root)
            self.assertEqual(set(found), {"lesson.txt"})
            self.assertEqual(snapshot(root, "lesson.txt", base/"copy", found["lesson.txt"]), hashlib.sha256(b"abc").hexdigest())
            (root/"lesson.txt").write_text("changed")
            with self.assertRaises(OSError):
                snapshot(root, "lesson.txt", base/"copy", found["lesson.txt"])

    def test_three_way(self):
        self.assertEqual(decision("a","b","a"), "upload")
        self.assertEqual(decision("a","b","c"), "conflict")
        self.assertEqual(decision(None,"b",None), "upload")
        self.assertEqual(decision(None,"b","c"), "conflict")
        self.assertEqual(decision("a","a","b"), "remote_only")

    def test_locked_does_not_block_independent_file(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root/"locked").write_text("locked")
            (root/"ok").write_text("ok")
            class App:
                workspace = FolderWorkspace(root, root/"unused", ValueError)
                def _load_sync_state(self):
                    return {"files":{"ok":hashlib.sha256(b"ok").hexdigest()}}
            from live_sync import snapshot as real_snapshot
            def capture(root, rel, dest, expected):
                if rel == "locked":
                    raise PermissionError("locked")
                return real_snapshot(root, rel, dest, expected)
            with patch("live_sync.snapshot", side_effect=capture):
                done, retry, conflicts, count = upload_batch(App(), inventory(root))
            self.assertEqual(done, {"ok"})
            self.assertEqual(retry, {"locked"})
            self.assertEqual(conflicts, set())
            self.assertEqual(count, 0)
