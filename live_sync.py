"""Live upload of stable saved documents; never infer deletions from unreadable files."""
import hashlib
import os
from pathlib import Path
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from workspace_binding import FolderWorkspace, safe_path, is_reparse
from performance import mass_change

DEFAULTS = {"live_sync": True, "live_delay": 15, "live_retry": True, "live_protect": True}
RETRY = 30
MAX_BATCH = 128
SWEEP = 120

def ignored(rel):
    parts = rel.replace("\\", "/").split("/")
    name = parts[-1].casefold()
    return (any(p.casefold() == ".git" for p in parts) or rel == ".gitattributes"
            or name.startswith(("~$", ".schoolhub-", ".~lock."))
            or name.endswith((".tmp", ".swp", ".swo", ".crdownload", ".part")))

def fingerprint(info):
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns)

def inventory(root):
    root = Path(root)
    if not root.is_dir() or is_reparse(root):
        raise OSError("Cartella SchoolHub non disponibile")
    found = {}
    for folder, dirs, names in os.walk(root, followlinks=False):
        folder = Path(folder)
        dirs[:] = [d for d in dirs if d.casefold() != ".git" and not is_reparse(folder / d)]
        for name in names:
            path = folder / name
            rel = path.relative_to(root).as_posix()
            if ignored(rel):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or is_reparse(path):
                    continue
                found[rel] = fingerprint(info)
            except OSError:
                # Missing or temporarily inaccessible files are never deletions.
                continue
    return found

def handle_matches(info, expected):
    # Windows CRT fstat can differ from path stat in subsecond precision/creation time.
    # Verify size via the handle and the full high-resolution stamp via the path.
    if os.name == "nt":
        return info.st_size == expected[0]
    return fingerprint(info) == expected

def snapshot(root, rel, dest, expected):
    src = safe_path(root, rel)
    before = src.stat()
    if not stat.S_ISREG(before.st_mode) or fingerprint(before) != expected:
        raise OSError("File cambiato durante l'attesa")
    digest = hashlib.sha256()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as inp, dest.open("wb") as out:
        if not handle_matches(os.fstat(inp.fileno()), expected) or fingerprint(src.stat()) != expected:
            raise OSError("File cambiato durante l'apertura")
        while chunk := inp.read(1024 * 1024):
            digest.update(chunk)
            out.write(chunk)
        if not handle_matches(os.fstat(inp.fileno()), expected) or fingerprint(src.stat()) != expected:
            raise OSError("File cambiato durante la copia")
    if os.name == "nt":
        with src.open("rb") as verify:
            if hashlib.file_digest(verify, "sha256").hexdigest() != digest.hexdigest() or fingerprint(src.stat()) != expected:
                raise OSError("File cambiato durante la verifica")
    shutil.copystat(src, dest)
    return digest.hexdigest()

def decision(base, local, remote):
    if local == remote:
        return "equal"
    if local == base:
        return "remote_only"
    if remote == base:
        return "upload"
    return "conflict"

def require_private(app):
    parts = app._github_repo_parts()
    if not parts or not app.remote.startswith("https://github.com/"):
        raise ValueError("Live Sync richiede un repository GitHub HTTPS privato")
    owner, repo = parts
    if (owner.casefold(), repo.casefold()) == ("matteoporcu08", "school-hub"):
        raise ValueError("Il repository dell'app non può contenere i documenti")
    from urllib.parse import quote
    _, token = app._github_host_credential()
    data, _ = app._github_api_json("https://api.github.com/repos/" + quote(owner, safe="") + "/" + quote(repo, safe=""), token)
    if data.get("private") is not True:
        raise ValueError("Live Sync sospeso: seleziona un repository dati privato")

def upload_batch(app, pending):
    root = Path(app.workspace.get_unlocked_path())
    finished, retry, conflicts = set(), set(), set()
    with tempfile.TemporaryDirectory(prefix="schoolhub-live-") as temp:
        temp = Path(temp)
        copies = temp / "files"
        copies.mkdir()
        hashes = {}
        # Read each file independently so a sharing violation does not stop the rest.
        for rel, expected in pending.items():
            try:
                if ignored(rel):
                    finished.add(rel)
                    continue
                hashes[rel] = snapshot(root, rel, safe_path(copies, rel), expected)
            except (OSError, ValueError) as exc:
                retry.add(rel)
                if hasattr(app, "write_log"):
                    app.write_log(f"Live Sync: file in attesa {rel}: {type(exc).__name__}: {exc}")
        if not hashes:
            return finished, retry, conflicts, 0
        state = app._load_sync_state()
        baseline = dict(state.get("files", {})) if state else {}
        # Unchanged, previously synced bytes do not need a remote download.
        unchanged = {p for p, h in hashes.items() if h == baseline.get(p)}
        finished.update(unchanged)
        hashes = {p: h for p, h in hashes.items() if p not in unchanged}
        if not hashes:
            return finished, retry, conflicts, 0
        require_private(app)
        repo = temp / "repo"
        app._clone_remote(str(repo))
        remote = app._hash_tree(str(repo))
        selected = {}
        updated = dict(baseline)
        proposed = dict(remote)
        folded = {p.casefold(): p for p in remote}
        for rel, digest in hashes.items():
            # Never automatically replace a directory, case-collision, or file ancestor.
            parts = rel.split("/")
            incompatible = (folded.get(rel.casefold(), rel) != rel
                or any("/".join(parts[:i]).casefold() in folded for i in range(1, len(parts)))
                or any(p.casefold().startswith(rel.casefold() + "/") for p in remote))
            if incompatible:
                conflicts.add(rel)
                continue
            action = decision(baseline.get(rel), digest, remote.get(rel))
            if action == "equal":
                updated[rel] = digest
                finished.add(rel)
            elif action == "upload":
                selected[rel] = digest
                proposed[rel] = digest
            elif action == "remote_only":
                finished.add(rel)
            else:
                conflicts.add(rel)
        app._assert_safe_merged_tree(proposed)
        if mass_change(remote, proposed)[0]:
            raise ValueError("Protezione modifiche di massa: usa Sincronizza ora per confermare")
        if selected:
            app._verify_remote_head(str(repo))
            for rel in selected:
                dst = safe_path(repo, rel)
                if dst.is_dir():
                    raise ValueError("Conflitto file/cartella")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(safe_path(copies, rel), dst)
            app._ensure_git_identity(str(repo))
            app._prepare_git_lfs(str(repo))
            # Stage exact paths only. Never stage untracked checkout artefacts.
            for rel in [*selected, ".gitattributes"]:
                code, out, err = app.git(["--literal-pathspecs", "add", "--", rel], cwd=str(repo))
                if code:
                    raise RuntimeError(err or out or "git add fallito")
            if app._hash_tree(str(repo)) != proposed:
                raise RuntimeError("Verifica del contenuto da caricare fallita")
            code, out, err = app.git(["commit", "-m", "Sincronizzazione SchoolHub"], cwd=str(repo))
            if code:
                raise RuntimeError(err or out or "git commit fallito")
            app._push_with_auth_retry(str(repo))
            app._verify_remote_head(str(repo))
            updated.update(selected)
            finished.update(selected)
        else:
            app._verify_remote_head(str(repo))
        # Advance only the paths independently confirmed, never remote-only files.
        if updated != baseline:
            app._save_sync_state(updated)
        return finished, retry, conflicts, len(selected)

def check_closed_file(path):
    if os.name != "nt" or not path.is_file():
        return
    # Office/LibreOffice may release the file handle between saves but keep an owner file.
    markers = ("~$" + path.name, "~$" + path.name[2:], ".~lock." + path.name + "#")
    if any((path.parent / marker).is_file() for marker in markers):
        raise PermissionError(f"Documento in uso: {path.name}. Download sospeso.")
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise PermissionError(f"Documento in uso o non accessibile: {path.name}. Aggiornamento locale sospeso.")
    kernel.CloseHandle(handle)

class LiveController:
    def __init__(self, app, scanner):
        self.app, self.scanner = app, scanner
        self.proc = None
        self.changed = threading.Event()
        self.results = queue.Queue()
        self.pending = {}
        self.seen = {}
        self.key = None
        self.last_scan = 0
        self.not_before = 0
        self.active = False
        self.status = "In attesa"
        self.timer = None
        self.sweep_thread = None
        self.scan_results = queue.Queue()
        self.scan_key = None

    def stop(self):
        if self.proc is not None:
            try:
                self.proc.stdin.close()
                self.proc.terminate()
            except OSError:
                pass
            self.proc = None

    def start_watch(self, root):
        self.stop()
        try:
            proc = subprocess.Popen([str(self.scanner), "watch", str(root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.proc = proc
            def listen():
                try:
                    for _ in proc.stdout:
                        self.changed.set()
                finally:
                    self.changed.set()
            threading.Thread(target=listen, daemon=True).start()
        except OSError:
            self.proc = None

    def tick_interval(self, now=None):
        """Adaptive UI polling: stay responsive while working, sleep when idle."""
        now = time.monotonic() if now is None else now
        if self.active or self.app.sync_running or self.app.workspace_busy:
            return 750
        if self.changed.is_set() or not self.results.empty() or not self.scan_results.empty():
            return 500
        if self.sweep_thread is not None:
            return 1000
        due = [entry[1] for entry in self.pending.values()]
        if due:
            wait_ms = max(250, int((min(due) - now) * 1000))
            return min(5000, wait_ms)
        return 5000

    def tick(self):
        app = self.app
        if not app.running:
            self.stop()
            return
        try:
            self.run_tick()
        except Exception as exc:
            self.status = "Live Sync in attesa: " + type(exc).__name__
        finally:
            if app.running:
                self.timer = app.root.after(self.tick_interval(), self.tick)

    def run_tick(self):
        app = self.app
        now = time.monotonic()
        while not self.results.empty():
            key, batch, result, error = self.results.get_nowait()
            self.active = False
            app.sync_running = False
            if key != self.key:
                continue
            if error:
                self.status = "Invio non riuscito; nuovo tentativo tra 30 s"
                app.write_log("Live Sync: " + str(error))
                self.not_before = now + RETRY
            else:
                finished, retry, conflicts, count = result
                for path in finished | conflicts:
                    if self.pending.get(path, (None,))[0] == batch.get(path):
                        self.pending.pop(path, None)
                for path in retry:
                    if self.pending.get(path, (None,))[0] == batch.get(path):
                        if app.config.get("live_retry", True):
                            self.pending[path] = (batch[path], now + RETRY)
                        else:
                            self.pending.pop(path, None)
                self.status = f"{count} file inviati · {len(retry)} in attesa · {len(conflicts)} conflitti"
                if count or conflicts or retry:
                    app.write_log("Live Sync: " + self.status)
                if conflicts:
                    app.last_conflicts = sorted(set(app.last_conflicts) | conflicts)
        eligible = (app.config.get("live_sync", True) and app.git_enabled and app.remote
                    and isinstance(app.workspace, FolderWorkspace) and app.workspace.exists)
        if not eligible:
            self.stop()
            self.key = None
            self.status = "Disattivato o cartella/GitHub non configurati (solo cartella normale)"
            return
        key = (app.workspace_path, app.remote, app.branch, app.github_user)
        if key != self.key:
            if self.active:
                return
            self.key = key
            self.pending.clear()
            self.seen.clear()
            self.last_scan = 0
            self.start_watch(app.workspace_path)
            self.changed.set()
        if self.proc is None or self.proc.poll() is not None:
            # Fallback metadata sweep works even when native notifications fail.
            if now - self.last_scan >= 5:
                self.changed.set()
        while not self.scan_results.empty():
            scanned_key, found = self.scan_results.get_nowait()
            self.sweep_thread = None
            if scanned_key != self.key or found is None:
                continue
            delay = max(2, min(300, int(app.config.get("live_delay", 15))))
            for path, value in found.items():
                if self.seen.get(path) != value:
                    self.pending[path] = (value, now + delay)
            for path in set(self.pending) - set(found):
                try:
                    safe_path(key[0], path).stat()
                except FileNotFoundError:
                    self.pending.pop(path, None)
                except (OSError, ValueError):
                    pass
            self.seen = found
        if self.sweep_thread is None and (self.changed.is_set() or now - self.last_scan >= SWEEP):
            self.changed.clear()
            self.last_scan = now
            def scan():
                try:
                    found = inventory(key[0])
                except Exception:
                    found = None
                self.scan_results.put((key, found))
            self.sweep_thread = threading.Thread(target=scan, daemon=True)
            self.sweep_thread.start()
        if self.active or app.sync_running or app.workspace_busy or now < self.not_before:
            return
        batch = {path: value for path, (value, due) in self.pending.items() if due <= now}
        batch = dict(list(batch.items())[:MAX_BATCH])
        if not batch:
            return
        self.active = True
        app.sync_running = True
        self.status = f"Invio di {len(batch)} file..."
        def work():
            try:
                self.results.put((key, batch, upload_batch(app, batch), None))
            except Exception as exc:
                self.results.put((key, batch, None, exc))
        threading.Thread(target=work, daemon=True).start()

def set_windows_startup(app, enabled, testing=False):
    if testing or os.name != "nt":
        return not enabled or testing
    import winreg
    try:
        # Keep the existing bootstrap when possible: it dispatches verified updates.
        exe = Path(sys.executable).resolve()
        if not getattr(sys, "frozen", False):
            return not enabled
        command = f'"{exe}" --startup'
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
            name = "SchoolHubLive"
            if enabled:
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, command)
                return winreg.QueryValueEx(key, name)[0] == command
            try:
                winreg.DeleteValue(key, name)
            except FileNotFoundError:
                pass
        return True
    except OSError as exc:
        app.write_log("Avvio Windows non configurato: " + type(exc).__name__)
        return False

def install_live(gui, scanner, testing=False):
    cls = gui.SchoolHub
    original_normalize = cls._ensure_vault_config
    original_init = cls.__init__
    original_close = cls.close
    original_settings = cls.show_settings
    original_auto = cls.auto_sync
    def normalize(self):
        for key, value in DEFAULTS.items():
            self.config.setdefault(key, value)
        if not self.config.get("live_setup_v1"):
            self.config["auto_start"] = True
            self.config["live_setup_v1"] = True
        original_normalize(self)
    cls._ensure_vault_config = normalize
    cls.set_windows_startup = lambda self, enabled: set_windows_startup(self, enabled, testing)
    def init(self, root):
        original_init(self, root)
        self.live = LiveController(self, scanner)
        if not testing:
            root.after(1000, self.live.tick)
            if "--startup" in sys.argv:
                root.after(1500, root.iconify)
    cls.__init__ = init
    def auto(self):
        if self.config.get("live_sync", True) and isinstance(self.workspace, FolderWorkspace):
            self.auto_sync_job = None
            self.schedule_auto_sync()
            return
        return original_auto(self)
    cls.auto_sync = auto
    def close(self):
        if self.sync_running or self.workspace_busy:
            return original_close(self)
        if self.config.get("live_sync", True) and not testing:
            answer = gui.messagebox.askyesnocancel("SchoolHub Live Sync", "Uscire da SchoolHub?\nSì: esci e interrompi Live Sync.\nNo: riduci a icona e continua la sincronizzazione.", parent=self.root)
            if answer is None:
                return
            if not answer:
                self.root.iconify()
                return
        self.live.stop()
        return original_close(self)
    cls.close = close
    def settings(self):
        original_settings(self)
        frame = gui.tk.Frame(self.content, bg=gui.PANEL, highlightbackground=gui.BORDER, highlightthickness=1)
        children = self.content.winfo_children()
        frame.pack(fill="x", pady=8, before=children[1] if len(children) > 2 else children[0])
        gui.tk.Label(frame, text="SCHOOLHUB LIVE SYNC", fg=gui.CYAN, bg=gui.PANEL, font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=18, pady=(12,5))
        enabled = gui.tk.BooleanVar(value=self.config.get("live_sync", True))
        retry = gui.tk.BooleanVar(value=self.config.get("live_retry", True))
        protect = gui.tk.BooleanVar(value=self.config.get("live_protect", True))
        delay = gui.tk.StringVar(value=str(self.config.get("live_delay", 15)))
        for text, variable in (("Sincronizza i file salvati in tempo reale", enabled), ("Riprova i file bloccati", retry), ("Proteggi i documenti aperti durante i download", protect)):
            gui.tk.Checkbutton(frame, text=text, variable=variable, bg=gui.PANEL, fg=gui.TEXT, selectcolor=gui.PANEL2, activebackground=gui.PANEL, activeforeground=gui.TEXT).pack(anchor="w", padx=18)
        row = gui.tk.Frame(frame, bg=gui.PANEL); row.pack(anchor="w", padx=18, pady=5)
        gui.tk.Label(row, text="Attesa dopo la modifica (secondi)", bg=gui.PANEL, fg=gui.TEXT).pack(side="left")
        gui.ttk.Combobox(row, textvariable=delay, values=("2","5","15","30","60"), state="readonly", width=5).pack(side="left", padx=8)
        gui.tk.Label(frame, text="Solo cartelle normali e repository privati. Download ed eliminazioni: usa Sincronizza. Riduci a icona per continuare.", wraplength=680, justify="left", bg=gui.PANEL, fg=gui.MUTED).pack(anchor="w", padx=18, pady=5)
        status = gui.tk.Label(frame, text=self.live.status, fg=gui.CYAN, bg=gui.PANEL)
        status.pack(anchor="w", padx=18)
        def refresh():
            if self.running and status.winfo_exists():
                status.configure(text=self.live.status + f" · {len(self.live.pending)} in coda")
                status.after(1000, refresh)
        refresh()
        def save():
            if self.sync_running or self.workspace_busy:
                gui.messagebox.showinfo("Live Sync", "Operazione in corso: riprova al termine.", parent=self.root)
                return
            candidate = dict(self.config)
            candidate.update(live_sync=enabled.get(), live_retry=retry.get(), live_protect=protect.get(), live_delay=int(delay.get()))
            gui.save_config(candidate)
            self.config = candidate
            self.live.changed.set()
            gui.messagebox.showinfo("Live Sync", "Impostazioni salvate.", parent=self.root)
        gui.tk.Button(frame, text="SALVA LIVE SYNC", command=save, bg=gui.GREEN, fg=gui.BG, bd=0, padx=14, pady=8).pack(anchor="w", padx=18, pady=(5,12))
    cls.show_settings = settings
