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
if getattr(sys, 'frozen', False):
    # Running as PyInstaller bundle — resolve paths relative to the executable
    SCRIPT_DIR = Path(sys.executable).resolve().parent
else:
    SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "config.yaml"
CAPTURE_SCRIPT = SCRIPT_DIR / "capture.py"
TIMESTAMP_SCRIPT = SCRIPT_DIR / "timestamp.py"
README_PATH = SCRIPT_DIR / "README.md"

# ── Resolve templates for dynamic URLs ──────────────────────────────────────
from resolve import DYNAMIC_TEMPLATES, templates_for_system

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
    "save_session_after_login": True,
    "skip_existing_files": False,
    "firefox_profile": "(auto-detect)",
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


def _capture_cmd(extra_args: list[str] | None = None) -> list[str]:
    """Build the command prefix to invoke capture.py."""
    if getattr(sys, 'frozen', False):
        cmd = [sys.executable, "--mode", "capture"]
    else:
        cmd = [sys.executable, str(CAPTURE_SCRIPT)]
    if extra_args:
        cmd.extend(extra_args)
    return cmd


def _timestamp_cmd(extra_args: list[str] | None = None) -> list[str]:
    """Build the command prefix to invoke timestamp.py."""
    if getattr(sys, 'frozen', False):
        cmd = [sys.executable, "--mode", "timestamp"]
    else:
        cmd = [sys.executable, str(TIMESTAMP_SCRIPT)]
    if extra_args:
        cmd.extend(extra_args)
    return cmd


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

        # Firefox profile selection (used by import methods)
        saved_profile = self.gui_cfg.get("firefox_profile", "(auto-detect)")
        self.ff_profile_var = tk.StringVar(value=saved_profile)

        self._build_ui()

        # Migrate old-style session files ({system}.json → {system}.har.json)
        self._migrate_session_files()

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

        self.save_session_var = tk.BooleanVar(value=self.gui_cfg.get("save_session_after_login", True))
        ttk.Checkbutton(r2, text="Save session after login", variable=self.save_session_var
                        ).pack(side="left", padx=4)

        # Row 3: delay, no-overwrite, category filter
        r3 = ttk.Frame(top)
        r3.pack(fill="x", padx=6, pady=(4, 8))

        ttk.Label(r3, text="Default delay (s):").pack(side="left")
        self.delay_var = tk.IntVar(value=3)
        ttk.Spinbox(r3, textvariable=self.delay_var, from_=0, to=60,
                     width=4).pack(side="left", padx=(4, 16))

        self.no_overwrite_var = tk.BooleanVar(value=self.gui_cfg.get("skip_existing_files", False))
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
        mid_pane.add(mid, weight=3)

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

        # ---- Right side: Session status panel (compact) ----
        session_panel = ttk.LabelFrame(mid_pane, text="Sessions")
        session_panel.configure(width=300)
        mid_pane.add(session_panel, weight=1)

        sp = ttk.Frame(session_panel)
        sp.pack(fill="both", expand=True, padx=8, pady=(8, 4))

        # HAR import row
        har_lf = ttk.LabelFrame(sp, text="Import from HAR")
        har_lf.pack(fill="x", pady=(0, 6))
        har_inner = ttk.Frame(har_lf)
        har_inner.pack(fill="x", padx=6, pady=4)

        self.har_folder_var = tk.StringVar(value=str(SCRIPT_DIR / "har_imports"))
        har_row = ttk.Frame(har_inner)
        har_row.pack(fill="x")
        ttk.Entry(har_row, textvariable=self.har_folder_var, width=20).pack(side="left", fill="x", expand=True)
        ttk.Button(har_row, text="Browse…", command=self._browse_har_folder).pack(side="left", padx=(4, 0))

        har_btns = ttk.Frame(har_inner)
        har_btns.pack(fill="x", pady=(4, 0))
        ttk.Button(har_btns, text="Import All", command=self._import_har_folder).pack(side="left")
        ttk.Button(har_btns, text="Open folder",
                   command=self._open_har_folder).pack(side="left", padx=(8, 0))
        ttk.Button(har_btns, text="How to export?",
                   command=self._show_cookie_help).pack(side="left", padx=(8, 0))

        ttk.Separator(sp, orient="horizontal").pack(fill="x", pady=6)

        ttk.Label(sp, text="Uncheck to skip a session:").pack(anchor="w")

        # Scrollable session list
        sess_scroll_frame = ttk.Frame(sp)
        sess_scroll_frame.pack(fill="both", expand=True, pady=(2, 4))
        sess_canvas = tk.Canvas(sess_scroll_frame, highlightthickness=0, borderwidth=0)
        sess_scrollbar = ttk.Scrollbar(sess_scroll_frame, orient="vertical", command=sess_canvas.yview)
        self.session_frame = ttk.Frame(sess_canvas)

        self.session_frame.bind(
            "<Configure>",
            lambda e: sess_canvas.configure(scrollregion=sess_canvas.bbox("all")),
        )
        self._sess_canvas_win = sess_canvas.create_window((0, 0), window=self.session_frame, anchor="nw")
        sess_canvas.configure(yscrollcommand=sess_scrollbar.set)
        # Stretch inner frame to canvas width
        sess_canvas.bind(
            "<Configure>",
            lambda e: sess_canvas.itemconfigure(self._sess_canvas_win, width=e.width),
        )

        sess_canvas.pack(side="left", fill="both", expand=True)
        sess_scrollbar.pack(side="right", fill="y")

        # Mouse wheel scrolling
        def _on_sess_mousewheel(event):
            sess_canvas.yview_scroll(-1 * (event.delta // 120 or (-1 if event.delta < 0 else 1)), "units")
        sess_canvas.bind("<MouseWheel>", _on_sess_mousewheel)  # macOS / Windows
        sess_canvas.bind("<Button-4>", lambda e: sess_canvas.yview_scroll(-3, "units"))  # Linux up
        sess_canvas.bind("<Button-5>", lambda e: sess_canvas.yview_scroll(3, "units"))  # Linux down
        # Also bind on the inner frame so scrolling works when hovering over checkboxes
        self.session_frame.bind("<MouseWheel>", _on_sess_mousewheel)

        self.session_vars: dict[str, tk.BooleanVar] = {}

        sess_btn_row = ttk.Frame(sp)
        sess_btn_row.pack(fill="x", pady=(4, 4))
        ttk.Button(sess_btn_row, text="Check All",
                   command=self._check_all_sessions).pack(side="left", fill="x", expand=True)
        ttk.Button(sess_btn_row, text="Uncheck All",
                   command=self._uncheck_all_sessions).pack(side="left", fill="x", expand=True)
        ttk.Button(sess_btn_row, text="Clear All",
                   command=self._clear_all_sessions).pack(side="left", fill="x", expand=True)

        self._refresh_session_status()

        # ---- Bottom buttons ----
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill="x", padx=8, pady=(4, 8))

        ttk.Button(btn_frame, text="Select All", command=self._select_all).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="Select with session",
                   command=self._select_with_session).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="Deselect All", command=self._deselect_all).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="Dry Run",
                   command=self._run_dry).pack(side="left", padx=(16, 2))
        ttk.Button(btn_frame, text="📖 README",
                   command=self._open_readme).pack(side="left", padx=(16, 2))
        ttk.Button(btn_frame, text="▶  Start Capture",
                   command=self._run_capture,
                   ).pack(side="right", padx=2)
        ttk.Button(btn_frame, text="🔑 Login and Save Session",
                   command=self._login_save_session,
                   ).pack(side="right", padx=(2, 8))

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

        for sys_name, sys_cfg in sorted(self.systems.items()):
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
        """Append text to the log tab (thread-safe).

        Handles carriage-return (\\r) by replacing the current line,
        mimicking terminal in-place overwrite behaviour.
        """
        def _do():
            self.log_text.config(state="normal")
            if "\r" in text:
                # Split on \r; last segment is the "final" text for this line
                parts = text.split("\r")
                for part in parts[:-1]:
                    if part:
                        self.log_text.insert("end", part)
                # Overwrite: delete from start of current line, insert replacement
                last = parts[-1]
                self.log_text.delete("end-1c linestart", "end-1c")
                if last:
                    self.log_text.insert("end", last)
            else:
                self.log_text.insert("end", text)
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        self.log_text.after(0, _do)

    def _log_config_change(self, action: str):
        """Log a configuration change to the log tab with a timestamp."""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._log_append(f"  [{ts}]  CONFIG  {action}\n")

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

        self._abort_btn = ttk.Button(
            btn_bar, text="⛔  Abort", command=self._abort_capture,
            state="disabled",
        )
        self._abort_btn.pack(side="left", padx=(8, 2))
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

        self.ts_skip_existing_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(btn_frame, text="Skip existing timestamped files",
                        variable=self.ts_skip_existing_var).pack(side="left", padx=(2, 16))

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
        cmd = _timestamp_cmd([folder])
        if self.ts_skip_existing_var.get():
            cmd.append("--no-overwrite")
        self._run_in_log(cmd, "Timestamp")

    # ---- Cookie / session import ----

    def _browse_har_folder(self):
        d = filedialog.askdirectory(title="Select folder containing HAR files")
        if d:
            self.har_folder_var.set(d)

    def _open_har_folder(self):
        folder = Path(self.har_folder_var.get())
        folder.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["open", str(folder)])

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
            result = detect_system_from_har(str(har_file), self.systems)
            if result is None:
                self._log_append(f"  [SKIP]  {har_file.name} — no matching system\n")
                continue
            if isinstance(result, list):
                # Ambiguous — ask user to pick
                system = self._ask_har_system(har_file.name, result)
                if not system:
                    self._log_append(f"  [SKIP]  {har_file.name} — skipped (ambiguous)\n")
                    continue
            else:
                system = result
            try:
                ev_urls = [e["url"] for e in self.systems.get(system, {}).get("evidence", []) if e.get("url")]
                buf = io.StringIO()
                with redirect_stdout(buf):
                    import_cookies_to_session(
                        str(har_file), system, str(SCRIPT_DIR / "sessions"),
                        evidence_urls=ev_urls)
                self._log_append(buf.getvalue())
                # Update config — point session_file to the HAR session
                rel_path = str(Path("sessions") / f"{system}.har.json")
                if system in self.systems:
                    self.systems[system]["session_file"] = rel_path
                imported += 1
            except Exception as e:
                self._log_append(f"  [FAIL]  {har_file.name} → {system} — {e}\n")

        # Save config with all updated session_file entries
        self.cfg["systems"] = self.systems
        save_config(self.config_path, self.cfg)
        has_failures = imported < len(har_files)
        self._refresh_session_status()
        self._log_append(f"\n  Done — imported sessions for {imported}/{len(har_files)} file(s).\n")
        # Switch to log tab only if there were failures
        if has_failures:
            self.notebook.select(self.log_tab)

    def _ask_har_system(self, filename: str, candidates: list[str]) -> str | None:
        """Show a dialog asking the user to pick which system a HAR file belongs to."""
        win = tk.Toplevel(self)
        win.title("Select System for HAR Import")
        _center_window(win, self, 420, 220)
        win.transient(self)
        win.grab_set()

        ttk.Label(win, text="Multiple systems match this HAR file:",
                  font=("", 11, "bold")).pack(pady=(12, 4))
        ttk.Label(win, text=filename, foreground="gray").pack(pady=(0, 8))

        selected = tk.StringVar(value=candidates[0])
        for name in candidates:
            ttk.Radiobutton(win, text=name, variable=selected, value=name).pack(anchor="w", padx=32)

        result = [None]

        def on_ok():
            result[0] = selected.get()
            win.destroy()

        def on_skip():
            win.destroy()

        btn_row = ttk.Frame(win)
        btn_row.pack(pady=12)
        ttk.Button(btn_row, text="Import", command=on_ok).pack(side="left", padx=8)
        ttk.Button(btn_row, text="Skip", command=on_skip).pack(side="left", padx=8)

        win.wait_window()
        return result[0]

    def _migrate_session_files(self):
        """One-time migration: rename {system}.json → {system}.har.json."""
        sessions_dir = SCRIPT_DIR / "sessions"
        if not sessions_dir.is_dir():
            return
        changed = False
        for sys_name, sys_cfg in self.systems.items():
            sf = sys_cfg.get("session_file", "")
            if sf and sf.endswith(f"{sys_name}.json") and not sf.endswith((".har.json", ".login.json")):
                old_path = sessions_dir / f"{sys_name}.json"
                new_path = sessions_dir / f"{sys_name}.har.json"
                if old_path.exists() and not new_path.exists():
                    old_path.rename(new_path)
                    sys_cfg["session_file"] = str(Path("sessions") / f"{sys_name}.har.json")
                    changed = True
        if changed:
            save_config(self.config_path, self.cfg)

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
            result = detect_system_from_har(str(har_file), self.systems)
            if result is None or isinstance(result, list):
                continue  # Skip unmatched and ambiguous files on auto-import
            session_path = sessions_dir / f"{result}.har.json"
            # Only import if HAR session doesn't exist or HAR file is newer
            if session_path.exists() and har_file.stat().st_mtime <= session_path.stat().st_mtime:
                continue
            to_import.append((har_file, result))

        if not to_import:
            return

        self._log_append(f"\n{'=' * 50}\n  Auto-importing {len(to_import)} newer HAR file(s)…\n{'=' * 50}\n")
        imported = 0
        for har_file, system in to_import:
            try:
                ev_urls = [e["url"] for e in self.systems.get(system, {}).get("evidence", []) if e.get("url")]
                buf = io.StringIO()
                with redirect_stdout(buf):
                    import_cookies_to_session(
                        str(har_file), system, str(sessions_dir),
                        evidence_urls=ev_urls)
                self._log_append(buf.getvalue())
                rel_path = str(Path("sessions") / f"{system}.har.json")
                if system in self.systems:
                    # Only auto-switch to HAR session if no login session is active
                    current = self.systems[system].get("session_file", "")
                    if not current.endswith(".login.json"):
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
        """Return list of system names that have a valid and enabled session file."""
        result = []
        for sys_name, sys_cfg in self.systems.items():
            sf = sys_cfg.get("session_file", "")
            if sf and Path(sf).exists() and not sys_cfg.get("session_disabled"):
                result.append(sys_name)
        return result

    def _select_with_session(self):
        """Select only systems that have an enabled session file."""
        with_session = set(self._systems_with_session())
        for sys_name, svar in self.system_vars.items():
            svar.set(sys_name in with_session)
        for sys_name, evars in self.evidence_vars.items():
            for evar in evars.values():
                evar.set(sys_name in with_session)

    def _login_save_session(self):
        """Open a browser for selected systems, let the user log in, then save sessions."""
        selected = self._get_selected_systems()
        if not selected:
            messagebox.showwarning("Login & Save", "No systems selected.\nSelect the systems you want to log into.")
            return

        # Only include systems that have a login_url
        login_systems = [s for s in selected if self.systems[s].get("login_url")]
        if not login_systems:
            messagebox.showwarning("Login & Save", "None of the selected systems have a login URL.")
            return

        msg = (f"This will open a browser for {len(login_systems)} system(s):\n\n"
               + "\n".join(f"  • {s.upper()}" for s in login_systems)
               + "\n\nLog in to each, then press 'Continue ↵' in the Log tab.\n"
                 "Sessions will be saved automatically.")
        if not messagebox.askyesno("Login & Save Session", msg):
            return

        session_dir = str(SCRIPT_DIR / "sessions")
        cmd = _capture_cmd([
            "--config", str(self.config_path),
            "--systems", *login_systems,
            "--save-session", session_dir,
            "--dry-run",
        ])
        # We can't use --dry-run because it skips browser launch.
        # Instead, build a minimal capture command that opens browsers,
        # waits for login, saves sessions, then captures nothing.
        # Use --evidence-filter with empty indices so no screenshots are taken,
        # but the login flow still happens.
        cmd = _capture_cmd([
            "--config", str(self.config_path),
            "--systems", *login_systems,
            "--save-session", session_dir,
            "--force-login",
            "--evidence-filter", *[f"{s}:" for s in login_systems],
        ])

        def on_done():
            """Refresh session panel and update config after login."""
            for s in login_systems:
                sp = Path(session_dir) / f"{s}.login.json"
                if sp.exists():
                    self.systems[s]["session_file"] = str(Path("sessions") / f"{s}.login.json")
                    self.systems[s].pop("session_disabled", None)
            save_config(self.config_path, self.cfg)
            self._refresh_session_status()
            self._log_config_change(f"Sessions saved for: {', '.join(login_systems)}")

        self._run_in_log(cmd, "Login & Save Session", on_complete=on_done)

    def _on_session_toggle(self, sys_name: str):
        """Called when a session checkbox is toggled."""
        enabled = self.session_vars[sys_name].get()
        if enabled:
            self.systems[sys_name].pop("session_disabled", None)
        else:
            self.systems[sys_name]["session_disabled"] = True
        # This is a runtime toggle, not a config edit — don't mark dirty.
        action = "enabled" if enabled else "disabled"
        self._log_config_change(f"Session {action} for '{sys_name}'")

    def _check_all_sessions(self):
        """Enable all session checkboxes that have any session file."""
        sessions_dir = SCRIPT_DIR / "sessions"
        for sys_name, var in self.session_vars.items():
            has_any = ((sessions_dir / f"{sys_name}.har.json").exists()
                       or (sessions_dir / f"{sys_name}.login.json").exists())
            if has_any:
                var.set(True)
                self.systems[sys_name].pop("session_disabled", None)

    def _uncheck_all_sessions(self):
        """Disable all session checkboxes."""
        for sys_name, var in self.session_vars.items():
            var.set(False)
            self.systems[sys_name]["session_disabled"] = True

    def _clear_all_sessions(self):
        """Delete all session files and clear session_file from config."""
        if not messagebox.askyesno("Clear Sessions",
                "Delete all session files and remove them from the config?\n\n"
                "You will need to re-import or log in again."):
            return
        sessions_dir = SCRIPT_DIR / "sessions"
        cleared = []
        for sys_name in list(self.systems.keys()):
            removed_any = False
            # Remove both HAR and login session files
            for suffix in (".har.json", ".login.json", ".json"):
                sp = sessions_dir / f"{sys_name}{suffix}"
                if sp.exists():
                    sp.unlink()
                    removed_any = True
            if removed_any or self.systems[sys_name].get("session_file"):
                self.systems[sys_name].pop("session_file", None)
                self.systems[sys_name].pop("session_disabled", None)
                cleared.append(sys_name)
        if cleared:
            self.cfg["systems"] = self.systems
            save_config(self.config_path, self.cfg)
            self._refresh_session_status()
            self._log_config_change(f"Cleared sessions for: {', '.join(cleared)}")
        else:
            messagebox.showinfo("Clear Sessions", "No sessions to clear.")

    def _test_sessions(self, systems: list[str]):
        """Open browsers with loaded sessions to verify they're still valid.

        Uses capture.py with empty evidence filters so no screenshots are taken,
        but the session is loaded and the first URL is visited.
        """
        cmd = _capture_cmd([
            "--config", str(self.config_path),
            "--systems", *systems,
            "--evidence-filter", *[f"{s}:" for s in systems],
        ])
        self._run_in_log(cmd, f"Test Sessions ({', '.join(systems)})")

    def _refresh_session_status(self):
        """Rebuild session checkboxes with HAR / Login sub-sources."""
        for w in self.session_frame.winfo_children():
            w.destroy()
        self.session_vars.clear()

        sessions_dir = SCRIPT_DIR / "sessions"

        for sys_name in sorted(self.systems):
            # Skip public systems (no login required)
            if not self.systems[sys_name].get("login_url"):
                continue

            har_path = sessions_dir / f"{sys_name}.har.json"
            login_path = sessions_dir / f"{sys_name}.login.json"
            has_har = har_path.exists()
            has_login = login_path.exists()

            if not has_har and not has_login:
                # No sessions at all — disabled label
                var = tk.BooleanVar(value=False)
                self.session_vars[sys_name] = var
                row = ttk.Frame(self.session_frame)
                row.pack(anchor="w", fill="x", padx=4)
                cb = ttk.Checkbutton(row, text=f"{sys_name}  (no session)", variable=var, state="disabled")
                cb.pack(side="left")
                continue

            is_disabled = self.systems[sys_name].get("session_disabled", False)
            current_file = self.systems[sys_name].get("session_file", "")

            # Master enable/disable checkbox
            var = tk.BooleanVar(value=not is_disabled)
            self.session_vars[sys_name] = var

            row = ttk.Frame(self.session_frame)
            row.pack(anchor="w", fill="x", padx=4)
            cb = ttk.Checkbutton(
                row, text=sys_name, variable=var,
                command=lambda s=sys_name: self._on_session_toggle(s),
            )
            cb.pack(side="left")

            if has_har and has_login:
                # Both exist — show radio buttons to pick active source
                source_var = tk.StringVar(value="har" if current_file.endswith(".har.json") else "login")

                def _on_source_change(s=sys_name, sv=source_var):
                    chosen = sv.get()
                    rel = str(Path("sessions") / f"{s}.{'har' if chosen == 'har' else 'login'}.json")
                    self.systems[s]["session_file"] = rel
                    self.systems[s].pop("session_disabled", None)
                    self.session_vars[s].set(True)
                    save_config(self.config_path, self.cfg)
                    self._log_config_change(f"Session source for '{s}' → {chosen.upper()}")

                for source, path in [("har", har_path), ("login", login_path)]:
                    date_str, age_str = self._session_age(path)
                    label = f"{'HAR import' if source == 'har' else 'Login & Save'}  —  {date_str} ({age_str})"
                    sub = ttk.Frame(self.session_frame)
                    sub.pack(anchor="w", fill="x", padx=(28, 4))
                    ttk.Radiobutton(
                        sub, text=label, variable=source_var, value=source,
                        command=_on_source_change,
                    ).pack(side="left")
            else:
                # Only one source — show date inline
                source_path = har_path if has_har else login_path
                source_label = "HAR" if has_har else "Login"
                date_str, age_str = self._session_age(source_path)
                info = ttk.Label(row, text=f"  {source_label} — {date_str} ({age_str})",
                                 foreground="green" if not is_disabled else "orange")
                info.pack(side="left")

                # Ensure session_file points to the right file
                expected = str(Path("sessions") / source_path.name)
                if self.systems[sys_name].get("session_file") != expected:
                    self.systems[sys_name]["session_file"] = expected
                    save_config(self.config_path, self.cfg)

        # Propagate mousewheel scrolling to all child widgets in the session list
        canvas = self.session_frame.master
        if isinstance(canvas, tk.Canvas):
            def _mw(event, c=canvas):
                c.yview_scroll(-1 * (event.delta // 120 or (-1 if event.delta < 0 else 1)), "units")
            for w in self.session_frame.winfo_children():
                w.bind("<MouseWheel>", _mw)
                for child in w.winfo_children():
                    child.bind("<MouseWheel>", _mw)

    @staticmethod
    def _session_age(path: Path) -> tuple[str, str]:
        """Return (date_str, age_str) for a session file."""
        mtime = path.stat().st_mtime
        imported_dt = datetime.fromtimestamp(mtime)
        age_days = (datetime.now() - imported_dt).days
        date_str = imported_dt.strftime("%d %b %H:%M")
        if age_days == 0:
            age_str = "today"
        elif age_days == 1:
            age_str = "1 day ago"
        else:
            age_str = f"{age_days}d ago"
        return date_str, age_str

    # ── Sessions Tab ─────────────────────────────────────────────────────

    def _detect_firefox_profiles(self) -> list[str]:
        """Find Firefox profile directories on macOS/Linux."""
        profiles_ini = None
        if sys.platform == "darwin":
            profiles_ini = Path.home() / "Library" / "Application Support" / "Firefox" / "profiles.ini"
        elif sys.platform.startswith("linux"):
            profiles_ini = Path.home() / ".mozilla" / "firefox" / "profiles.ini"

        if not profiles_ini or not profiles_ini.exists():
            return []

        import configparser
        cp = configparser.ConfigParser()
        cp.read(str(profiles_ini))

        results = []
        ff_dir = profiles_ini.parent
        for section in cp.sections():
            if not section.startswith("Profile"):
                continue
            name = cp.get(section, "Name", fallback="")
            path = cp.get(section, "Path", fallback="")
            is_relative = cp.getint(section, "IsRelative", fallback=1)
            if path:
                full_path = ff_dir / path if is_relative else Path(path)
                cookies_db = full_path / "cookies.sqlite"
                if cookies_db.exists():
                    results.append(f"{name} ({path})")
        return results

    def _refresh_ff_profiles(self):
        profiles = self._detect_firefox_profiles()
        if hasattr(self, "ff_profile_cb"):
            self.ff_profile_cb["values"] = ["(auto-detect)"] + profiles
        if self.ff_profile_var.get() not in (["(auto-detect)"] + profiles):
            self.ff_profile_var.set("(auto-detect)")

    def _on_ff_profile_change(self, _event=None):
        """Persist selected Firefox profile to config."""
        self.gui_cfg["firefox_profile"] = self.ff_profile_var.get()
        self.cfg["gui"] = self.gui_cfg
        save_config(self.config_path, self.cfg)

    def _resolve_firefox_cookies_db(self) -> Path | None:
        """Resolve the path to the Firefox cookies.sqlite file."""
        if sys.platform == "darwin":
            ff_dir = Path.home() / "Library" / "Application Support" / "Firefox"
        elif sys.platform.startswith("linux"):
            ff_dir = Path.home() / ".mozilla" / "firefox"
        else:
            return None

        profiles_ini = ff_dir / "profiles.ini"
        if not profiles_ini.exists():
            return None

        selected = self.ff_profile_var.get()

        if selected != "(auto-detect)":
            # Extract path from "name (path)" format
            if "(" in selected:
                rel_path = selected.split("(")[1].rstrip(")")
                db = ff_dir / rel_path / "cookies.sqlite"
                if db.exists():
                    return db

        # Auto-detect: find the default profile or first profile with cookies
        import configparser
        cp = configparser.ConfigParser()
        cp.read(str(profiles_ini))

        # Auto-detect: find the default profile
        import configparser
        cp = configparser.ConfigParser()
        cp.read(str(profiles_ini))

        # Collect all profile paths by their relative path
        profile_paths: dict[str, Path] = {}
        for section in cp.sections():
            if not section.startswith("Profile"):
                continue
            path = cp.get(section, "Path", fallback="")
            is_relative = cp.getint(section, "IsRelative", fallback=1)
            if path:
                full_path = ff_dir / path if is_relative else Path(path)
                if (full_path / "cookies.sqlite").exists():
                    profile_paths[path] = full_path

        # 1. Check [Install*] sections — Firefox uses these for the active default
        for section in cp.sections():
            if section.startswith("Install"):
                default_path = cp.get(section, "Default", fallback="")
                if default_path and default_path in profile_paths:
                    return profile_paths[default_path] / "cookies.sqlite"

        # 2. Check [Profile*] sections with Default=1
        for section in cp.sections():
            if section.startswith("Profile") and cp.getint(section, "Default", fallback=0):
                path = cp.get(section, "Path", fallback="")
                if path in profile_paths:
                    return profile_paths[path] / "cookies.sqlite"

        # 3. Fallback: profile with the most cookies
        if profile_paths:
            import sqlite3 as _sql
            best, best_count = None, -1
            for path, full_path in profile_paths.items():
                try:
                    conn = _sql.connect(str(full_path / "cookies.sqlite"))
                    count = conn.execute("SELECT COUNT(*) FROM moz_cookies").fetchone()[0]
                    conn.close()
                    if count > best_count:
                        best, best_count = full_path, count
                except Exception:
                    continue
            if best:
                return best / "cookies.sqlite"

        return None

    @staticmethod
    def _decompress_mozlz4(path: Path) -> bytes | None:
        """Decompress a Mozilla jsonlz4 file (mozLz40 header + lz4 block)."""
        import struct
        data = path.read_bytes()
        if data[:8] != b"mozLz40\x00":
            return None
        size = struct.unpack("<I", data[8:12])[0]
        compressed = data[12:]

        # Try python lz4 package first
        try:
            import lz4.block
            return lz4.block.decompress(compressed, uncompressed_size=size)
        except ImportError:
            pass

        # Fallback: system liblz4 via ctypes
        import ctypes, ctypes.util
        lib_path = ctypes.util.find_library("lz4")
        candidates = [
            lib_path,
            "/opt/homebrew/lib/liblz4.dylib",
            "/usr/local/lib/liblz4.dylib",
            "/usr/lib/liblz4.dylib",
            "/usr/lib/x86_64-linux-gnu/liblz4.so.1",
            "/usr/lib/liblz4.so.1",
        ]
        for lib in candidates:
            if not lib:
                continue
            try:
                lz4_lib = ctypes.CDLL(lib)
                dst = ctypes.create_string_buffer(size)
                result = lz4_lib.LZ4_decompress_safe(compressed, dst, len(compressed), size)
                if result > 0:
                    return dst.raw[:result]
            except (OSError, AttributeError):
                continue
        return None

    def _read_firefox_recovery(self, profile_dir: Path) -> list[dict]:
        """Read session cookies from Firefox's recovery.jsonlz4."""
        recovery = profile_dir / "sessionstore-backups" / "recovery.jsonlz4"
        if not recovery.exists():
            return []
        try:
            raw = self._decompress_mozlz4(recovery)
            if not raw:
                return []
            data = json.loads(raw)
            return data.get("cookies", [])
        except Exception:
            return []

    def _import_firefox_cookies(self):
        """Import cookies from Firefox's cookies.sqlite for all configured systems."""
        import sqlite3
        import shutil
        import tempfile
        from urllib.parse import urlparse

        db_path = self._resolve_firefox_cookies_db()
        if not db_path:
            messagebox.showwarning("Firefox Import",
                                   "Could not find Firefox cookies.sqlite.\n\n"
                                   "Make sure Firefox is installed and has been used to log in.")
            return

        # Copy the DB to a temp file to avoid locking issues
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp.close()
        try:
            shutil.copy2(str(db_path), tmp.name)

            # Collect all domains from configured evidence URLs
            system_domains: dict[str, set[str]] = {}
            for sys_name, sys_cfg in self.systems.items():
                if sys_cfg.get("disabled"):
                    continue
                domains = set()
                for item in sys_cfg.get("evidence", []):
                    try:
                        host = urlparse(item["url"]).hostname
                        if host:
                            domains.add(host.lower())
                            # Also add the base domain (e.g. sharepoint.com from x.sharepoint.com)
                            parts = host.split(".")
                            if len(parts) > 2:
                                domains.add(".".join(parts[-2:]))
                    except Exception:
                        continue
                # Also include login_url domain
                login_url = sys_cfg.get("login_url", "")
                if login_url:
                    try:
                        host = urlparse(login_url).hostname
                        if host:
                            domains.add(host.lower())
                    except Exception:
                        pass
                if domains:
                    system_domains[sys_name] = domains

            if not system_domains:
                messagebox.showwarning("Firefox Import", "No configured systems with evidence URLs found.")
                return

            # Query Firefox cookies
            conn = sqlite3.connect(tmp.name)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            self._log_append(f"\n{'=' * 50}\n  Importing cookies from Firefox…\n{'=' * 50}\n")
            total_cookies = cursor.execute("SELECT COUNT(*) FROM moz_cookies").fetchone()[0]
            self._log_append(f"  Database: {db_path}\n")
            self._log_append(f"  Total cookies in profile: {total_cookies}\n")

            # Also read session cookies from recovery.jsonlz4
            profile_dir = db_path.parent
            recovery_cookies = self._read_firefox_recovery(profile_dir)
            if recovery_cookies:
                self._log_append(f"  Session cookies from recovery: {len(recovery_cookies)}\n")
            else:
                self._log_append(f"  Session recovery: not available (session cookies may be missing)\n")
            self._log_append("\n")

            sessions_dir = SCRIPT_DIR / "sessions"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            imported = 0

            for sys_name, domains in system_domains.items():
                # ── 1. Persistent cookies from cookies.sqlite ────────
                where_clauses = " OR ".join(
                    f"host LIKE '%{d}'" for d in domains
                )
                try:
                    rows = cursor.execute(
                        f"SELECT name, value, host, path, isSecure, isHttpOnly, "
                        f"sameSite, expiry FROM moz_cookies WHERE {where_clauses}"
                    ).fetchall()
                except Exception as e:
                    self._log_append(f"  [FAIL]  {sys_name} — query error: {e}\n")
                    rows = []

                # Convert sqlite rows to Playwright format
                pw_cookies = []
                seen = set()
                for row in rows:
                    key = (row["name"], row["host"], row["path"])
                    if key in seen:
                        continue
                    seen.add(key)

                    same_site_map = {0: "None", 1: "Lax", 2: "Strict"}
                    pw_cookie = {
                        "name": row["name"],
                        "value": row["value"],
                        "domain": row["host"],
                        "path": row["path"] or "/",
                        "httpOnly": bool(row["isHttpOnly"]),
                        "secure": bool(row["isSecure"]),
                        "sameSite": same_site_map.get(row["sameSite"], "Lax"),
                    }
                    expiry = row["expiry"]
                    if expiry and expiry > 0:
                        if expiry > 10_000_000_000:
                            expiry = expiry // 1000
                        pw_cookie["expires"] = expiry
                    else:
                        pw_cookie["expires"] = -1
                    pw_cookies.append(pw_cookie)

                # ── 2. Session cookies from recovery.jsonlz4 ────────
                recovery_same_site = {0: "None", 1: "Lax", 2: "Strict"}
                recovery_count = 0
                for rc in recovery_cookies:
                    rc_host = rc.get("host", "")
                    if not any(rc_host.endswith(d) or d.endswith(rc_host.lstrip("."))
                              for d in domains):
                        continue
                    key = (rc["name"], rc_host, rc.get("path", "/"))
                    if key in seen:
                        continue
                    seen.add(key)
                    pw_cookies.append({
                        "name": rc["name"],
                        "value": rc["value"],
                        "domain": rc_host,
                        "path": rc.get("path", "/"),
                        "httpOnly": bool(rc.get("httponly", False)),
                        "secure": bool(rc.get("secure", False)),
                        "sameSite": recovery_same_site.get(rc.get("sameSite"), "Lax"),
                        "expires": -1,  # session cookies
                    })
                    recovery_count += 1

                if not pw_cookies:
                    self._log_append(f"  [SKIP]  {sys_name} — no cookies found for domains: {', '.join(sorted(domains))}\n")
                    continue

                session = {"cookies": pw_cookies, "origins": []}
                session_path = sessions_dir / f"{sys_name}.json"
                with open(session_path, "w") as f:
                    json.dump(session, f, indent=2)

                rel_path = str(Path("sessions") / f"{sys_name}.json")
                self.systems[sys_name]["session_file"] = rel_path

                detail = f"{len(pw_cookies)} cookies"
                if recovery_count:
                    detail += f" ({recovery_count} session)"
                self._log_append(f"  [OK]    {sys_name} — {detail}\n")
                imported += 1

            conn.close()

            if imported:
                self.cfg["systems"] = self.systems
                save_config(self.config_path, self.cfg)
                self._refresh_session_status()

            self._log_append(f"\n  Done — imported sessions for {imported}/{len(system_domains)} system(s).\n")
            self.notebook.select(self.log_tab)
            self._log_config_change(f"Firefox import: {imported} session(s) updated")

        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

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
        cmd = _capture_cmd(["--config", str(self.config_path)])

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

        if self.save_session_var.get():
            cmd += ["--save-session", str(SCRIPT_DIR / "sessions")]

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

    def _abort_capture(self):
        """Kill the running subprocess and all its children (browsers)."""
        proc = self._running_proc
        if not proc or proc.poll() is not None:
            return
        import signal
        try:
            # Kill the entire process group so child browsers are terminated too
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        self._log_append("\n\n⛔  Capture aborted by user.\n")
        self._running_proc = None
        self._set_buttons(False)

    def _set_buttons(self, running: bool):
        self._continue_btn.configure(state="normal" if running else "disabled")
        self._abort_btn.configure(state="normal" if running else "disabled")

    def _set_continue_btn(self, enabled: bool):
        self._set_buttons(enabled)

    def _run_in_log(self, cmd: list[str], title: str, *, timestamp_after=False, on_complete=None):
        # Separator between runs (don't clear previous output)
        self._log_append(f"\n{'═' * 60}\n")
        # Switch to the Log tab so the user sees the output
        self.notebook.select(self.log_tab)
        self._log_append(f"[{title}] $ {' '.join(cmd)}\n\n")

        def run_thread():
            try:
                env = {**os.environ, "PYTHONUNBUFFERED": "1"}
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1,
                    start_new_session=True, env=env,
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
                    ts_cmd = _timestamp_cmd([output_dir])
                    self._log_append(f"\n{'─' * 50}\nRunning timestamp...\n$ {' '.join(ts_cmd)}\n\n")
                    proc2 = subprocess.Popen(
                        ts_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, bufsize=1,
                    )
                    for line in proc2.stdout:
                        self._log_append(line)
                    proc2.wait()
                    self._log_append(f"\nTimestamp exited with code {proc2.returncode}\n")

                if on_complete and proc.returncode == 0:
                    self.after(0, on_complete)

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
        self.tree.bind("<ButtonRelease-1>", self._on_tree_click)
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
        self._detail_canvas_win = detail_canvas.create_window((0, 0), window=self.detail_frame, anchor="nw")
        detail_canvas.configure(yscrollcommand=detail_vsb.set, xscrollcommand=detail_hsb.set)
        # Stretch inner frame to canvas width
        detail_canvas.bind(
            "<Configure>",
            lambda e: detail_canvas.itemconfigure(self._detail_canvas_win, width=e.width),
        )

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

    def _populate_tree(self, select_id: str | None = None):
        # Remember which system nodes are expanded and which item is selected
        expanded = set()
        for child in self.tree.get_children():
            if self.tree.item(child, "open"):
                expanded.add(child)
        prev_sel = self.tree.selection()
        restore_id = select_id or (prev_sel[0] if prev_sel else None)

        self.tree.delete(*self.tree.get_children())

        # Run settings node
        self.tree.insert("", "end", iid="cfg:gui",
                         text="⚙ Run Settings", values=("config", ""))

        # Timestamp settings node
        self.tree.insert("", "end", iid="cfg:timestamp",
                         text="⚙ Timestamp Settings", values=("config", ""))

        for sys_name, sys_cfg in sorted(self.systems.items()):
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
            # Quick-add row
            self.tree.insert(sid, "end", iid=f"add:{sys_name}",
                             text="➕ Add evidence…",
                             values=("", ""))

        # Restore expanded state and selection
        for iid in expanded:
            if self.tree.exists(iid):
                self.tree.item(iid, open=True)
        if restore_id and self.tree.exists(restore_id):
            self.tree.selection_set(restore_id)
            self.tree.see(restore_id)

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
        if item_id.startswith("add:"):
            return  # Handled by click, not selection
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

    def _on_tree_click(self, event):
        """Handle mouse clicks on the tree — open add-evidence and toggle expand."""
        item_id = self.tree.identify_row(event.y)
        if not item_id:
            return
        if item_id.startswith("add:"):
            sys_name = item_id[4:]
            self._add_evidence_for_system(sys_name)
        elif item_id.startswith("sys:"):
            # Toggle expand/collapse when clicking anywhere on a system row
            if self.tree.item(item_id, "open"):
                self.tree.item(item_id, open=False)
            else:
                self.tree.item(item_id, open=True)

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
        add_field("Login Hint:", "login_hint", "")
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
            self._log_config_change(f"Updated system '{sys_name}' settings")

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

        def add_field(label, key, default="", width=60, parent_w=parent, row_ref=None):
            nonlocal row
            r = row if row_ref is None else row_ref[0]
            ttk.Label(parent_w, text=label).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=2)
            var = tk.StringVar(value=str(item.get(key, default)))
            ttk.Entry(parent_w, textvariable=var, width=width).grid(row=r, column=1, sticky="ew", pady=2)
            fields[key] = var
            if row_ref is None:
                row += 1
            else:
                row_ref[0] += 1

        # ── URL Type (static vs dynamic) ─────────────────────────────
        available_templates = templates_for_system(sys_name)

        # Frames for static URL and dynamic URL fields
        url_static_frame = ttk.Frame(parent)
        url_dynamic_frame = ttk.Frame(parent)

        # Static URL field
        ttk.Label(url_static_frame, text="URL:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        url_var = tk.StringVar(value=str(item.get("url", "")))
        ttk.Entry(url_static_frame, textvariable=url_var, width=60).grid(row=0, column=1, sticky="ew", pady=2)
        url_static_frame.columnconfigure(1, weight=1)
        fields["url"] = url_var

        # Dynamic URL fields
        dyn_r = [0]
        ttk.Label(url_dynamic_frame, text="Project ID:").grid(row=dyn_r[0], column=0, sticky="w", padx=(0, 8), pady=2)
        proj_id_var = tk.StringVar(value=str(item.get("project_id", "")))
        ttk.Entry(url_dynamic_frame, textvariable=proj_id_var, width=20).grid(row=dyn_r[0], column=1, sticky="w", pady=2)
        fields["project_id"] = proj_id_var
        dyn_r[0] += 1
        ttk.Label(url_dynamic_frame, text="Project Path:").grid(row=dyn_r[0], column=0, sticky="w", padx=(0, 8), pady=2)
        proj_path_var = tk.StringVar(value=str(item.get("project_path", "")))
        ttk.Entry(url_dynamic_frame, textvariable=proj_path_var, width=40).grid(row=dyn_r[0], column=1, sticky="ew", pady=2)
        fields["project_path"] = proj_path_var
        dyn_r[0] += 1
        ttk.Label(url_dynamic_frame, text="URL resolved automatically at capture time",
                  foreground="gray", font=("", 9)).grid(
            row=dyn_r[0], column=0, columnspan=2, sticky="w", padx=(0, 8), pady=(0, 4))
        url_dynamic_frame.columnconfigure(1, weight=1)

        if available_templates:
            # Build dropdown options
            current_dynamic = item.get("dynamic_url", "")
            type_choices = {"Static URL": ""}
            for key, tpl in available_templates.items():
                type_choices[tpl["label"]] = key

            # Find current label
            current_label = "Static URL"
            for label, key in type_choices.items():
                if key == current_dynamic:
                    current_label = label
                    break

            url_type_var = tk.StringVar(value=current_label)
            fields["_url_type"] = url_type_var

            ttk.Label(parent, text="URL Type:").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            ttk.Combobox(parent, textvariable=url_type_var,
                         values=list(type_choices.keys()),
                         state="readonly", width=25).grid(row=row, column=1, sticky="w", pady=2)
            row += 1

            url_row = row
            row += 1

            def on_url_type_change(*_args):
                selected_key = type_choices.get(url_type_var.get(), "")
                if selected_key:
                    url_static_frame.grid_remove()
                    url_dynamic_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
                else:
                    url_dynamic_frame.grid_remove()
                    url_static_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")

            url_type_var.trace_add("write", on_url_type_change)

            # Initial state
            if current_dynamic:
                url_dynamic_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
            else:
                url_static_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
        else:
            # No dynamic templates — just show URL field
            url_static_frame.grid(row=row, column=0, columnspan=2, sticky="ew")
            row += 1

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

        # ── Advanced toggle ──────────────────────────────────────────
        # Check if any advanced fields are populated — auto-expand if so
        advanced_keys = [
            "viewport", "delay", "page_timeout", "wait_for_selector",
            "type_text", "type_selector", "click_selector", "click_pause",
            "click_all", "click_all_pause", "expand_selector",
        ]
        has_advanced = any(item.get(k) for k in advanced_keys)

        adv_frame = ttk.Frame(parent)
        adv_visible = tk.BooleanVar(value=has_advanced)

        def toggle_advanced():
            if adv_visible.get():
                adv_frame.grid(row=adv_row, column=0, columnspan=2, sticky="nsew")
            else:
                adv_frame.grid_remove()
            adv_btn.configure(text="Advanced ▾" if not adv_visible.get() else "Advanced ▴")

        adv_btn = ttk.Checkbutton(
            parent, text="Advanced ▴" if has_advanced else "Advanced ▾",
            variable=adv_visible, command=toggle_advanced, style="Toolbutton",
        )
        adv_btn.grid(row=row, column=0, columnspan=2, sticky="w", pady=(8, 0))
        row += 1
        adv_row = row
        row += 1  # reserve the row for the frame

        # ── Advanced fields (collapsible) ────────────────────────────
        adv_r = [0]

        # Viewport
        vp = item.get("viewport", {})
        ttk.Label(adv_frame, text="Viewport:").grid(row=adv_r[0], column=0, sticky="w", padx=(0, 8), pady=2)
        vp_frame = ttk.Frame(adv_frame)
        vp_frame.grid(row=adv_r[0], column=1, sticky="w", pady=2)
        ttk.Label(vp_frame, text="W:").pack(side="left")
        vp_w_var = tk.StringVar(value=str(vp.get("width", "")))
        ttk.Entry(vp_frame, textvariable=vp_w_var, width=6).pack(side="left", padx=(0, 8))
        ttk.Label(vp_frame, text="H:").pack(side="left")
        vp_h_var = tk.StringVar(value=str(vp.get("height", "")))
        ttk.Entry(vp_frame, textvariable=vp_h_var, width=6).pack(side="left")
        ttk.Label(vp_frame, text="  empty = current screen size", foreground="gray").pack(side="left", padx=(8, 0))
        adv_r[0] += 1

        add_field("Delay (s):", "delay", "", width=8, parent_w=adv_frame, row_ref=adv_r)
        add_field("Page Timeout (s):", "page_timeout", "", width=8, parent_w=adv_frame, row_ref=adv_r)
        add_field("Wait For Selector:", "wait_for_selector", "", parent_w=adv_frame, row_ref=adv_r)
        add_field("Type Text:", "type_text", "", parent_w=adv_frame, row_ref=adv_r)
        add_field("Type Selector:", "type_selector", "", parent_w=adv_frame, row_ref=adv_r)
        add_field("Click Selector:", "click_selector", "", parent_w=adv_frame, row_ref=adv_r)
        add_field("Click Pause (s):", "click_pause", "", width=8, parent_w=adv_frame, row_ref=adv_r)
        add_field("Click All Selector:", "click_all", "", parent_w=adv_frame, row_ref=adv_r)
        add_field("Click All Pause (s):", "click_all_pause", "", width=8, parent_w=adv_frame, row_ref=adv_r)
        add_field("Expand Selector:", "expand_selector", "", parent_w=adv_frame, row_ref=adv_r)
        adv_frame.columnconfigure(1, weight=1)

        # Show or hide based on initial state
        if has_advanced:
            adv_frame.grid(row=adv_row, column=0, columnspan=2, sticky="nsew")
        else:
            adv_frame.grid(row=adv_row, column=0, columnspan=2, sticky="nsew")
            adv_frame.grid_remove()

        parent.columnconfigure(1, weight=1)

        def save():
            # Determine if this is a dynamic or static URL
            dynamic_key = ""
            if "_url_type" in fields and available_templates:
                selected_label = fields["_url_type"].get()
                for label, key in type_choices.items():
                    if label == selected_label:
                        dynamic_key = key
                        break

            if dynamic_key:
                # Dynamic URL — store dynamic_url, project_id, project_path; clear url
                item["dynamic_url"] = dynamic_key
                pid = fields["project_id"].get().strip()
                item["project_id"] = int(pid) if pid.isdigit() else pid
                item["project_path"] = fields["project_path"].get().strip()
                item.pop("url", None)
            else:
                # Static URL — store url; clear dynamic fields
                item.pop("dynamic_url", None)
                item.pop("project_id", None)
                item.pop("project_path", None)

            for key, var in fields.items():
                if key in ("_url_type", "project_id", "project_path", "url"):
                    continue  # Handled above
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

            # Static URL
            if not dynamic_key:
                url_val = fields["url"].get().strip()
                if url_val:
                    item["url"] = url_val
                else:
                    item.pop("url", None)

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
            self._log_config_change(f"Updated evidence '{item['file_name']}' in {sys_name}")

        def test_capture():
            cmd = _capture_cmd([
                "--config", str(self.config_path),
                "--systems", sys_name,
                "--output", self.output_var.get(),
            ])
            self._run_in_log(cmd, f"Test: {item['file_name']}")

        btn_row = ttk.Frame(parent)
        btn_row.grid(row=row, column=0, columnspan=2, pady=12, sticky="w")
        ttk.Button(btn_row, text="Apply Changes", command=save).pack(side="left", padx=2)
        ttk.Button(btn_row, text="Test Capture This System", command=test_capture).pack(side="left", padx=8)

    # ---- Add / delete ----

    def _add_system(self):
        win = tk.Toplevel(self)
        win.title("Add New System")
        _center_window(win, self, 520, 400)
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
            self._log_config_change(f"Added system '{name}' ({len(new_sys['evidence'])} evidence items)")

        ttk.Button(win, text="Create System", command=on_create).pack(pady=12)

    def _add_evidence_for_system(self, sys_name: str):
        """Open Add Evidence dialog pre-filled with the given system."""
        self._add_evidence(default_system=sys_name)

    def _add_evidence(self, default_system: str | None = None):
        if default_system:
            default_sys = default_system
        else:
            sel = self.tree.selection()
            if sel and sel[0].startswith("sys:"):
                default_sys = sel[0][4:]
            elif sel and sel[0].startswith("evi:"):
                default_sys = sel[0].split(":")[1]
            else:
                default_sys = list(self.systems.keys())[0] if self.systems else ""

        win = tk.Toplevel(self)
        win.title("Add New Evidence")
        _center_window(win, self, 580, 520)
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
        sys_combo = ttk.Combobox(srow, textvariable=sys_var,
                      values=list(self.systems.keys()),
                      state="readonly", width=24)
        sys_combo.pack(side="left")

        # URL Type selector (dynamic templates or static)
        type_row = ttk.Frame(form)
        type_row.pack(fill="x", pady=3)
        ttk.Label(type_row, text="URL Type:", width=16, anchor="w").pack(side="left")
        url_type_var = tk.StringVar(value="Static URL")
        url_type_combo = ttk.Combobox(type_row, textvariable=url_type_var,
                                       state="readonly", width=24)
        url_type_combo.pack(side="left")

        # Frames for static and dynamic fields
        static_frame = ttk.Frame(form)
        dynamic_frame = ttk.Frame(form)

        vars_ = {}

        # Static URL field
        sr = ttk.Frame(static_frame)
        sr.pack(fill="x", pady=3)
        ttk.Label(sr, text="URL:", width=16, anchor="w").pack(side="left")
        url_var = tk.StringVar(value="https://")
        ttk.Entry(sr, textvariable=url_var, width=48).pack(side="left", fill="x", expand=True)
        vars_["url"] = url_var

        # Dynamic URL fields
        dr1 = ttk.Frame(dynamic_frame)
        dr1.pack(fill="x", pady=3)
        ttk.Label(dr1, text="Project ID:", width=16, anchor="w").pack(side="left")
        proj_id_var = tk.StringVar()
        ttk.Entry(dr1, textvariable=proj_id_var, width=20).pack(side="left")
        vars_["project_id"] = proj_id_var

        dr2 = ttk.Frame(dynamic_frame)
        dr2.pack(fill="x", pady=3)
        ttk.Label(dr2, text="Project Path:", width=16, anchor="w").pack(side="left")
        proj_path_var = tk.StringVar()
        ttk.Entry(dr2, textvariable=proj_path_var, width=40).pack(side="left", fill="x", expand=True)
        vars_["project_path"] = proj_path_var

        dinfo = ttk.Label(dynamic_frame, text="URL resolved automatically at capture time",
                          foreground="gray", font=("", 9))
        dinfo.pack(anchor="w", pady=(2, 0))

        # Common fields
        def add_row(label, key, default="", width=48):
            r = ttk.Frame(form)
            r.pack(fill="x", pady=3)
            ttk.Label(r, text=label, width=16, anchor="w").pack(side="left")
            v = tk.StringVar(value=default)
            ttk.Entry(r, textvariable=v, width=width).pack(side="left", fill="x", expand=True)
            vars_[key] = v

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

        hint_label = ttk.Label(win, text="Fill in at least URL, File Name, and Description.",
                  foreground="gray")
        hint_label.pack(padx=16, pady=8, anchor="w")

        # Track current type_choices for the selected system
        current_type_choices: dict[str, str] = {}

        def refresh_url_type(*_args):
            """Update URL Type dropdown when system changes."""
            sname = sys_var.get()
            templates = templates_for_system(sname) if sname in self.systems else {}
            current_type_choices.clear()
            current_type_choices["Static URL"] = ""
            for key, tpl in templates.items():
                current_type_choices[tpl["label"]] = key
            url_type_combo["values"] = list(current_type_choices.keys())
            if len(current_type_choices) > 1:
                type_row.pack(fill="x", pady=3, after=srow)
            else:
                type_row.pack_forget()
            url_type_var.set("Static URL")
            on_type_change()

        def on_type_change(*_args):
            """Show/hide static vs dynamic fields based on URL type."""
            selected_key = current_type_choices.get(url_type_var.get(), "")
            if selected_key:
                static_frame.pack_forget()
                dynamic_frame.pack(fill="x", after=type_row)
                hint_label.configure(text="Fill in Project ID, Project Path, File Name, and Description.")
                # Pre-fill defaults from template
                tpl = DYNAMIC_TEMPLATES.get(selected_key, {})
                defaults = tpl.get("defaults", {})
                for k, v in defaults.items():
                    if k in vars_ and not vars_[k].get().strip():
                        vars_[k].set(v)
            else:
                dynamic_frame.pack_forget()
                static_frame.pack(fill="x", after=(type_row if type_row.winfo_manager() else srow))
                hint_label.configure(text="Fill in at least URL, File Name, and Description.")

        sys_var.trace_add("write", refresh_url_type)
        url_type_var.trace_add("write", on_type_change)

        # Initial setup
        refresh_url_type()

        def on_create():
            sname = sys_var.get()
            if sname not in self.systems:
                messagebox.showwarning("Add Evidence", "Please select a valid system.")
                return

            selected_key = current_type_choices.get(url_type_var.get(), "")
            fname = vars_["file_name"].get().strip()
            desc = vars_["description"].get().strip()

            if selected_key:
                # Dynamic URL
                pid = vars_["project_id"].get().strip()
                ppath = vars_["project_path"].get().strip()
                if not pid or not ppath or not fname or not desc:
                    messagebox.showwarning("Add Evidence",
                        "Project ID, Project Path, File Name, and Description are required.")
                    return
                new_item = {
                    "dynamic_url": selected_key,
                    "project_id": int(pid) if pid.isdigit() else pid,
                    "project_path": ppath,
                    "file_name": fname,
                    "description": desc,
                }
            else:
                # Static URL
                url = vars_["url"].get().strip()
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
            new_idx = len(self.systems[sname]["evidence"]) - 1
            self._populate_tree(select_id=f"evi:{sname}:{new_idx}")
            self._populate_evidence_tree()
            win.destroy()
            self._config_dirty = True
            self._log_config_change(f"Added evidence '{fname}' to {sname}")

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
            self._log_config_change(f"Deleted system '{sys_name}'")
        elif item_id.startswith("evi:"):
            parts = item_id.split(":")
            sys_name, idx = parts[1], int(parts[2])
            item = self.systems[sys_name]["evidence"][idx]
            if not messagebox.askyesno("Delete Evidence",
                                       f"Delete '{item['file_name']}' from {sys_name}?"):
                return
            self.systems[sys_name]["evidence"].pop(idx)
            self._log_config_change(f"Deleted evidence '{item['file_name']}' from {sys_name}")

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
        self._log_config_change("Config saved to disk")

    def _reload_config(self):
        self.cfg = load_config(self.config_path)
        self.profiles = self.cfg.get("profiles", {})
        self.systems = self.cfg.get("systems", {})
        self.timestamp_cfg = {**TIMESTAMP_DEFAULTS, **self.cfg.get("timestamp", {})}
        self.gui_cfg = {**GUI_DEFAULTS, **self.cfg.get("gui", {})}
        # Apply persisted run settings to capture tab
        self.date_folder_var.set(self.gui_cfg.get("date_subfolder", True))
        self.timestamp_var.set(self.gui_cfg.get("timestamp_after_capture", True))
        self.save_session_var.set(self.gui_cfg.get("save_session_after_login", True))
        self.no_overwrite_var.set(self.gui_cfg.get("skip_existing_files", False))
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
        parent.columnconfigure(1, weight=1)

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

        save_sess_var = tk.BooleanVar(value=gui.get("save_session_after_login", True))
        ttk.Checkbutton(parent, text="Save session after login (auto-save cookies for next run)",
                        variable=save_sess_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=4)
        row += 1

        skip_var = tk.BooleanVar(value=gui.get("skip_existing_files", False))
        ttk.Checkbutton(parent, text="Skip existing files (don't overwrite previous screenshots)",
                        variable=skip_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=4)
        row += 1

        def save():
            gui["date_subfolder"] = date_var.get()
            gui["timestamp_after_capture"] = ts_var.get()
            gui["maximize_window"] = max_var.get()
            gui["auto_import_har"] = auto_har_var.get()
            gui["save_session_after_login"] = save_sess_var.get()
            gui["skip_existing_files"] = skip_var.get()
            self.gui_cfg = gui
            # Sync capture tab checkboxes
            self.date_folder_var.set(gui["date_subfolder"])
            self.timestamp_var.set(gui["timestamp_after_capture"])
            self.save_session_var.set(gui["save_session_after_login"])
            self.no_overwrite_var.set(gui["skip_existing_files"])
            self._config_dirty = True

        ttk.Button(parent, text="Apply Changes", command=save).grid(
            row=row, column=0, columnspan=3, pady=12, sticky="w")

    # ── Timestamp editor ─────────────────────────────────────────────────

    def _show_timestamp_detail(self):
        for w in self.detail_frame.winfo_children():
            w.destroy()

        parent = self.detail_frame
        wm = self.timestamp_cfg
        parent.columnconfigure(1, weight=1)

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

def _center_window(win, parent, w, h):
    """Center a Toplevel window over its parent."""
    win.update_idletasks()
    x = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - h) // 2
    win.geometry(f"{w}x{h}+{x}+{y}")


def _show_text_dialog(parent, title: str, text: str):
    win = tk.Toplevel(parent)
    win.title(title)
    w, h = 620, 480
    _center_window(win, parent, w, h)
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
