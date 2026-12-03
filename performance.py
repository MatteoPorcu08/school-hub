"""Advisory SQLite cache; destructive decisions always use the strict native scan."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import threading
import time

MAX_AGE = 300
MIN_CACHE_BYTES = 128 * 1024 * 1024
NATIVE_LIMIT = threading.BoundedSemaphore(2)

def run_native(binary, args, data=None, timeout=300):
    with NATIVE_LIMIT:
        proc = subprocess.run([str(binary), *map(str,args)],
            input=None if data is None else json.dumps(data).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode("utf-8","replace").strip() or "Rust core failed")
    return json.loads(proc.stdout)

def metadata(root):
    root = Path(root)
    def reparse(st):
        return stat.S_ISLNK(st.st_mode) or bool(getattr(st,"st_file_attributes",0)&0x400)
    st = root.lstat()
    if not stat.S_ISDIR(st.st_mode) or reparse(st):
        raise ValueError("Invalid root")
    result = {}
    def fail(e):
        raise e
    for folder, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        p = Path(folder)
        dirs[:] = [d for d in dirs if d != ".git"]
        for d in dirs:
            if reparse((p/d).lstat()):
                raise ValueError("Reparse point")
        for name in names:
            path = p/name
            rel = path.relative_to(root).as_posix()
            if rel == ".gitattributes":
                continue
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or reparse(st):
                raise ValueError("Nonregular file")
            result[rel] = json.dumps([st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns],separators=(",",":"))
    return result

class StatusCache:
    def __init__(self, path, binary, min_bytes=MIN_CACHE_BYTES):
        self.path, self.binary = Path(path), binary
        self.lock = threading.Lock()
        self.min_bytes = min_bytes
        self.small_until = {}
    def scan(self, root, strict):
        # Never let a cache failure alter normal synchronization.
        with self.lock:
            try:
                root = str(Path(root).resolve(strict=True))
                if self.small_until.get(root, 0) > time.monotonic():
                    return strict(root)
                return self._scan(root, strict)
            except (OSError,ValueError,RuntimeError,sqlite3.Error,subprocess.SubprocessError):
                return strict(root)
    def _scan(self, root, strict):
        before = metadata(root)
        if sum(json.loads(stamp)[2] for stamp in before.values()) < self.min_bytes:
            self.small_until[root] = time.monotonic() + MAX_AGE
            return strict(root)
        now = time.time()
        self.path.parent.mkdir(parents=True,exist_ok=True)
        from contextlib import closing
        with closing(sqlite3.connect(self.path,timeout=2)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS hashes(root TEXT,path TEXT,stamp TEXT,digest TEXT,verified REAL,PRIMARY KEY(root,path))")
            old = {p:(s,h,t) for p,s,h,t in db.execute("SELECT path,stamp,digest,verified FROM hashes WHERE root=?",(root,))}
            hit = {p:old[p][1] for p,s in before.items() if p in old and old[p][0]==s and 0 <= now-old[p][2] <= MAX_AGE
                   and isinstance(old[p][1],str) and len(old[p][1])==64 and all(c in "0123456789abcdef" for c in old[p][1])}
            miss = sorted(set(before)-set(hit))
            fresh = run_native(self.binary,["scan-selected",root, min(4,max(1,(os.cpu_count() or 2)//2))],miss) if miss else {}
            if set(fresh)!=set(miss) or any(not isinstance(h,str) or len(h)!=64 or any(c not in "0123456789abcdef" for c in h) for h in fresh.values()):
                raise ValueError("Invalid hash response")
            if metadata(root)!=before:
                raise ValueError("Tree changed during advisory scan")
            with db:
                db.executemany("DELETE FROM hashes WHERE root=? AND path=?",[(root,p) for p in set(old)-set(before)])
                db.executemany("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?,?)",[(root,p,before[p],h,now) for p,h in fresh.items()])
                db.execute("DELETE FROM hashes WHERE verified < ?",(now-86400,))
            return {**hit,**fresh}

def classify_native(binary, base, local, remote):
    result = run_native(binary,["classify"],[base,local,remote],timeout=30)
    if not isinstance(result,list) or len(result)!=3 or any(not isinstance(a,list) or any(not isinstance(p,str) for p in a) for a in result):
        raise ValueError("Invalid Rust plan")
    return tuple(result)

def mass_change(previous, proposed):
    # Count changes to existing files, not a first import of new files.
    deleted = sum(p not in proposed for p in previous)
    overwritten = sum(p in proposed and proposed[p]!=h for p,h in previous.items())
    count = deleted+overwritten
    return (count >= 100 or count >= 10 and count*4 >= len(previous)), deleted, overwritten

def guard_plan(app, local, remote, proposed):
    risk_l, dl, ml = mass_change(local,proposed)
    risk_r, dr, mr = mass_change(remote,proposed)
    if not (risk_l or risk_r):
        return
    if not getattr(app,"_mass_manual",False):
        raise ValueError("Protezione modifiche di massa: sincronizzazione sospesa. Usa Sincronizza ora per verificare e confermare.")
    from tkinter import messagebox
    event = threading.Event()
    answer = []
    def prompt():
        try:
            if not app.running:
                return
            answer.append(messagebox.askyesno("SchoolHub - Protezione modifiche di massa",
                f"Operazione anomala rilevata.\nPC: {dl} eliminazioni, {ml} sostituzioni.\nGitHub: {dr} eliminazioni, {mr} sostituzioni.\n\nConfermi questa operazione? Verifica prima di continuare.",parent=app.root,default="no"))
        finally:
            event.set()
    app.root.after(0,prompt)
    if not event.wait(180) or answer != [True]:
        raise ValueError("Operazione di massa annullata. Nessun cambiamento applicato.")

def stage_selected(source, staging, local_files, paths):
    """Build only the stable upload subset. Deletion paths intentionally have no copy."""
    from workspace_binding import safe_path
    from live_sync import snapshot, fingerprint
    for rel in sorted(set(paths)):
        if rel not in local_files:
            continue
        src = safe_path(source, rel)
        dst = safe_path(staging, rel)
        if snapshot(source, rel, dst, fingerprint(src.stat())) != local_files[rel]:
            raise ValueError(f"File cambiato durante la preparazione: {rel}")
