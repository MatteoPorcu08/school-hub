"""Per-file conflict recency. Git does not preserve filesystem modification times."""
import os
import time
from datetime import datetime
from pathlib import Path
from workspace_binding import safe_path, FolderWorkspace

def decide(local_ns, remote_seconds, now=None):
    if local_ns is None or remote_seconds is None:
        return None
    now = time.time() if now is None else now
    local = local_ns / 1_000_000_000
    if local <= 0 or remote_seconds <= 0 or max(local, remote_seconds) > now + 300:
        return None
    # Git timestamps have one-second precision; do not guess inside that window.
    if abs(local - remote_seconds) < 1:
        return None
    return "local" if local > remote_seconds else "remote"

def format_date(seconds):
    try:
        return datetime.fromtimestamp(seconds).astimezone().strftime("%d/%m/%Y %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        return "non disponibile"

def recent_conflicts(app, repo, local_files, remote_files, conflicts):
    result = {}
    paths = [p for p in conflicts if p in local_files and p in remote_files]
    for path in conflicts:
        if path not in paths:
            result[path] = {"choice": None, "label": "File eliminato: scelta manuale"}
    if not paths:
        return result
    # The original Vault does not preserve mtimes through encryption/decryption.
    if not isinstance(app.workspace, FolderWorkspace):
        for path in paths:
            result[path] = {"choice": None, "label": "Vault: data originale non verificabile"}
        return result

    def git(args, timeout=30):
        code, out, err = app.git(args, cwd=repo, timeout=timeout)
        if code:
            raise RuntimeError(err or out or "Cronologia GitHub non disponibile")
        return out.strip()

    try:
        head = git(["rev-parse", "HEAD"])
        shallow = git(["rev-parse", "--is-shallow-repository"])
        if shallow == "true":
            # Use this checkout only; no changes to the remote or the workspace.
            git(["fetch", "--unshallow", "--no-tags", "origin", "refs/heads/" + app.branch], 120)
            if git(["rev-parse", "--is-shallow-repository"]) != "false":
                raise RuntimeError("Cronologia incompleta")
        elif shallow != "false":
            raise RuntimeError("Cronologia non verificabile")
        if git(["rev-parse", "HEAD"]) != head:
            raise RuntimeError("Snapshot remoto cambiato")
    except Exception:
        for path in paths:
            result[path] = {"choice": None, "label": "Cronologia GitHub non disponibile"}
        return result
    root = app.workspace.get_unlocked_path()
    for path in paths:
        try:
            local = safe_path(root, path)
            before = local.stat()
            stamp = int(git(["--literal-pathspecs", "log", "-1", "--format=%ct", head, "--", path]))
            after = local.stat()
            if before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
                raise ValueError("File modificato durante il controllo")
            choice = decide(after.st_mtime_ns, stamp)
            label = f"PC {format_date(after.st_mtime)} | GitHub {format_date(stamp)}"
            if choice is None:
                label += " | scelta manuale"
            result[path] = {"choice": choice, "label": label}
        except Exception:
            result[path] = {"choice": None, "label": "Data non verificabile: scelta manuale"}
    # Bind the recommendation to the contents actually shown. The upstream
    # review token independently rechecks all hashes again on confirmation.
    if app._hash_tree(root) != local_files:
        raise RuntimeError("File locali cambiati durante il confronto: ricontrollare.")
    return result

def select_recent(paths, recent, choices):
    unresolved = []
    for path in paths:
        choice = recent.get(path, {}).get("choice")
        if choice in ("local", "remote"):
            choices[path] = choice
        else:
            unresolved.append(path)
    return unresolved
