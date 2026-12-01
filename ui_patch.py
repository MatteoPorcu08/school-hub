"""Apply small, checked adaptations to the pinned, locally loaded upstream UI."""
from conflict_recency import recent_conflicts, select_recent

PATCHES = [
    ("            return {\n                \"conflicts\": conflicts,\n                \"descriptions\": descriptions,", "            recency = schoolhub_recent_conflicts(self, repo, local_files, remote_files, conflicts)\n            return {\n                \"conflicts\": conflicts,\n                \"descriptions\": descriptions,\n                \"recency\": recency,"),
    ("        action(\"AZZERA SCELTA\", lambda: choose(None), PANEL2)", "        action(\"AZZERA SCELTA\", lambda: choose(None), PANEL2)\n\n        def choose_recent():\n            paths = selected_paths()\n            if not paths:\n                messagebox.showinfo(\"Seleziona un file\", \"Seleziona una o più righe prima di decidere.\", parent=self.root)\n                return\n            if not messagebox.askyesno(\"Mantieni il più recente\",\n                    \"Confronto: ultima modifica sul PC e ultimo commit del file su GitHub. \"\n                    \"Le date possono differire tra dispositivi. Le scelte verranno mostrate nella tabella \"\n                    \"e applicate soltanto dopo la conferma finale. Continuare?\", parent=self.root):\n                return\n            unresolved = schoolhub_select_recent(paths, report.get(\"recency\", {}), choices)\n            repaint()\n            if unresolved:\n                messagebox.showwarning(\"Date non confrontabili\",\n                    f\"{len(unresolved)} file richiedono una scelta manuale (date assenti, uguali, Vault o eliminazioni).\", parent=self.root)\n\n        recent_button = tk.Button(self.content, text=\"MANTIENI IL PIÙ RECENTE\", command=choose_recent,\n            bg=GREEN, fg=BG, relief=\"flat\", bd=0, cursor=\"hand2\", font=(\"Segoe UI\", 9, \"bold\"), padx=14, pady=10)\n        recent_button.pack(anchor=\"w\", pady=(0, 8))"),
    ("                        display_diff(text) if preview_counter[\"id\"] == request_id else None", "                        display_diff(report.get(\"recency\", {}).get(path, {}).get(\"label\", \"\") + \"\\n\\n\" + text) if preview_counter[\"id\"] == request_id else None"),
    ("                    name, path, report[\"descriptions\"].get(path, \"File differente\")", "                    name, path, report[\"descriptions\"].get(path, \"File differente\") + (\" · più recente: \" + (\"PC\" if report[\"recency\"][path][\"choice\"] == \"local\" else \"GitHub\") if report.get(\"recency\", {}).get(path, {}).get(\"choice\") else \"\")"),
    ("            self._ensure_git_identity(repo)\n            code, _, err = self.git([\"add\", \"-A\"], cwd=repo)", "            self._ensure_git_identity(repo)\n            self._prepare_git_lfs(repo)\n            code, _, err = self.git([\"add\", \"-A\"], cwd=repo)"),
    ("                \"e crea un backup cifrato dei file locali. \"", "                \"e conserva un backup dei file locali (cifrato in modalità Vault). \""),
    ("            self.content, text=\"APRI CARTELLA BACKUP CIFRATI\",\n            command=lambda: os.startfile(os.path.join(APP_DIR, \"Backups\", \"ConflictRecovery\"))\n            if os.name == \"nt\" and os.path.isdir(os.path.join(APP_DIR, \"Backups\", \"ConflictRecovery\"))", "            self.content, text=\"APRI CARTELLA BACKUP\",\n            command=lambda: os.startfile(os.path.join(APP_DIR, \"Backups\"))\n            if os.name == \"nt\" and os.path.isdir(os.path.join(APP_DIR, \"Backups\"))"),
    ("\"La cartella dei backup cifrati verrà creata alla prima risoluzione.\"", "\"La cartella dei backup verrà creata alla prima risoluzione.\""),
]

def patch_source(source):
    for old, new in PATCHES:
        if source.count(old) != 1:
            raise RuntimeError("Interfaccia originale incompatibile con questa versione di SchoolHub")
        source = source.replace(old, new, 1)
    return source

def load_gui_source(module, path):
    module.__dict__["schoolhub_recent_conflicts"] = recent_conflicts
    module.__dict__["schoolhub_select_recent"] = select_recent
    source = patch_source(path.read_text(encoding="utf-8-sig"))
    exec(compile(source, str(path), "exec"), module.__dict__)
