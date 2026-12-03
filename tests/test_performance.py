import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from performance import StatusCache, classify_native, mass_change, guard_plan
from workspace_binding import backup_files

BIN = Path(__file__).resolve().parents[1] / "target" / "release" / ("schoolhub-scan.exe" if os.name == "nt" else "schoolhub-scan")

def strict(root):
    return {p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in Path(root).rglob("*") if p.is_file()}

class PerformanceTests(unittest.TestCase):
    def test_mass_guard(self):
        old = {str(i):"a" for i in range(40)}
        self.assertEqual(mass_change(old,{**old,"new":"a"}),(False,0,0))
        changed = dict(old)
        for i in range(10):
            changed[str(i)] = "b"
        self.assertEqual(mass_change(old,changed),(True,0,10))
        self.assertEqual(mass_change(old,{}),(True,40,0))
        with self.assertRaisesRegex(ValueError,"Protezione"):
            guard_plan(object(),old,old,changed)
    def test_versioned_backups(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d); root=base/"docs"; root.mkdir()
            (root/"a").write_bytes(b"one")
            first=backup_files(base,root,["a"],strict)
            (root/"a").write_bytes(b"two")
            second=backup_files(base,root,["a"],strict)
            self.assertNotEqual(first,second)
            self.assertEqual((first/"a").read_bytes(),b"one")
            self.assertEqual((second/"a").read_bytes(),b"two")
            self.assertEqual(json.loads(first.with_suffix(".json").read_text())["files"],strict(first))
    @unittest.skipUnless(BIN.is_file(),"Build Rust scanner first")
    def test_cache_and_corruption(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d); root=base/"docs"; root.mkdir()
            (root/"a").write_bytes(b"one"); (root/"b").write_bytes(b"two")
            cache=StatusCache(base/"db.sqlite",BIN,min_bytes=0)
            self.assertEqual(cache.scan(root,strict),strict(root))
            with patch("performance.run_native",side_effect=AssertionError("warm cache unexpectedly rehashed")):
                self.assertEqual(cache.scan(root,strict),strict(root))
            (root/"a").write_bytes(b"new")
            (root/"b").unlink()
            (root/"c").write_bytes(b"fresh")
            self.assertEqual(cache.scan(root,strict),strict(root))
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(cache.path)) as db, db:
                db.execute("UPDATE hashes SET verified=0")
            self.assertEqual(cache.scan(root,strict),strict(root))
            cache.path.write_bytes(b"invalid sqlite")
            self.assertEqual(cache.scan(root,strict),strict(root))
    @unittest.skipUnless(BIN.is_file(),"Build Rust scanner first")
    def test_native_equivalence(self):
        from itertools import product
        def old(b,l,r):
            out=[[],[],[]]
            for p in sorted(set(b)|set(l)|set(r)):
                a,x,y=b.get(p),l.get(p),r.get(p)
                if x!=a and y!=a:
                    if x!=y: out[2].append(p)
                elif x!=a: out[0].append(p)
                elif y!=a: out[1].append(p)
            return tuple(out)
        b,l,r={},{},{}
        for i,states in enumerate(product((None,"one","two"),repeat=3)):
            for tree,value in zip((b,l,r),states):
                if value is not None: tree[str(i)]=value
        self.assertEqual(classify_native(BIN,b,l,r),old(b,l,r))

    def test_selective_stage(self):
        from performance import stage_selected
        with tempfile.TemporaryDirectory() as d:
            base=Path(d); root=base/"docs"; root.mkdir()
            stage=base/"stage"; stage.mkdir()
            (root/"changed").write_bytes(b"new")
            (root/"untouched").write_bytes(b"old")
            expected=strict(root)
            stage_selected(root,stage,expected,["changed","deleted"])
            self.assertEqual(strict(stage),{"changed":expected["changed"]})
            (root/"changed").write_bytes(b"newer")
            with self.assertRaises((ValueError,OSError)):
                stage_selected(root,stage,expected,["changed"])

    def test_small_tree_uses_strict_scanner(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d); root=base/"docs"; root.mkdir()
            (root/"a").write_bytes(b"small")
            cache=StatusCache(base/"db.sqlite",BIN)
            with patch("performance.run_native",side_effect=AssertionError("cache used for a small tree")):
                self.assertEqual(cache.scan(root,strict),strict(root))
                self.assertEqual(cache.scan(root,strict),strict(root))
            self.assertFalse(cache.path.exists())
