#!/usr/bin/env python3
"""
Compliance Evidence Screenshot Bot — GUI

A graphical interface for the capture.py tool.
Provides profile/system/evidence selection, cookie import, configuration
editing, and one-click capture with optional timestamping.

Usage:
    python gui.py
    python gui.py --config config.yaml
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

import yaml
from PIL import Image, ImageDraw, ImageFont, ImageTk

# ── Paths ────────────────────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "config.yaml"
CAPTURE_SCRIPT = SCRIPT_DIR / "capture.py"
TIMESTAMP_SCRIPT = SCRIPT_DIR / "timestamp.py"
README_PATH = SCRIPT_DIR / "README.md"

# ── Capture mode choices ────────────────────────────────────────────────────
CAPTURE_MODES = ["viewport", "fullpage"]
VALID_POSITIONS = ["top-left", "top-right", "bottom-left", "bottom-right"]
TIMESTAMP_DEFAULTS = {
    "opacity": 200, "font_size": 28, "position": "bottom-right",
    "margin": 20, "bg_color": [0, 0, 0], "text_color": [255, 255, 255],
    "border_color": [255, 0, 0], "border_width": 3,
}
GUI_DEFAULTS = {
    "date_subfolder": True,
    "timestamp_after_capture": True,
    "maximize_window": False,
    "auto_import_har": True,
}

# ── Helpers ──────────────────────────────────────────────────────────────────

def load_config(path: Path) -> dict:
    with open(path, "r") as f:
        return yaml.safe_load(f) or {}


def save_config(path: Path, data: dict):
    with open(path, "w") as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False, allow_unicode=True)


def get_python() -> str:
    return sys.executable


# ── Main Window ──────────────────────────────────────────────────────────────

class ComplianceBotGUI(tk.Tk):

    def __init__(self, config_path: Path):
        super().__init__()
        self.title("Compliance Evidence Screenshot Bot")
        self.geometry("1100x780")
        self.minsize(900, 640)

        # Custom app icon (shield with checkmark)
        self._set_app_icon()

        self.config_path = config_path
        self.cfg = load_config(config_path)
        self.profiles: dict = self.cfg.get("profiles", {})
        self.systems: dict = self.cfg.get("systems", {})
        self.timestamp_cfg: dict = {**TIMESTAMP_DEFAULTS, **self.cfg.get("timestamp", {})}
        self.gui_cfg: dict = {**GUI_DEFAULTS, **self.cfg.get("gui", {})}

        # Apply window mode from persisted settings
        if self.gui_cfg.get("maximize_window"):
            self.state("zoomed")
        else:
            # Center window on screen
            self.update_idletasks()
            w, h = 1100, 780
            x = (self.winfo_screenwidth() - w) // 2
            y = (self.winfo_screenheight() - h) // 2
            self.geometry(f"{w}x{h}+{x}+{y}")
        self.gui_cfg: dict = {**GUI_DEFAULTS, **self.cfg.get("gui", {})}

        # Track checkbox vars per system and per evidence
        self.system_vars: dict[str, tk.BooleanVar] = {}
        self.evidence_vars: dict[str, dict[int, tk.BooleanVar]] = {}

        self._build_ui()

        # Auto-import HAR files on launch if enabled
        if self.gui_cfg.get("auto_import_har", True):
            self.after(200, self._auto_import_har)

    # ── App icon ─────────────────────────────────────────────────────────

    def _set_app_icon(self):
        """Use icon.png/jpg from project folder if available, otherwise keep default."""
        for name in ("icon.png", "icon.jpg", "icon.jpeg"):
            icon_path = SCRIPT_DIR / name
            if icon_path.exists():
                try:
                    img = Image.open(icon_path).resize((128, 128), Image.LANCZOS)
                    self._icon_image = ImageTk.PhotoImage(img)
                    self.iconphoto(True, self._icon_image)
                except Exception:
                    pass
                return

    # ── UI construction ──────────────────────────────────────────────────

    def _build_ui(self):
        # Define custom styles
        style = ttk.Style()
        style.configure("Bold.TCheckbutton", font=("TkDefaultFont", 0, "bold"))

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=6, pady=6)
        self.notebook = notebook

        self.capture_tab = ttk.Frame(notebook)
        self.config_tab = ttk.Frame(notebook)
        self.timestamp_tab = ttk.Frame(notebook)
        self.log_tab = ttk.Frame(notebook)
        notebook.add(self.capture_tab, text="  Capture  ")
        notebook.add(self.config_tab, text="  Configuration  ")
        notebook.add(self.timestamp_tab, text="  Timestamp  ")
        notebook.add(self.log_tab, text="  Log  ")

        self._config_dirty = False
        self._last_tab = None

        self._build_capture_tab()
        self._build_config_tab()
        self._build_timestamp_tab()
        self._build_log_tab()

        notebook.bind("<<NotebookTabChanged>>", self._on_tab_change)

        # ---- Menu bar ----
        menubar = tk.Menu(self)
        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="Open README", command=self._open_readme)
        menubar.add_cascade(label="Help", menu=help_menu)
        menubar.add_command(label="Quit", command=self._quit_app)
        self.config(menu=menubar)

    # ── Open README ──────────────────────────────────────────────────────

    def _open_readme(self):
        """Open the README file in the system viewer or show it in a dialog."""
        if README_PATH.exists():
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(README_PATH)])
            elif sys.platform == "win32":
                os.startfile(str(README_PATH))
            else:
                # Linux: try xdg-open, fall back to in-app viewer
                try:
                    subprocess.Popen(["xdg-open", str(README_PATH)])
                except FileNotFoundError:
                    self._show_readme_in_app()
        else:
            messagebox.showwarning("README", "README.md not found.")

    def _show_readme_in_app(self):
        text = README_PATH.read_text(encoding="utf-8")
        _show_text_dialog(self, "README", text)

    def _quit_app(self):
        if messagebox.askyesno("Quit", "Are you sure you want to quit?"):
            self.destroy()

    def _on_tab_change(self, event):
        """Warn when leaving the Configuration tab with unsaved changes."""
        current = self.notebook.select()
        prev = self._last_tab
        self._last_tab = current
        if not self._config_dirty:
            return
        if prev != str(self.config_tab):
            return
        # User is navigating away from config tab with unsaved changes
        if messagebox.askyesno(
            "Unsaved Changes",
            "You have unsaved configuration changes.\n\nSave now?",
        ):
            self._save_config()
        else:
            self._config_dirty = False

    # ── Capture Tab ──────────────────────────────────────────────────────

    def _build_capture_tab(self):
        frame = self.capture_tab

        # ---- Top bar: profile selector + options ----
        top = ttk.LabelFrame(frame, text="Run Settings")
        top.pack(fill="x", padx=8, pady=(8, 4))

        # Row 1: Profile
        r1 = ttk.Frame(top)
        r1.pack(fill="x", padx=6, pady=4)

        ttk.Label(r1, text="Profile:").pack(side="left")
        self.profile_var = tk.StringVar(value="(all systems)")
        profile_choices = ["(all systems)"] + list(self.profiles.keys())
        self.profile_cb = ttk.Combobox(r1, textvariable=self.profile_var,
                                       values=profile_choices, state="readonly", width=22)
        self.profile_cb.pack(side="left", padx=(4, 16))
        self.profile_cb.bind("<<ComboboxSelected>>", self._on_profile_change)

        # Profile description
        self.profile_desc_var = tk.StringVar(value="All systems selected")
        ttk.Label(r1, textvariable=self.profile_desc_var,
                  foreground="gray").pack(side="left")

        # Row 2: output dir, date-folder, timestamp
        r2 = ttk.Frame(top)
        r2.pack(fill="x", padx=6, pady=4)

        ttk.Label(r2, text="Output folder:").pack(side="left")
        self.output_var = tk.StringVar(value=str(SCRIPT_DIR / "evidence"))
        ttk.Entry(r2, textvariable=self.output_var, width=42).pack(side="left", padx=4)
        ttk.Button(r2, text="Browse…", command=self._browse_output).pack(side="left")

        self.date_folder_var = tk.BooleanVar(value=self.gui_cfg.get("date_subfolder", True))
        ttk.Checkbutton(r2, text="Date subfolder", variable=self.date_folder_var
                        ).pack(side="left", padx=(16, 4))

        self.timestamp_var = tk.BooleanVar(value=self.gui_cfg.get("timestamp_after_capture", True))
        ttk.Checkbutton(r2, text="Timestamp after capture", variable=self.timestamp_var
                        ).pack(side="left", padx=4)

        # Row 3: delay, no-overwrite, category filter
        r3 = ttk.Frame(top)
        r3.pack(fill="x", padx=6, pady=(4, 8))

        ttk.Label(r3, text="Default delay (s):").pack(side="left")
        self.delay_var = tk.IntVar(value=3)
        ttk.Spinbox(r3, textvariable=self.delay_var, from_=0, to=60,
                     width=4).pack(side="left", padx=(4, 16))

        self.no_overwrite_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(r3, text="Skip existing files",
                        variable=self.no_overwrite_var).pack(side="left", padx=4)

        ttk.Label(r3, text="Category filter:").pack(side="left", padx=(16, 0))
        self.category_var = tk.StringVar(value="")
        ttk.Entry(r3, textvariable=self.category_var, width=26).pack(side="left", padx=4)
        ttk.Label(r3, text="(comma-separated, case-insensitive, empty = all)",
                  foreground="gray").pack(side="left")

        # Live-filter evidence checkboxes when category text changes
        self.category_var.trace_add("write", lambda *_: self._apply_category_filter())

        # ---- Middle: system + evidence selection + cookie import ----
        mid_pane = ttk.PanedWindow(frame, orient="horizontal")
        mid_pane.pack(fill="both", expand=True, padx=8, pady=4)

        mid = ttk.LabelFrame(mid_pane, text="Systems & Evidence (check to include)")
        mid_pane.add(mid, weight=1)

        # Scrollable canvas
        canvas = tk.Canvas(mid, highlightthickness=0)
        scrollbar = ttk.Scrollbar(mid, orient="vertical", command=canvas.yview)
        self.evidence_frame = ttk.Frame(canvas)
        self.evidence_frame.bind(
            "<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas.create_window((0, 0), window=self.evidence_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        # Stretch inner frame to fill canvas width
        def _sync_frame_width(event):
            canvas.itemconfigure("all", width=event.width)
        canvas.bind("<Configure>", _sync_frame_width)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # Bind mousewheel (macOS trackpad + mouse)
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1 * event.delta), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _on_mousewheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        self._populate_evidence_tree()

        # ---- Right side: Cookie import panel ----
        cookie_frame = ttk.LabelFrame(mid_pane, text="Browser Sessions")
        mid_pane.add(cookie_frame, weight=0)

        ci = ttk.Frame(cookie_frame)
        ci.pack(fill="x", padx=8, pady=(8, 4))

        ttk.Label(ci, text="HAR folder:").pack(anchor="w")
        har_row = ttk.Frame(ci)
        har_row.pack(fill="x", pady=(2, 4))
        self.har_folder_var = tk.StringVar(value=str(SCRIPT_DIR / "har_imports"))
        ttk.Entry(har_row, textvariable=self.har_folder_var).pack(side="left", fill="x", expand=True)
        ttk.Button(har_row, text="Browse…", command=self._browse_har_folder).pack(side="left", padx=(4, 0))

        ttk.Label(ci, text="Drop .har files in this folder, then click Import.\n"
                  "Systems are detected automatically from URLs.",
                  foreground="gray", wraplength=220, justify="left").pack(anchor="w", pady=(0, 6))

        btn_row = ttk.Frame(ci)
        btn_row.pack(fill="x", pady=(0, 4))
        ttk.Button(btn_row, text="Import All", command=self._import_har_folder).pack(side="left")
        ttk.Button(btn_row, text="How to export?",
                   command=self._show_cookie_help).pack(side="left", padx=(8, 0))

        # ---- Session status list ----
        ttk.Separator(ci, orient="horizontal").pack(fill="x", pady=(8, 4))
        ttk.Label(ci, text="Session status:").pack(anchor="w")

        self.session_list = ttk.Treeview(ci, columns=("status",), show="tree",
                                          height=8, selectmode="none")
        self.session_list.column("#0", width=160, stretch=True)
        self.session_list.column("status", width=0, stretch=False)
        self.session_list.pack(fill="both", expand=True, pady=(2, 4))

        ttk.Button(ci, text="Select systems with session",
                   command=self._select_with_session).pack(fill="x", pady=(4, 4))

        self._refresh_session_status()

        # ---- Bottom buttons ----
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill="x", padx=8, pady=(4, 8))

        ttk.Button(btn_frame, text="Select All", command=self._select_all).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="Deselect All", command=self._deselect_all).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="Dry Run",
                   command=self._run_dry).pack(side="left", padx=(16, 2))
        ttk.Button(btn_frame, text="📖 README",
                   command=self._open_readme).pack(side="left", padx=(16, 2))
        ttk.Button(btn_frame, text="▶  Start Capture",
                   command=self._run_capture,
                   ).pack(side="right", padx=2)

    # ---- Evidence tree helpers ----

    @staticmethod
    def _sorted_evidence(evidence: list[dict]) -> list[tuple[int, dict]]:
        """Return (original_index, item) pairs sorted by category A-Z, then file_name."""
        indexed = list(enumerate(evidence))
        indexed.sort(key=lambda pair: (
            pair[1].get("category", "").lower(),
            pair[1].get("file_name", "").lower(),
        ))
        return indexed

    def _populate_evidence_tree(self):
        for w in self.evidence_frame.winfo_children():
            w.destroy()
        self.system_vars.clear()
        self.evidence_vars.clear()

        for sys_name, sys_cfg in self.systems.items():
            # Skip disabled systems in the Capture tab
            if sys_cfg.get("disabled"):
                continue

            svar = tk.BooleanVar(value=True)
            self.system_vars[sys_name] = svar
            self.evidence_vars[sys_name] = {}

            login_label = sys_cfg.get("login_url") or "public (no login)"
            sys_cb = ttk.Checkbutton(
                self.evidence_frame,
                text=f"  {sys_name.upper()}   —   {login_label}",
                variable=svar,
                command=lambda n=sys_name: self._toggle_system(n),
                style="Bold.TCheckbutton",
            )
            sys_cb.pack(anchor="w", padx=4, pady=(8, 0))

            if sys_name.startswith("aws"):
                hint = ttk.Label(self.evidence_frame,
                                 text="      ⚠  Remember to select the \"FullReadOnly\" role during AWS SSO login",
                                 foreground="#cc6600")
                hint.pack(anchor="w", padx=20)

            for idx, item in self._sorted_evidence(sys_cfg.get("evidence", [])):
                evar = tk.BooleanVar(value=True)
                self.evidence_vars[sys_name][idx] = evar
                cat = f" [{item.get('category', '')}]" if item.get("category") else ""
                label = f"{item['file_name']}{cat}  —  {item['description']}"
                ecb = ttk.Checkbutton(
                    self.evidence_frame, text=label, variable=evar,
                    command=lambda n=sys_name: self._on_evidence_toggle(n),
                )
                ecb.pack(anchor="w", padx=32)

    def _toggle_system(self, sys_name: str):
        val = self.system_vars[sys_name].get()
        for evar in self.evidence_vars.get(sys_name, {}).values():
            evar.set(val)

    def _on_evidence_toggle(self, sys_name: str):
        """Auto-select/deselect the parent system based on evidence state."""
        any_checked = any(v.get() for v in self.evidence_vars[sys_name].values())
        self.system_vars[sys_name].set(any_checked)

    def _apply_category_filter(self):
        """Check/uncheck evidence items based on the category filter text."""
        raw = self.category_var.get()
        cats = [c.strip().lower() for c in raw.split(",") if c.strip()]

        for sys_name, sys_cfg in self.systems.items():
            if sys_cfg.get("disabled"):
                continue
            evars = self.evidence_vars.get(sys_name, {})
            evidence = sys_cfg.get("evidence", [])
            for idx, evar in evars.items():
                if not cats:
                    evar.set(True)
                else:
                    item_cat = evidence[idx].get("category", "").lower()
                    evar.set(item_cat in cats)
            # Update system checkbox
            any_checked = any(v.get() for v in evars.values())
            self.system_vars[sys_name].set(any_checked)

    def _on_profile_change(self, _event=None):
        selected = self.profile_var.get()
        if selected == "(all systems)":
            for svar in self.system_vars.values():
                svar.set(True)
            for evars in self.evidence_vars.values():
                for evar in evars.values():
                    evar.set(True)
            self.profile_desc_var.set("All systems selected (excluding disabled)")
        else:
            profile = self.profiles.get(selected, {})
            allowed = profile.get("systems", [])
            self.profile_desc_var.set(profile.get("description", ""))
            for sys_name, svar in self.system_vars.items():
                enabled = sys_name in allowed
                svar.set(enabled)
                for evar in self.evidence_vars.get(sys_name, {}).values():
                    evar.set(enabled)

    def _select_all(self):
        for svar in self.system_vars.values():
            svar.set(True)
        for evars in self.evidence_vars.values():
            for evar in evars.values():
                evar.set(True)

    def _deselect_all(self):
        for svar in self.system_vars.values():
            svar.set(False)
        for evars in self.evidence_vars.values():
            for evar in evars.values():
                evar.set(False)

    def _log_append(self, text: str):
        """Append text to the log tab (thread-safe)."""
        def _do():
            self.log_text.config(state="normal")
            self.log_text.insert("end", text)
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        self.log_text.after(0, _do)

    def _clear_log(self):
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")

    def _open_run_log(self):
        """Open the most recent run_log.json in the output directory."""
        output_dir = Path(self.output_var.get())
        if self.date_folder_var.get():
            output_dir = output_dir / datetime.now().strftime("%Y-%m-%d")
        run_log = output_dir / "run_log.json"
        if not run_log.exists():
            # Try without date subfolder
            run_log = Path(self.output_var.get()) / "run_log.json"
        if run_log.exists():
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(run_log)])
            elif sys.platform == "win32":
                os.startfile(str(run_log))
            else:
                try:
                    subprocess.Popen(["xdg-open", str(run_log)])
                except FileNotFoundError:
                    text = run_log.read_text(encoding="utf-8")
                    _show_text_dialog(self, "run_log.json", text)
        else:
            messagebox.showinfo("Run Log", "No run_log.json found yet.\nRun a capture first.")

    # ── Log Tab ──────────────────────────────────────────────────────────

    def _build_log_tab(self):
        frame = self.log_tab

        self.log_text = scrolledtext.ScrolledText(
            frame, wrap="word", state="disabled", font=("Menlo", 11),
        )
        self.log_text.pack(fill="both", expand=True, padx=8, pady=(8, 4))

        btn_bar = ttk.Frame(frame)
        btn_bar.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(btn_bar, text="Clear Log", command=self._clear_log).pack(side="left", padx=2)
        ttk.Button(btn_bar, text="Open run_log.json", command=self._open_run_log).pack(side="left", padx=2)

        self._continue_btn = ttk.Button(
            btn_bar, text="Continue  ↵", command=self._send_enter,
            state="disabled",
        )
        self._continue_btn.pack(side="left", padx=(16, 2))
        self._running_proc = None

    # ── Timestamp Tab ────────────────────────────────────────────────────

    def _build_timestamp_tab(self):
        frame = self.timestamp_tab

        ttk.Label(frame, text="Apply timestamps to an evidence folder",
                  font=("", 12, "bold")).pack(anchor="w", padx=8, pady=(12, 4))
        ttk.Label(frame, text="Select an evidence folder containing manifest.json. "
                  "Timestamped copies are saved into a 'timestamped/' subfolder.",
                  foreground="gray", wraplength=800).pack(anchor="w", padx=8, pady=(0, 8))

        # Folder picker
        folder_frame = ttk.LabelFrame(frame, text="Evidence Folder")
        folder_frame.pack(fill="x", padx=8, pady=4)

        row = ttk.Frame(folder_frame)
        row.pack(fill="x", padx=6, pady=6)

        self.wm_folder_var = tk.StringVar(
            value=str(SCRIPT_DIR / "evidence" / datetime.now().strftime("%Y-%m-%d"))
        )
        ttk.Entry(row, textvariable=self.wm_folder_var, width=60).pack(side="left", padx=(0, 4))
        ttk.Button(row, text="Browse…", command=self._browse_wm_folder).pack(side="left")

        # Quick-pick: list existing date folders
        evidence_dir = SCRIPT_DIR / "evidence"
        if evidence_dir.is_dir():
            date_dirs = sorted(
                [d.name for d in evidence_dir.iterdir() if d.is_dir() and not d.name.startswith(".")],
                reverse=True,
            )
            if date_dirs:
                pick_frame = ttk.Frame(folder_frame)
                pick_frame.pack(fill="x", padx=6, pady=(0, 6))
                ttk.Label(pick_frame, text="Quick pick:").pack(side="left")
                self._wm_quick_var = tk.StringVar()
                cb = ttk.Combobox(pick_frame, textvariable=self._wm_quick_var,
                                  values=date_dirs, state="readonly", width=20)
                cb.pack(side="left", padx=4)
                cb.bind("<<ComboboxSelected>>", lambda e: self.wm_folder_var.set(
                    str(evidence_dir / self._wm_quick_var.get())))

        # Run button
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Button(btn_frame, text="▶  Apply Timestamp",
                   command=self._run_timestamp).pack(side="left", padx=2)

    def _browse_wm_folder(self):
        path = filedialog.askdirectory(
            title="Select evidence folder (contains manifest.json)",
            initialdir=str(SCRIPT_DIR / "evidence"),
        )
        if path:
            self.wm_folder_var.set(path)

    def _run_timestamp(self):
        folder = self.wm_folder_var.get().strip()
        if not folder:
            messagebox.showwarning("Timestamp", "No folder selected.")
            return
        p = Path(folder)
        if not p.is_dir():
            messagebox.showwarning("Timestamp", f"Folder not found:\n{folder}")
            return
        if not (p / "manifest.json").exists():
            if not messagebox.askyesno(
                "Timestamp",
                f"No manifest.json found in:\n{folder}\n\nContinue anyway?"
            ):
                return
        cmd = [get_python(), str(TIMESTAMP_SCRIPT), folder]
        self._run_in_log(cmd, "Timestamp")

    # ---- Cookie / session import ----

    def _browse_har_folder(self):
        d = filedialog.askdirectory(title="Select folder containing HAR files")
        if d:
            self.har_folder_var.set(d)

    def _import_har_folder(self):
        """Scan the HAR folder, auto-detect systems, and import all cookies."""
        from capture import detect_system_from_har, import_cookies_to_session

        folder = Path(self.har_folder_var.get())
        if not folder.is_dir():
            folder.mkdir(parents=True, exist_ok=True)
            messagebox.showinfo("Import", f"Created folder:\n{folder}\n\nDrop your .har files there and try again.")
            return

        har_files = list(folder.glob("*.har"))
        if not har_files:
            messagebox.showinfo("Import", f"No .har files found in:\n{folder}")
            return

        import io
        from contextlib import redirect_stdout

        self._log_append(f"\n{'=' * 50}\n  Importing {len(har_files)} HAR file(s)…\n{'=' * 50}\n")
        imported = 0
        for har_file in har_files:
            system = detect_system_from_har(str(har_file), self.systems)
            if not system:
                self._log_append(f"  [SKIP]  {har_file.name} — no matching system\n")
                continue
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    import_cookies_to_session(
                        str(har_file), system, str(SCRIPT_DIR / "sessions"))
                self._log_append(buf.getvalue())
                # Update config
                rel_path = str(Path("sessions") / f"{system}.json")
                if system in self.systems:
                    self.systems[system]["session_file"] = rel_path
                imported += 1
            except Exception as e:
                self._log_append(f"  [FAIL]  {har_file.name} → {system} — {e}\n")

        # Save config with all updated session_file entries
        self.cfg["systems"] = self.systems
        save_config(self.config_path, self.cfg)
        self._refresh_session_status()
        self._log_append(f"\n  Done — imported sessions for {imported}/{len(har_files)} file(s).\n")
        # Switch to log tab so user sees the output
        self.notebook.select(self.log_tab)

    def _auto_import_har(self):
        """Auto-import HAR files on launch, but only if newer than existing session."""
        from capture import detect_system_from_har, import_cookies_to_session
        import io
        from contextlib import redirect_stdout

        folder = Path(self.har_folder_var.get())
        if not folder.is_dir():
            return

        har_files = list(folder.glob("*.har"))
        if not har_files:
            return

        sessions_dir = SCRIPT_DIR / "sessions"
        to_import = []
        for har_file in har_files:
            system = detect_system_from_har(str(har_file), self.systems)
            if not system:
                continue
            session_path = sessions_dir / f"{system}.json"
            # Only import if session doesn't exist or HAR is newer
            if session_path.exists() and har_file.stat().st_mtime <= session_path.stat().st_mtime:
                continue
            to_import.append((har_file, system))

        if not to_import:
            return

        self._log_append(f"\n{'=' * 50}\n  Auto-importing {len(to_import)} newer HAR file(s)…\n{'=' * 50}\n")
        imported = 0
        for har_file, system in to_import:
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    import_cookies_to_session(
                        str(har_file), system, str(sessions_dir))
                self._log_append(buf.getvalue())
                rel_path = str(Path("sessions") / f"{system}.json")
                if system in self.systems:
                    self.systems[system]["session_file"] = rel_path
                imported += 1
            except Exception as e:
                self._log_append(f"  [FAIL]  {har_file.name} → {system} — {e}\n")

        if imported:
            self.cfg["systems"] = self.systems
            save_config(self.config_path, self.cfg)
            self._refresh_session_status()
        self._log_append(f"\n  Auto-import done — {imported} session(s) updated.\n")

    def _systems_with_session(self) -> list[str]:
        """Return list of system names that have a valid session file."""
        result = []
        for sys_name, sys_cfg in self.systems.items():
            sf = sys_cfg.get("session_file", "")
            if sf and Path(sf).exists():
                result.append(sys_name)
        return result

    def _select_with_session(self):
        """Select only systems that have a session file."""
        with_session = set(self._systems_with_session())
        for sys_name, svar in self.system_vars.items():
            svar.set(sys_name in with_session)
        for sys_name, evars in self.evidence_vars.items():
            for evar in evars.values():
                evar.set(sys_name in with_session)

    def _refresh_session_status(self):
        """Update the session status treeview."""
        tree = self.session_list
        tree.delete(*tree.get_children())
        for sys_name in self.systems:
            session_file = self.systems[sys_name].get("session_file", "")
            session_path = Path(session_file) if session_file else None
            if session_path and session_path.exists():
                tag = "has_session"
                label = f"✓  {sys_name}"
            else:
                tag = "no_session"
                label = f"✗  {sys_name}"
            tree.insert("", "end", text=label, tags=(tag,))
        tree.tag_configure("has_session", foreground="green")
        tree.tag_configure("no_session", foreground="gray")

    def _show_cookie_help(self):
        help_text = (
            "How to export cookies from your browser\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "RECOMMENDED: Export as HAR from Firefox (no extensions needed)\n\n"
            "FIREFOX (recommended):\n"
            "  1. Open the site and log in.\n"
            "  2. Open DevTools (F12) → Network tab.\n"
            "  3. Reload the page to capture requests.\n"
            "  4. Click the gear icon (⚙) in the Network toolbar.\n"
            "  5. Select 'Save All As HAR'.\n"
            "  6. Save to the HAR folder shown in the panel.\n"
            "  7. Repeat for each site, then click 'Import All'.\n\n"
            "The tool auto-detects which system each HAR belongs\n"
            "to by matching domains against your config.\n\n"
            "NOTE ON CHROME / EDGE:\n"
            "  Chrome's HAR export strips all cookies and session\n"
            "  data, making it unusable. Use Firefox instead.\n\n"
            "TIPS:\n"
            "  • Export while you are logged in to the site.\n"
            "  • Cookies expire — re-export if sessions stop working.\n"
            "  • SharePoint & GitLab often require MFA; importing\n"
            "    cookies lets you skip re-authenticating each run."
        )
        _show_text_dialog(self, "How to Export Browser Cookies", help_text)

    # ---- Browse output ----

    def _browse_output(self):
        d = filedialog.askdirectory(title="Select output folder")
        if d:
            self.output_var.set(d)

    # ---- Capture execution ----

    def _get_selected_systems(self) -> list[str]:
        return [name for name, var in self.system_vars.items() if var.get()]

    def _build_capture_cmd(self, *, dry_run=False) -> list[str]:
        cmd = [get_python(), str(CAPTURE_SCRIPT), "--config", str(self.config_path)]

        selected = self._get_selected_systems()
        if not selected:
            return []
        cmd += ["--systems"] + selected

        cmd += ["--output", self.output_var.get()]
        cmd += ["--delay", str(self.delay_var.get())]

        # Build per-system evidence index filter
        ev_filters = []
        for sys_name in selected:
            evars = self.evidence_vars.get(sys_name, {})
            if not evars:
                continue
            checked = [idx for idx, var in evars.items() if var.get()]
            if len(checked) < len(evars):  # not all selected → filter
                ev_filters.append(f"{sys_name}:{','.join(str(i) for i in checked)}")
        if ev_filters:
            cmd += ["--evidence-filter"] + ev_filters

        if self.no_overwrite_var.get():
            cmd.append("--no-overwrite")

        cats = [c.strip() for c in self.category_var.get().split(",") if c.strip()]
        if cats:
            cmd += ["--categories"] + cats

        if dry_run:
            cmd.append("--dry-run")

        return cmd

    def _run_dry(self):
        cmd = self._build_capture_cmd(dry_run=True)
        if not cmd:
            messagebox.showwarning("Dry Run", "No systems selected.")
            return
        self._run_in_log(cmd, "Dry Run Output")

    def _run_capture(self):
        selected = self._get_selected_systems()
        if not selected:
            messagebox.showwarning("Capture", "No systems selected.")
            return

        cmd = self._build_capture_cmd()
        if not cmd:
            return
        label = "Capture"

        # Confirm
        msg = f"Start capture for {len(selected)} system(s)?\n\n" + "\n".join(
            f"  • {s.upper()}" for s in selected
        )
        if not messagebox.askyesno(label, msg):
            return

        self._run_in_log(cmd, label, timestamp_after=self.timestamp_var.get())

    def _send_enter(self):
        """Send a newline to the running subprocess (e.g. after manual login)."""
        proc = self._running_proc
        if proc and proc.stdin and proc.poll() is None:
            try:
                proc.stdin.write("\n")
                proc.stdin.flush()
            except OSError:
                pass

    def _set_continue_btn(self, enabled: bool):
        self._continue_btn.configure(state="normal" if enabled else "disabled")

    def _run_in_log(self, cmd: list[str], title: str, *, timestamp_after=False):
        # Separator between runs (don't clear previous output)
        self._log_append(f"\n{'═' * 60}\n")
        # Switch to the Log tab so the user sees the output
        self.notebook.select(self.log_tab)
        self._log_append(f"[{title}] $ {' '.join(cmd)}\n\n")

        def run_thread():
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1,
                )
                self._running_proc = proc
                self.after(0, self._set_continue_btn, True)
                for line in proc.stdout:
                    self._log_append(line)
                proc.wait()
                self._running_proc = None
                self.after(0, self._set_continue_btn, False)
                self._log_append(f"\n{'─' * 50}\nProcess exited with code {proc.returncode}\n")

                if timestamp_after and proc.returncode == 0:
                    output_dir = self.output_var.get()
                    if self.date_folder_var.get():
                        output_dir = str(
                            Path(output_dir) / datetime.now().strftime("%Y-%m-%d")
                        )
                    ts_cmd = [get_python(), str(TIMESTAMP_SCRIPT), output_dir]
                    self._log_append(f"\n{'─' * 50}\nRunning timestamp...\n$ {' '.join(ts_cmd)}\n\n")
                    proc2 = subprocess.Popen(
                        ts_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, bufsize=1,
                    )
                    for line in proc2.stdout:
                        self._log_append(line)
                    proc2.wait()
                    self._log_append(f"\nTimestamp exited with code {proc2.returncode}\n")

            except Exception as e:
                self._log_append(f"\nError: {e}\n")
            finally:
                self._running_proc = None
                self.after(0, self._set_continue_btn, False)

        threading.Thread(target=run_thread, daemon=True).start()

    # ── Configuration Tab ────────────────────────────────────────────────

    def _build_config_tab(self):
        frame = self.config_tab

        panes = ttk.PanedWindow(frame, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=8, pady=8)

        # ---- Left: tree view of systems / evidence ----
        left = ttk.Frame(panes)
        panes.add(left, weight=1)

        ttk.Label(left, text="Systems & Evidence", font=("", 12, "bold")).pack(anchor="w")

        tree_frame = ttk.Frame(left)
        tree_frame.pack(fill="both", expand=True, pady=4)

        self.tree = ttk.Treeview(tree_frame, columns=("type", "detail"), show="tree headings")
        self.tree.heading("#0", text="Name")
        self.tree.heading("type", text="Type")
        self.tree.heading("detail", text="Detail")
        self.tree.column("#0", width=220, minwidth=150)
        self.tree.column("type", width=90, minwidth=70)
        self.tree.column("detail", width=280, minwidth=150)

        tsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        tsb.pack(side="right", fill="y")

        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self._populate_tree()

        # Tree action buttons
        tree_btns = ttk.Frame(left)
        tree_btns.pack(fill="x", pady=4)
        ttk.Button(tree_btns, text="Add System…", command=self._add_system).pack(side="left", padx=2)
        ttk.Button(tree_btns, text="Add Evidence…", command=self._add_evidence).pack(side="left", padx=2)
        ttk.Button(tree_btns, text="Delete Selected", command=self._delete_selected).pack(side="left", padx=2)
        ttk.Button(tree_btns, text="Reload Config", command=self._reload_config).pack(side="right", padx=2)
        ttk.Button(tree_btns, text="Save Config", command=self._save_config).pack(side="right", padx=2)

        # ---- Right: detail editor (scrollable) ----
        right = ttk.Frame(panes)
        panes.add(right, weight=2)

        ttk.Label(right, text="Edit Details", font=("", 12, "bold")).pack(anchor="w")

        # Scrollable container for the detail panel
        detail_container = ttk.Frame(right)
        detail_container.pack(fill="both", expand=True, pady=4)

        detail_canvas = tk.Canvas(detail_container, highlightthickness=0)
        detail_vsb = ttk.Scrollbar(detail_container, orient="vertical", command=detail_canvas.yview)
        detail_hsb = ttk.Scrollbar(detail_container, orient="horizontal", command=detail_canvas.xview)
        self.detail_frame = ttk.Frame(detail_canvas)
        self.detail_frame.bind(
            "<Configure>", lambda e: detail_canvas.configure(scrollregion=detail_canvas.bbox("all"))
        )
        detail_canvas.create_window((0, 0), window=self.detail_frame, anchor="nw")
        detail_canvas.configure(yscrollcommand=detail_vsb.set, xscrollcommand=detail_hsb.set)

        detail_canvas.grid(row=0, column=0, sticky="nsew")
        detail_vsb.grid(row=0, column=1, sticky="ns")
        detail_hsb.grid(row=1, column=0, sticky="ew")
        detail_container.rowconfigure(0, weight=1)
        detail_container.columnconfigure(0, weight=1)

        # Mousewheel for detail panel
        def _detail_mousewheel(event):
            detail_canvas.yview_scroll(-1 * (event.delta // 120 or (1 if event.delta > 0 else -1)), "units")
        detail_canvas.bind("<Enter>", lambda e: detail_canvas.bind_all("<MouseWheel>", _detail_mousewheel))
        detail_canvas.bind("<Leave>", lambda e: detail_canvas.unbind_all("<MouseWheel>"))

        # Placeholder
        self._show_detail_placeholder()

    def _populate_tree(self):
        self.tree.delete(*self.tree.get_children())

        # Run settings node
        self.tree.insert("", "end", iid="cfg:gui",
                         text="⚙ Run Settings", values=("config", ""))

        # Timestamp settings node
        self.tree.insert("", "end", iid="cfg:timestamp",
                         text="⚙ Timestamp Settings", values=("config", ""))

        for sys_name, sys_cfg in self.systems.items():
            login = sys_cfg.get("login_url") or "public"
            disabled_tag = " [DISABLED]" if sys_cfg.get("disabled") else ""
            sid = self.tree.insert("", "end", iid=f"sys:{sys_name}",
                                   text=f"{sys_name.upper()}{disabled_tag}",
                                   values=("system", login))
            for idx, item in self._sorted_evidence(sys_cfg.get("evidence", [])):
                cat = item.get("category", "")
                self.tree.insert(sid, "end", iid=f"evi:{sys_name}:{idx}",
                                 text=item["file_name"],
                                 values=("evidence", cat))

    # ---- Detail panels ----

    def _show_detail_placeholder(self):
        for w in self.detail_frame.winfo_children():
            w.destroy()
        ttk.Label(self.detail_frame, text="Select a system or evidence item to edit.",
                  foreground="gray").pack(pady=40)

    def _on_tree_select(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        item_id = sel[0]
        if item_id == "cfg:gui":
            self._show_gui_settings_detail()
        elif item_id == "cfg:timestamp":
            self._show_timestamp_detail()
        elif item_id.startswith("sys:"):
            sys_name = item_id[4:]
            self._show_system_detail(sys_name)
        elif item_id.startswith("evi:"):
            parts = item_id.split(":")
            sys_name, idx = parts[1], int(parts[2])
            self._show_evidence_detail(sys_name, idx)

    def _show_system_detail(self, sys_name: str):
        for w in self.detail_frame.winfo_children():
            w.destroy()

        sys_cfg = self.systems[sys_name]
        parent = self.detail_frame

        ttk.Label(parent, text=f"System: {sys_name.upper()}", font=("", 11, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

        fields = {}
        row = 1

        def add_field(label, key, default="", width=50):
            nonlocal row
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            var = tk.StringVar(value=str(sys_cfg.get(key, default)))
            ttk.Entry(parent, textvariable=var, width=width).grid(row=row, column=1, sticky="ew", pady=2)
            fields[key] = var
            row += 1

        add_field("Login URL:", "login_url", "")
        add_field("Max Tabs:", "max_tabs", "3", width=8)
        add_field("Default Delay (s):", "delay", "", width=8)
        add_field("Page Timeout (s):", "page_timeout", "", width=8)
        add_field("Session File:", "session_file", "")

        # Disabled toggle
        disabled_var = tk.BooleanVar(value=bool(sys_cfg.get("disabled")))
        ttk.Checkbutton(parent, text="Disabled (hidden from Capture tab)",
                        variable=disabled_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(8, 0))
        row += 1

        parent.columnconfigure(1, weight=1)

        def save():
            for key, var in fields.items():
                val = var.get().strip()
                if not val or val == "None":
                    sys_cfg.pop(key, None)
                elif key in ("max_tabs", "page_timeout"):
                    try:
                        sys_cfg[key] = int(val)
                    except ValueError:
                        pass
                elif key == "delay":
                    try:
                        sys_cfg[key] = int(val)
                    except ValueError:
                        pass
                else:
                    sys_cfg[key] = val
            # Handle disabled flag
            if disabled_var.get():
                sys_cfg["disabled"] = True
            else:
                sys_cfg.pop("disabled", None)
            self._populate_tree()
            self._populate_evidence_tree()
            self._config_dirty = True

        ttk.Button(parent, text="Apply Changes", command=save).grid(
            row=row, column=0, columnspan=2, pady=12, sticky="w")

    def _show_evidence_detail(self, sys_name: str, idx: int):
        for w in self.detail_frame.winfo_children():
            w.destroy()

        item = self.systems[sys_name]["evidence"][idx]
        parent = self.detail_frame

        ttk.Label(parent, text=f"Evidence: {item['file_name']}", font=("", 11, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        ttk.Label(parent, text=f"System: {sys_name.upper()}", foreground="gray").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(0, 8))

        fields = {}
        row = 2

        def add_field(label, key, default="", width=60):
            nonlocal row
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            var = tk.StringVar(value=str(item.get(key, default)))
            ttk.Entry(parent, textvariable=var, width=width).grid(row=row, column=1, sticky="ew", pady=2)
            fields[key] = var
            row += 1

        add_field("URL:", "url")
        add_field("File Name:", "file_name")
        add_field("Description:", "description")
        add_field("Category:", "category", "")

        # Capture mode dropdown
        ttk.Label(parent, text="Capture Mode:").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        current_mode = item.get("capture_mode", "viewport")
        mode_var = tk.StringVar(value=str(current_mode))
        mode_values = CAPTURE_MODES + [str(current_mode)] if isinstance(current_mode, int) else CAPTURE_MODES
        ttk.Combobox(parent, textvariable=mode_var, values=list(set(mode_values)),
                     width=15).grid(row=row, column=1, sticky="w", pady=2)
        fields["capture_mode"] = mode_var
        row += 1

        # Viewport (right below capture mode)
        vp = item.get("viewport", {})
        ttk.Label(parent, text="Viewport:").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        vp_frame = ttk.Frame(parent)
        vp_frame.grid(row=row, column=1, sticky="w", pady=2)
        ttk.Label(vp_frame, text="W:").pack(side="left")
        vp_w_var = tk.StringVar(value=str(vp.get("width", "")))
        ttk.Entry(vp_frame, textvariable=vp_w_var, width=6).pack(side="left", padx=(0, 8))
        ttk.Label(vp_frame, text="H:").pack(side="left")
        vp_h_var = tk.StringVar(value=str(vp.get("height", "")))
        ttk.Entry(vp_frame, textvariable=vp_h_var, width=6).pack(side="left")
        ttk.Label(vp_frame, text="  empty = current screen size", foreground="gray").pack(side="left", padx=(8, 0))
        row += 1

        add_field("Delay (s):", "delay", "", width=8)
        add_field("Page Timeout (s):", "page_timeout", "", width=8)
        add_field("Wait For Selector:", "wait_for_selector", "")
        add_field("Type Text:", "type_text", "")
        add_field("Type Selector:", "type_selector", "")
        add_field("Click Selector:", "click_selector", "")
        add_field("Click Pause (s):", "click_pause", "", width=8)
        add_field("Click All Selector:", "click_all", "")
        add_field("Click All Pause (s):", "click_all_pause", "", width=8)
        add_field("Expand Selector:", "expand_selector", "")
        row += 1

        parent.columnconfigure(1, weight=1)

        def save():
            for key, var in fields.items():
                val = var.get().strip()
                if not val or val == "None":
                    item.pop(key, None)
                elif key in ("delay", "page_timeout", "click_pause", "click_all_pause"):
                    try:
                        item[key] = int(val)
                    except ValueError:
                        pass
                elif key == "capture_mode":
                    if val == "fullpage":
                        item[key] = "fullpage"
                    elif val == "viewport":
                        item.pop(key, None)  # viewport is the default
                    else:
                        try:
                            item[key] = int(val)
                        except ValueError:
                            item[key] = val
                else:
                    item[key] = val

            # Viewport
            w_val = vp_w_var.get().strip()
            h_val = vp_h_var.get().strip()
            if w_val and h_val:
                try:
                    item["viewport"] = {"width": int(w_val), "height": int(h_val)}
                except ValueError:
                    pass
            else:
                item.pop("viewport", None)

            self._populate_tree()
            self._config_dirty = True

        def test_capture():
            cmd = [
                get_python(), str(CAPTURE_SCRIPT),
                "--config", str(self.config_path),
                "--systems", sys_name,
                "--output", self.output_var.get(),
            ]
            self._run_in_log(cmd, f"Test: {item['file_name']}")

        btn_row = ttk.Frame(parent)
        btn_row.grid(row=row, column=0, columnspan=2, pady=12, sticky="w")
        ttk.Button(btn_row, text="Apply Changes", command=save).pack(side="left", padx=2)
        ttk.Button(btn_row, text="Test Capture This System", command=test_capture).pack(side="left", padx=8)

    # ---- Add / delete ----

    def _add_system(self):
        win = tk.Toplevel(self)
        win.title("Add New System")
        win.geometry("520x400")
        win.transient(self)
        win.grab_set()

        ttk.Label(win, text="Add a New System", font=("", 12, "bold")).pack(pady=(12, 8))

        form = ttk.Frame(win)
        form.pack(fill="x", padx=16)

        vars_ = {}

        def add_row(label, key, default="", width=40):
            r = ttk.Frame(form)
            r.pack(fill="x", pady=3)
            ttk.Label(r, text=label, width=16, anchor="w").pack(side="left")
            v = tk.StringVar(value=default)
            ttk.Entry(r, textvariable=v, width=width).pack(side="left", fill="x", expand=True)
            vars_[key] = v

        add_row("System Name:", "name", "my-system")
        add_row("Login URL:", "login_url", "https://")
        add_row("Max Tabs:", "max_tabs", "3", width=8)

        ttk.Label(win, text="Choose an existing system as a template (optional):",
                  foreground="gray").pack(padx=16, pady=(12, 2), anchor="w")

        template_var = tk.StringVar(value="(blank)")
        ttk.Combobox(win, textvariable=template_var,
                      values=["(blank)"] + list(self.systems.keys()),
                      state="readonly", width=24).pack(padx=16, anchor="w")

        info = ttk.Label(win, text="A blank system will have one example evidence entry.",
                         foreground="gray")
        info.pack(padx=16, pady=8, anchor="w")

        def on_create():
            name = vars_["name"].get().strip().lower().replace(" ", "-")
            if not name:
                messagebox.showwarning("Add System", "Please enter a system name.")
                return
            if name in self.systems:
                messagebox.showwarning("Add System", f"System '{name}' already exists.")
                return

            template = template_var.get()
            if template != "(blank)" and template in self.systems:
                import copy
                new_sys = copy.deepcopy(self.systems[template])
            else:
                new_sys = {
                    "evidence": [{
                        "url": "https://example.com",
                        "file_name": "example-evidence",
                        "description": "Describe what this evidence shows",
                        "category": "General",
                    }]
                }

            login = vars_["login_url"].get().strip()
            if login and login != "https://":
                new_sys["login_url"] = login
            else:
                new_sys.pop("login_url", None)

            try:
                new_sys["max_tabs"] = int(vars_["max_tabs"].get())
            except ValueError:
                pass

            self.systems[name] = new_sys
            self.system_vars[name] = tk.BooleanVar(value=True)
            self.evidence_vars[name] = {}
            self._populate_tree()
            self._populate_evidence_tree()
            win.destroy()
            self._config_dirty = True

        ttk.Button(win, text="Create System", command=on_create).pack(pady=12)

    def _add_evidence(self):
        sel = self.tree.selection()
        if sel and sel[0].startswith("sys:"):
            default_sys = sel[0][4:]
        elif sel and sel[0].startswith("evi:"):
            default_sys = sel[0].split(":")[1]
        else:
            default_sys = list(self.systems.keys())[0] if self.systems else ""

        win = tk.Toplevel(self)
        win.title("Add New Evidence")
        win.geometry("580x460")
        win.transient(self)
        win.grab_set()

        ttk.Label(win, text="Add New Evidence Item", font=("", 12, "bold")).pack(pady=(12, 8))

        form = ttk.Frame(win)
        form.pack(fill="x", padx=16)

        # System selector
        srow = ttk.Frame(form)
        srow.pack(fill="x", pady=3)
        ttk.Label(srow, text="System:", width=16, anchor="w").pack(side="left")
        sys_var = tk.StringVar(value=default_sys)
        ttk.Combobox(srow, textvariable=sys_var,
                      values=list(self.systems.keys()),
                      state="readonly", width=24).pack(side="left")

        vars_ = {}

        def add_row(label, key, default="", width=48):
            r = ttk.Frame(form)
            r.pack(fill="x", pady=3)
            ttk.Label(r, text=label, width=16, anchor="w").pack(side="left")
            v = tk.StringVar(value=default)
            ttk.Entry(r, textvariable=v, width=width).pack(side="left", fill="x", expand=True)
            vars_[key] = v

        add_row("URL:", "url", "https://")
        add_row("File Name:", "file_name", "my-evidence")
        add_row("Description:", "description", "")
        add_row("Category:", "category", "")

        # Capture mode
        mr = ttk.Frame(form)
        mr.pack(fill="x", pady=3)
        ttk.Label(mr, text="Capture Mode:", width=16, anchor="w").pack(side="left")
        mode_var = tk.StringVar(value="viewport")
        ttk.Combobox(mr, textvariable=mode_var, values=CAPTURE_MODES,
                      state="readonly", width=14).pack(side="left")

        add_row("Delay (s):", "delay", "", width=8)

        ttk.Label(win, text="Fill in at least URL, File Name, and Description.",
                  foreground="gray").pack(padx=16, pady=8, anchor="w")

        def on_create():
            sname = sys_var.get()
            if sname not in self.systems:
                messagebox.showwarning("Add Evidence", "Please select a valid system.")
                return

            url = vars_["url"].get().strip()
            fname = vars_["file_name"].get().strip()
            desc = vars_["description"].get().strip()

            if not url or not fname or not desc:
                messagebox.showwarning("Add Evidence", "URL, File Name, and Description are required.")
                return

            new_item = {"url": url, "file_name": fname, "description": desc}

            cat = vars_["category"].get().strip()
            if cat:
                new_item["category"] = cat

            mode = mode_var.get()
            if mode == "fullpage":
                new_item["capture_mode"] = "fullpage"

            delay = vars_["delay"].get().strip()
            if delay:
                try:
                    new_item["delay"] = int(delay)
                except ValueError:
                    pass

            self.systems[sname]["evidence"].append(new_item)
            self._populate_tree()
            self._populate_evidence_tree()
            win.destroy()
            self._config_dirty = True

        ttk.Button(win, text="Add Evidence", command=on_create).pack(pady=12)

    def _delete_selected(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Delete", "Select a system or evidence item first.")
            return

        item_id = sel[0]
        if item_id.startswith("sys:"):
            sys_name = item_id[4:]
            if not messagebox.askyesno("Delete System",
                                       f"Delete system '{sys_name}' and all its evidence?"):
                return
            del self.systems[sys_name]
            self.system_vars.pop(sys_name, None)
            self.evidence_vars.pop(sys_name, None)
        elif item_id.startswith("evi:"):
            parts = item_id.split(":")
            sys_name, idx = parts[1], int(parts[2])
            item = self.systems[sys_name]["evidence"][idx]
            if not messagebox.askyesno("Delete Evidence",
                                       f"Delete '{item['file_name']}' from {sys_name}?"):
                return
            self.systems[sys_name]["evidence"].pop(idx)

        self._populate_tree()
        self._populate_evidence_tree()
        self._show_detail_placeholder()
        self._config_dirty = True

    def _save_config(self):
        self.cfg["systems"] = self.systems
        self.cfg["profiles"] = self.profiles
        self.cfg["timestamp"] = self.timestamp_cfg
        self.cfg["gui"] = self.gui_cfg
        save_config(self.config_path, self.cfg)
        self._config_dirty = False
        self._populate_evidence_tree()

    def _reload_config(self):
        self.cfg = load_config(self.config_path)
        self.profiles = self.cfg.get("profiles", {})
        self.systems = self.cfg.get("systems", {})
        self.timestamp_cfg = {**TIMESTAMP_DEFAULTS, **self.cfg.get("timestamp", {})}
        self.gui_cfg = {**GUI_DEFAULTS, **self.cfg.get("gui", {})}
        # Apply persisted run settings to capture tab
        self.date_folder_var.set(self.gui_cfg.get("date_subfolder", True))
        self.timestamp_var.set(self.gui_cfg.get("timestamp_after_capture", True))
        self._populate_tree()
        self._populate_evidence_tree()
        # Update profile choices
        profile_choices = ["(all systems)"] + list(self.profiles.keys())
        self.profile_cb["values"] = profile_choices
        self.profile_var.set("(all systems)")
        self._show_detail_placeholder()
        messagebox.showinfo("Reloaded", "Configuration reloaded from disk.")

    # ── Run Settings editor ──────────────────────────────────────────────

    def _show_gui_settings_detail(self):
        for w in self.detail_frame.winfo_children():
            w.destroy()

        parent = self.detail_frame
        gui = self.gui_cfg

        ttk.Label(parent, text="Run Settings", font=("", 11, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 2))
        ttk.Label(parent, text="These settings are saved to config.yaml and persist across sessions.",
                  foreground="gray").grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 8))

        row = 2
        date_var = tk.BooleanVar(value=gui.get("date_subfolder", True))
        ttk.Checkbutton(parent, text="Date subfolder", variable=date_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=4)
        row += 1

        ts_var = tk.BooleanVar(value=gui.get("timestamp_after_capture", True))
        ttk.Checkbutton(parent, text="Timestamp after capture", variable=ts_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=4)
        row += 1

        max_var = tk.BooleanVar(value=gui.get("maximize_window", False))
        ttk.Checkbutton(parent, text="Start with maximized window", variable=max_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=4)
        row += 1

        auto_har_var = tk.BooleanVar(value=gui.get("auto_import_har", True))
        ttk.Checkbutton(parent, text="Auto-import HAR files on launch", variable=auto_har_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=4)
        row += 1

        def save():
            gui["date_subfolder"] = date_var.get()
            gui["timestamp_after_capture"] = ts_var.get()
            gui["maximize_window"] = max_var.get()
            gui["auto_import_har"] = auto_har_var.get()
            self.gui_cfg = gui
            # Sync capture tab checkboxes
            self.date_folder_var.set(gui["date_subfolder"])
            self.timestamp_var.set(gui["timestamp_after_capture"])
            self._config_dirty = True

        ttk.Button(parent, text="Apply Changes", command=save).grid(
            row=row, column=0, columnspan=3, pady=12, sticky="w")

    # ── Timestamp editor ─────────────────────────────────────────────────

    def _show_timestamp_detail(self):
        for w in self.detail_frame.winfo_children():
            w.destroy()

        parent = self.detail_frame
        wm = self.timestamp_cfg

        ttk.Label(parent, text="Timestamp Settings", font=("", 11, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 2))
        ttk.Label(parent, text="Configure the timestamp overlay added on top of each screenshot",
                  foreground="gray").grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 8))

        fields = {}
        row = 2

        def add_field(label, key, width=10):
            nonlocal row
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            val = wm.get(key, TIMESTAMP_DEFAULTS.get(key, ""))
            var = tk.StringVar(value=str(val))
            ttk.Entry(parent, textvariable=var, width=width).grid(row=row, column=1, sticky="w", pady=2)
            fields[key] = var
            row += 1

        # Position dropdown
        ttk.Label(parent, text="Position:").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        pos_var = tk.StringVar(value=wm.get("position", "bottom-right"))
        ttk.Combobox(parent, textvariable=pos_var, values=VALID_POSITIONS,
                     state="readonly", width=14).grid(row=row, column=1, sticky="w", pady=2)
        fields["position"] = pos_var
        row += 1

        add_field("Opacity (0-255):", "opacity")
        add_field("Font Size:", "font_size")
        add_field("Margin (px):", "margin")
        add_field("Border Width:", "border_width")

        # Color fields (as R,G,B)
        def add_color(label, key):
            nonlocal row
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            c = wm.get(key, TIMESTAMP_DEFAULTS[key])
            var = tk.StringVar(value=f"{c[0]},{c[1]},{c[2]}")
            ttk.Entry(parent, textvariable=var, width=14).grid(row=row, column=1, sticky="w", pady=2)
            fields[key] = var
            row += 1

        add_color("Background (R,G,B):", "bg_color")
        add_color("Text Color (R,G,B):", "text_color")
        add_color("Border Color (R,G,B):", "border_color")

        # Preview canvas
        ttk.Label(parent, text="Preview:", font=("", 10, "bold")).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(12, 4))
        row += 1

        preview_canvas = tk.Canvas(parent, width=380, height=200, bg="#e0e0e0",
                                   highlightthickness=1, highlightbackground="#999")
        preview_canvas.grid(row=row, column=0, columnspan=3, sticky="w", pady=2)
        self._wm_preview_canvas = preview_canvas
        self._wm_preview_photo = None  # prevent GC
        row += 1

        parent.columnconfigure(1, weight=1)

        def refresh_preview():
            """Render a timestamp preview — focused on showing the timestamp clearly."""
            try:
                opacity = int(fields["opacity"].get())
                font_size = int(fields["font_size"].get())
                margin = int(fields["margin"].get())
                border_width = int(fields["border_width"].get())
                position = fields["position"].get()
                bg = _parse_color(fields["bg_color"].get())
                fg = _parse_color(fields["text_color"].get())
                bc = _parse_color(fields["border_color"].get())
            except (ValueError, IndexError):
                return

            pw, ph = 380, 200

            # Build a simple background that looks like a page
            img = Image.new("RGBA", (pw, ph), (210, 215, 220, 255))
            draw = ImageDraw.Draw(img)
            draw.rectangle([0, 0, pw, 24], fill=(50, 60, 80, 255))
            for y_off in range(36, ph - 10, 14):
                draw.rectangle([16, y_off, pw - 16, y_off + 8], fill=(190, 195, 200, 255))

            overlay = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
            od = ImageDraw.Draw(overlay)

            # Scale font/margin/border proportionally: preview ~4x smaller than 1920
            scale = pw / 1920
            scaled_font = max(10, int(font_size * scale * 2.5))  # boost so it's readable
            scaled_margin = max(4, int(margin * scale * 1.5))
            scaled_border = max(1, int(border_width * scale * 2))
            scaled_padding = max(4, int(10 * scale * 2))

            try:
                font = ImageFont.truetype("Courier New.ttf", scaled_font)
            except OSError:
                try:
                    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", scaled_font)
                except OSError:
                    font = ImageFont.load_default()

            text = f"Captured: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
            bbox = od.textbbox((0, 0), text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]

            box_w = tw + scaled_padding * 2
            box_h = th + scaled_padding * 2
            if position == "top-left":
                x, y = scaled_margin, scaled_margin + 24  # below header
            elif position == "top-right":
                x, y = pw - box_w - scaled_margin, scaled_margin + 24
            elif position == "bottom-left":
                x, y = scaled_margin, ph - box_h - scaled_margin
            else:
                x, y = pw - box_w - scaled_margin, ph - box_h - scaled_margin

            # Clamp to visible area
            x = max(0, min(x, pw - box_w))
            y = max(0, min(y, ph - box_h))

            od.rectangle([x, y, x + box_w, y + box_h],
                         fill=(*bg, opacity), outline=(*bc, 255), width=scaled_border)
            od.text((x + scaled_padding, y + scaled_padding), text, font=font, fill=(*fg, 255))

            result = Image.alpha_composite(img, overlay).convert("RGB")
            photo = ImageTk.PhotoImage(result)
            self._wm_preview_photo = photo
            preview_canvas.delete("all")
            preview_canvas.create_image(0, 0, anchor="nw", image=photo)

        refresh_preview()

        # Bind live updates
        for var in fields.values():
            var.trace_add("write", lambda *_: refresh_preview())

        def save():
            try:
                wm["opacity"] = int(fields["opacity"].get())
                wm["font_size"] = int(fields["font_size"].get())
                wm["margin"] = int(fields["margin"].get())
                wm["border_width"] = int(fields["border_width"].get())
                wm["position"] = fields["position"].get()
                wm["bg_color"] = _parse_color(fields["bg_color"].get())
                wm["text_color"] = _parse_color(fields["text_color"].get())
                wm["border_color"] = _parse_color(fields["border_color"].get())
            except (ValueError, IndexError) as e:
                messagebox.showerror("Invalid Value", f"Check your inputs: {e}")
                return
            self.timestamp_cfg = wm
            self._config_dirty = True

        ttk.Button(parent, text="Apply Changes", command=save).grid(
            row=row, column=0, columnspan=3, pady=12, sticky="w")


# ── Utility functions ───────────────────────────────────────────────────────

def _parse_color(s: str) -> list[int]:
    """Parse 'R,G,B' string to [R, G, B] list."""
    parts = [int(x.strip()) for x in s.split(",")]
    if len(parts) != 3 or not all(0 <= v <= 255 for v in parts):
        raise ValueError(f"Invalid color: {s}")
    return parts


# ── Utility dialogs ──────────────────────────────────────────────────────────

def _show_text_dialog(parent, title: str, text: str):
    win = tk.Toplevel(parent)
    win.title(title)
    win.geometry("620x480")
    st = scrolledtext.ScrolledText(win, wrap="word", font=("Menlo", 11))
    st.pack(fill="both", expand=True, padx=8, pady=8)
    st.insert("1.0", text)
    st.config(state="disabled")
    ttk.Button(win, text="Close", command=win.destroy).pack(pady=6)


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Compliance Bot GUI")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG),
                        help="Path to config.yaml")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        print(f"Error: config file not found: {config_path}")
        sys.exit(1)

    app = ComplianceBotGUI(config_path)
    app.mainloop()


if __name__ == "__main__":
    main()
