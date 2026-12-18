import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from live_sync import inventory, snapshot, decision, upload_batch, LiveController
from workspace_binding import FolderWorkspace

class LiveTests(unittest.TestCase):
    def test_adaptive_tick_interval(self):
        class App:
            sync_running = False
            workspace_busy = False
        controller = LiveController(App(), "scanner")
        self.assertEqual(controller.tick_interval(now=100), 5000)
        controller.changed.set()
        self.assertEqual(controller.tick_interval(now=100), 500)
        controller.changed.clear()
        controller.pending["a.txt"] = ((1, 1, 1), 102)
        self.assertEqual(controller.tick_interval(now=100), 2000)
        controller.pending.clear()
        controller.active = True
        self.assertEqual(controller.tick_interval(now=100), 750)
        controller.active = False
        controller.sweep_thread = object()
        self.assertEqual(controller.tick_interval(now=100), 1000)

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

    @unittest.skipUnless(shutil.which("git"), "git non disponibile")
    def test_partial_upload_real_git(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            remote, origin, root = base/"remote.git", base/"origin", base/"local"
            origin.mkdir(); root.mkdir()
            def git(args,cwd):
                result = subprocess.run(["git",*args],cwd=cwd,capture_output=True,text=True)
                return result.returncode,result.stdout.strip(),result.stderr.strip()
            def ok(args,cwd):
                code,out,err = git(args,cwd)
                self.assertEqual(code,0,err)
                return out
            ok(["init","--bare","--initial-branch=main",str(remote)],base)
            ok(["init","-b","main"],origin)
            ok(["config","user.name","Test"],origin)
            ok(["config","user.email","test@example.invalid"],origin)
            for name in ("locked","ok","conflict","remote-only"):
                (origin/name).write_text("old")
            ok(["add","."],origin); ok(["commit","-m","initial"],origin)
            ok(["remote","add","origin",str(remote)],origin)
            ok(["push","origin","main"],origin)
            initial = hashlib.sha256(b"old").hexdigest()
            for name in ("locked","ok","conflict"):
                (root/name).write_text("new")
            (origin/"conflict").write_text("remote change")
            (origin/"remote-only").write_text("other device")
            ok(["add","."],origin); ok(["commit","-m","remote"],origin); ok(["push","origin","main"],origin)
            class App:
                workspace = FolderWorkspace(root,base/"unused",ValueError)
                state = {"files":{name:initial for name in ("locked","ok","conflict","remote-only")}}
                def _load_sync_state(self):
                    return self.state
                def _save_sync_state(self, files):
                    self.state = {"files":files}
                def _clone_remote(self, destination):
                    ok(["clone","--branch","main",str(remote),destination],base)
                def _hash_tree(self, path):
                    return {p.relative_to(path).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in Path(path).rglob("*") if p.is_file() and ".git" not in p.relative_to(path).parts and p.name != ".gitattributes"}
                def _assert_safe_merged_tree(self, files):
                    pass
                def _verify_remote_head(self,repo):
                    self_head = ok(["rev-parse","HEAD"],repo)
                    self_remote = ok(["rev-parse","refs/heads/main"],remote)
                    if self_head != self_remote:
                        raise ValueError("remote changed")
                def _ensure_git_identity(self,repo):
                    ok(["config","user.name","Test"],repo)
                    ok(["config","user.email","test@example.invalid"],repo)
                def _prepare_git_lfs(self,repo):
                    (Path(repo)/".gitattributes").write_text("# fixture")
                def git(self,args,cwd):
                    return git(args,cwd)
                def _push_with_auth_retry(self,repo):
                    ok(["push","origin","main"],repo)
            app = App()
            from live_sync import snapshot as real_snapshot
            def capture(root, rel, dest, expected):
                if rel == "locked":
                    raise PermissionError("locked")
                return real_snapshot(root, rel, dest, expected)
            with patch("live_sync.snapshot", side_effect=capture), patch("live_sync.require_private"):
                done, retry, conflicts, count = upload_batch(app,inventory(root))
            self.assertEqual((done,retry,conflicts,count),({"ok"},{"locked"},{"conflict"},1))
            self.assertEqual(ok(["show","main:ok"],remote),"new")
            self.assertEqual(ok(["show","main:locked"],remote),"old")
            self.assertEqual(ok(["show","main:conflict"],remote),"remote change")
            self.assertEqual(ok(["show","main:remote-only"],remote),"other device")
            self.assertEqual(ok(["log","-1","--format=%s","main"],remote),"Sincronizzazione SchoolHub")
            self.assertEqual(app.state["files"]["ok"],hashlib.sha256(b"new").hexdigest())
            self.assertEqual(app.state["files"]["locked"],initial)
            self.assertEqual(app.state["files"]["remote-only"],initial)

    @unittest.skipUnless(os.name == "nt", "Windows sharing semantics")
    def test_windows_exclusive_open(self):
        import ctypes
        from ctypes import wintypes
        from live_sync import check_closed_file
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            locked = root/"locked.docx"
            locked.write_bytes(b"saved")
            found = inventory(root)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
            kernel.CreateFileW.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.CreateFileW(str(locked),0x80000000,0,None,3,0x80,None)
            self.assertNotEqual(handle,ctypes.c_void_p(-1).value)
            try:
                with self.assertRaises(PermissionError):
                    check_closed_file(locked)
                with self.assertRaises(OSError):
                    snapshot(root,"locked.docx",root/"copy",found["locked.docx"])
            finally:
                kernel.CloseHandle(handle)
            check_closed_file(locked)
            self.assertEqual(snapshot(root,"locked.docx",root/"copy",inventory(root)["locked.docx"]),hashlib.sha256(b"saved").hexdigest())
            (root/"~$locked.docx").write_text("office owner")
            with self.assertRaises(PermissionError):
                check_closed_file(locked)
