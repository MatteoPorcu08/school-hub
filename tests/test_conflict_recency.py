import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from conflict_recency import decide, recent_conflicts, select_recent
from workspace_binding import FolderWorkspace
from ui_patch import PATCHES, patch_source

class RecentTests(unittest.TestCase):
    def test_decide(self):
        self.assertEqual(decide(200_000_000_000, 100, 300), "local")
        self.assertEqual(decide(100_000_000_000, 200, 300), "remote")
        self.assertIsNone(decide(100_100_000_000, 100, 300))
        self.assertIsNone(decide(None, 100, 300))
        self.assertIsNone(decide(900_000_000_000, 100, 300))

    def test_multi_selection(self):
        choices = {"existing": "remote"}
        result = select_recent(["a", "b", "c"], {"a":{"choice":"local"}, "b":{"choice":"remote"}, "c":{"choice":None}}, choices)
        self.assertEqual(result, ["c"])
        self.assertEqual(choices, {"existing":"remote","a":"local","b":"remote"})

    def test_patch_anchors(self):
        source = "\n".join(old for old, _ in PATCHES)
        patched = patch_source(source)
        self.assertIn("MANTIENI IL PIÙ RECENTE", patched)
        with self.assertRaises(RuntimeError):
            patch_source("unexpected")

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_real_shallow_history(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            remote, clone, local = base/"remote", base/"clone", base/"local"
            remote.mkdir(); local.mkdir()
            def git(args, cwd, stamp=None):
                env = os.environ.copy()
                if stamp:
                    env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
                p = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            def ok(args, cwd, stamp=None):
                code, out, err = git(args, cwd, stamp)
                self.assertEqual(code, 0, err)
                return out
            ok(["init","-b","main"], remote)
            ok(["config","user.name","Test"], remote)
            ok(["config","user.email","test@example.invalid"], remote)
            (remote/"file.txt").write_text("remote")
            ok(["add","."],remote)
            ok(["commit","-m","file"],remote,"2024-01-01T10:00:00+00:00")
            (remote/"other.txt").write_text("other")
            ok(["add","."],remote)
            ok(["commit","-m","unrelated"],remote,"2024-03-01T10:00:00+00:00")
            ok(["clone","--depth","1",remote.as_uri(),str(clone)],base)
            (local/"file.txt").write_text("local")
            from datetime import datetime, timezone
            stamp = datetime(2024,2,1,tzinfo=timezone.utc).timestamp()
            os.utime(local/"file.txt",(stamp,stamp))
            class App:
                branch="main"
                workspace=FolderWorkspace(local,base/"unused",ValueError)
                def git(self,args,cwd,timeout=30):
                    return git(args,cwd)
                def _hash_tree(self,root):
                    return {"file.txt":"local"}
            result = recent_conflicts(App(),clone,{"file.txt":"local"},{"file.txt":"remote"},["file.txt","deleted"])
            self.assertEqual(result["file.txt"]["choice"], "local")
            self.assertIsNone(result["deleted"]["choice"])
            self.assertEqual(ok(["rev-parse","--is-shallow-repository"],clone).strip(),"false")
