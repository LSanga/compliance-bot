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
import copy
import json
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue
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
CENSOR_SCRIPT = SCRIPT_DIR / "censor.py"
README_PATH = SCRIPT_DIR / "README.md"

# ── Resolve templates for dynamic URLs ──────────────────────────────────────
from resolve import DYNAMIC_TEMPLATES, templates_for_system, ticket_date_range


def _template_field_label(tpl: dict, field_name: str) -> str:
    return tpl.get("field_labels", {}).get(field_name, field_name.replace("_", " ").title())


def _template_field_widget(parent, tpl: dict, field_name: str, var: tk.StringVar, width: int):
    """Readonly dropdown for fields with fixed choices, otherwise a text entry."""
    choices = tpl.get("field_choices", {}).get(field_name)
    if choices:
        return ttk.Combobox(parent, textvariable=var, values=choices, state="readonly", width=20)
    return ttk.Entry(parent, textvariable=var, width=width)


def _template_field_error(tpl: dict, values: dict[str, str]) -> str | None:
    """Return a message for missing or invalid template field values."""
    import re
    for field_name in tpl.get("fields", []):
        value = values.get(field_name, "").strip()
        label = _template_field_label(tpl, field_name)
        if not value:
            if field_name in tpl.get("optional_fields", []):
                continue
            return f"{label} is required."
        pattern = tpl.get("field_patterns", {}).get(field_name)
        if pattern and not re.fullmatch(pattern, value):
            return f"{label} '{value}' is not valid."
    if tpl.get("ticket_tags"):
        try:
            ticket_date_range(values)
        except ValueError as exc:
            return f"{exc}."
    return None


def _is_jira_system(sys_name: str) -> bool:
    return sys_name.split("-")[0] == "jira"


def _load_icon(path: Path, height: int = 16):
    """Small button icon from a PNG, or None when the file is missing or unreadable."""
    try:
        img = Image.open(path).convert("RGBA")
    except OSError:
        return None
    width = max(1, round(img.width * height / img.height))
    return ImageTk.PhotoImage(img.resize((width, height), Image.LANCZOS))

# ── Capture mode choices ────────────────────────────────────────────────────
CAPTURE_MODES = ["viewport", "fullpage"]
VALID_POSITIONS = ["top-left", "top-right", "bottom-left", "bottom-right"]
TIMESTAMP_DEFAULTS = {
    "opacity": 200, "font_size": 28, "position": "bottom-right",
    "margin": 20, "bg_color": [0, 0, 0], "text_color": [255, 255, 255],
    "border_color": [255, 0, 0], "border_width": 3,
}
CENSOR_DEFAULTS = {
    "global_patterns": [], "global_strings": [],
    "system_patterns": {}, "system_strings": {},
    "system_regions": {},
    "ocr": {
        "pixelate_block_size": 15, "padding": 5, "min_confidence": 20,
        "entropy_min_length": 8, "entropy_threshold": 3.5,
    },
    "dom": {
        "replacement_style": "background:#000; color:#000",
    },
}

def _merge_censor_cfg(from_yaml: dict) -> dict:
    """Deep-merge censor config from YAML with defaults (handles ocr/dom sub-dicts)."""
    merged = {}
    for k, v in CENSOR_DEFAULTS.items():
        if isinstance(v, dict):
            merged[k] = {**v, **from_yaml.get(k, {})}
        else:
            merged[k] = from_yaml.get(k, v)
    # Carry over any extra top-level keys from YAML
    for k, v in from_yaml.items():
        if k not in merged:
            merged[k] = v
    return merged

GUI_DEFAULTS = {
    "ui_mode": "basic",
    "date_subfolder": True,
    "timestamp_after_capture": True,
    "timestamped_only": True,
    "maximize_window": False,
    "auto_import_har": True,
    "save_session_after_login": True,
    "skip_existing_files": False,
    "firefox_profile": "(auto-detect)",
}

# session_hint values → labels; "interactive" is the shared Chrome profile, "isolated" the bundled browser
SESSION_METHOD_LABELS = {
    "interactive": "Interactive",
    "isolated": "Interactive – Isolated",
    "har": "HAR",
    "public": "PUBLIC",
    "any": "ANY",
}
INTERACTIVE_METHODS = ("interactive", "isolated")

# ── Helpers ──────────────────────────────────────────────────────────────────

def load_config(path: Path) -> dict:
    from capture import normalize_session_hints
    with open(path, "r") as f:
        return normalize_session_hints(yaml.safe_load(f) or {})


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


def _censor_cmd(extra_args: list[str] | None = None) -> list[str]:
    """Build the command prefix to invoke censor.py."""
    if getattr(sys, 'frozen', False):
        cmd = [sys.executable, "--mode", "censor"]
    else:
        cmd = [sys.executable, str(CENSOR_SCRIPT)]
    if extra_args:
        cmd.extend(extra_args)
    return cmd


def _parse_url_values(text: str) -> list[str]:
    """Parse one URL-template value per non-empty line."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def _validate_static_url_input(
    template: str, variable: str, values: list[str], file_name: str,
    text_fields: dict[str, str] | None = None,
):
    """Validate GUI URL-template values with the capture-time expander."""
    from capture import expand_static_url_item
    expand_static_url_item({
        "description": "Evidence",
        **(text_fields or {}),
        "url_template": template,
        "url_variable": variable,
        "url_values": values,
        "file_name": file_name,
    })


def _wheel_scroll_units(event) -> int:
    """Scroll units for a <MouseWheel> or a Tk 9 trackpad <TouchpadScroll> event."""
    if event.type != tk.EventType.MouseWheel:
        # Trackpad: like Tk's own widgets, act on every 5th event; dy is the low 16 bits of %D
        if event.serial % 5:
            return 0
        low = event.delta & 0xFFFF
        dy = low if low < 0x8000 else low - 0x10000
        return max(-3, min(3, -dy))
    if event.delta == 0:
        return 0
    return -1 if event.delta > 0 else 1


# Tk 9 (Python 3.14 on macOS) sends trackpad scrolling as <TouchpadScroll>, not <MouseWheel>.
SCROLL_EVENTS = ("<MouseWheel>", "<TouchpadScroll>")


def _bind_scroll(widget, handler, all_widgets: bool = False):
    for sequence in SCROLL_EVENTS:
        try:
            (widget.bind_all if all_widgets else widget.bind)(sequence, handler)
        except tk.TclError:
            pass  # Tk 8.6 has no <TouchpadScroll>


def _unbind_all_scroll(widget):
    for sequence in SCROLL_EVENTS:
        try:
            widget.unbind_all(sequence)
        except tk.TclError:
            pass


def _relative_day_label(imported_dt: datetime, now: datetime | None = None) -> str:
    """Describe a timestamp using local calendar-day boundaries."""
    day_count = ((now or datetime.now()).date() - imported_dt.date()).days
    if day_count <= 0:
        return "today"
    if day_count == 1:
        return "1 day ago"
    return f"{day_count}d ago"


def _format_duration(seconds: float) -> str:
    """Format a remaining time as minutes, hours, or days."""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{max(minutes, 1)} min"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24} days"


# ── Session expiry choices ───────────────────────────────────────────────────
# Label → minutes
SESSION_EXPIRY_CHOICES = [
    ("", None),
    ("30 min", 30),
    ("1 hour", 60),
    ("2 hours", 120),
    ("4 hours", 240),
    ("8 hours", 480),
    ("12 hours", 720),
    ("24 hours", 1440),
    ("48 hours", 2880),
    ("7 days", 10080),
    ("30 days", 43200),
]
EXPIRY_LABELS = [label for label, _ in SESSION_EXPIRY_CHOICES]
EXPIRY_MINUTES_TO_LABEL = {mins: label for label, mins in SESSION_EXPIRY_CHOICES if mins}
EXPIRY_LABEL_TO_MINUTES = {label: mins for label, mins in SESSION_EXPIRY_CHOICES if mins}


# ── Main Window ──────────────────────────────────────────────────────────────

class ComplianceBotGUI(tk.Tk):

    def __init__(self, config_path: Path):
        super().__init__()
        self._ui_queue = Queue()
        self.after(50, self._process_ui_queue)
        self.title("Compliance Evidence Screenshot Bot")
        self.geometry("1280x780")
        self.minsize(1050, 640)

        # Custom app icon (shield with checkmark)
        self._set_app_icon()

        self.config_path = config_path
        self.cfg = load_config(config_path)
        self.profiles: dict = self.cfg.get("profiles", {})
        self.systems: dict = self.cfg.get("systems", {})
        self.timestamp_cfg: dict = {**TIMESTAMP_DEFAULTS, **self.cfg.get("timestamp", {})}
        self.censor_cfg: dict = _merge_censor_cfg(self.cfg.get("censor", {}))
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

        # On launch, clear session_disabled for any system that has session files
        sessions_dir = SCRIPT_DIR / "sessions"
        dirty = False
        for sys_name, sys_cfg in self.systems.items():
            if sys_cfg.get("session_disabled"):
                for suffix in (".har.json", ".login.json"):
                    if (sessions_dir / f"{sys_name}{suffix}").exists():
                        sys_cfg.pop("session_disabled", None)
                        dirty = True
                        break
        if dirty:
            self.cfg["systems"] = self.systems
            save_config(config_path, self.cfg)

        # Track checkbox vars per system and per evidence
        self.system_vars: dict[str, tk.BooleanVar] = {}
        self.evidence_vars: dict[str, dict[int, tk.BooleanVar]] = {}
        self._evidence_names: dict[str, dict[int, str]] = {}
        # Once the user changes the Capture selection, rebuilds keep it instead of the default.
        self._capture_selection_custom = False
        self._collapsed_systems: set[str] = set(self.systems)
        self._evidence_widgets: dict[str, list] = {}  # widgets per system for collapse
        self._system_header_widgets: dict[str, ttk.Frame] = {}  # header row per system

        # Firefox profile selection (used by import methods)
        saved_profile = self.gui_cfg.get("firefox_profile", "(auto-detect)")
        self.ff_profile_var = tk.StringVar(value=saved_profile)

        self._build_ui()

        # Migrate old-style session files ({system}.json → {system}.har.json)
        self._migrate_session_files()

        # Runs before auto-import so expired HAR exports aren't re-imported.
        self._clear_expired_sessions(confirm=False)

        # Remove HAR-derived sessions whose source export no longer exists.
        self._reconcile_har_sessions()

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
        style.configure(
            "Guide.TButton", font=("TkDefaultFont", 10, "bold"),
            foreground="#075985", background="#e0f2fe",
            borderwidth=3, relief="solid", padding=(10, 6),
        )
        style.map(
            "Guide.TButton",
            foreground=[("active", "#0c4a6e")],
            background=[("active", "#bae6fd")],
        )

        self.advanced_mode_var = tk.BooleanVar(
            value=self.gui_cfg.get("ui_mode", "basic") == "advanced")

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=6, pady=6)
        self.notebook = notebook

        self.capture_tab = ttk.Frame(notebook)
        self.session_tab = ttk.Frame(notebook)
        self.config_tab = ttk.Frame(notebook)
        self.timestamp_tab = ttk.Frame(notebook)
        self.censor_tab = ttk.Frame(notebook)
        self.log_tab = ttk.Frame(notebook)
        notebook.add(self.session_tab, text="  Sessions  ")
        notebook.add(self.capture_tab, text="  Capture  ")
        notebook.add(self.config_tab, text="  Configuration  ")
        notebook.add(self.timestamp_tab, text="  Timestamp  ")
        notebook.add(self.censor_tab, text="  Censor  ")
        notebook.add(self.log_tab, text="  Log  ")

        self._config_dirty = False
        self._pending_evidence: dict | None = None
        self._last_tab = None

        self._build_capture_tab()
        self._build_session_tab()
        self._build_config_tab()
        self._build_timestamp_tab()
        self._build_censor_tab()
        self._build_log_tab()
        self._apply_ui_mode()
        self._update_workflow_guidance()

        notebook.bind("<<NotebookTabChanged>>", self._on_tab_change)

        # ---- Menu bar ----
        menubar = tk.Menu(self)
        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="Open README", command=self._open_readme)
        menubar.add_cascade(label="Help", menu=help_menu)
        menubar.add_command(label="Quit", command=self._quit_app)
        self.config(menu=menubar)

    def _set_ui_mode(self):
        """Persist and apply the selected interface mode."""
        self.gui_cfg["ui_mode"] = (
            "advanced" if self.advanced_mode_var.get() else "basic")
        self.cfg["gui"] = self.gui_cfg
        save_config(self.config_path, self.cfg)
        self._apply_ui_mode()

    def _apply_ui_mode(self):
        """Show everyday controls in Basic mode and all controls in Advanced."""
        advanced = self.advanced_mode_var.get()

        if advanced:
            self.capture_profile_row.pack(
                fill="x", padx=6, pady=4, before=self.capture_output_row)
            self.capture_advanced_inline.pack(side="left")
            self.capture_advanced_row.pack(fill="x", padx=6, pady=(4, 8))
            self.capture_dry_run_btn.pack(side="left", padx=(16, 2))
            self.capture_readme_btn.pack(side="left", padx=(16, 2))
        else:
            self.capture_profile_row.pack_forget()
            self.capture_advanced_inline.pack_forget()
            self.capture_advanced_row.pack_forget()
            self.capture_dry_run_btn.pack_forget()
            self.capture_readme_btn.pack_forget()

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
        if prev == str(self.capture_tab) and current != prev:
            self._collapse_all_evidence()
        if (prev == str(self.config_tab) and current != prev
                and not self._resolve_unapplied_evidence()):
            self.notebook.select(self.config_tab)
            return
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

        capture_header = ttk.Frame(frame)
        capture_header.pack(fill="x", padx=8, pady=(10, 2))
        self.capture_guide = ttk.Label(
            capture_header, text="2. Capture evidence", font=("", 13, "bold"))
        self.capture_guide.pack(side="left")
        self.capture_hint_var = tk.StringVar()
        ttk.Label(
            capture_header, textvariable=self.capture_hint_var,
            foreground="#075985",
        ).pack(side="left", padx=(16, 0))
        ttk.Checkbutton(
            capture_header, text="Advanced", variable=self.advanced_mode_var,
            command=self._set_ui_mode,
        ).pack(side="right", padx=4)

        # ---- Top bar: profile selector + options ----
        top = ttk.LabelFrame(frame, text="Run Settings")
        top.pack(fill="x", padx=8, pady=(8, 4))
        self.capture_settings_frame = top

        # Row 1: Profile
        r1 = ttk.Frame(top)
        r1.pack(fill="x", padx=6, pady=4)
        self.capture_profile_row = r1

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
        self.capture_output_row = r2

        ttk.Label(r2, text="Output folder:").pack(side="left")
        self.output_var = tk.StringVar(value=str(SCRIPT_DIR / "evidence"))
        ttk.Entry(r2, textvariable=self.output_var, width=42).pack(side="left", padx=4)
        ttk.Button(r2, text="Browse…", command=self._browse_output).pack(side="left")

        self.capture_advanced_inline = ttk.Frame(r2)
        self.capture_advanced_inline.pack(side="left")

        self.date_folder_var = tk.BooleanVar(value=self.gui_cfg.get("date_subfolder", True))
        ttk.Checkbutton(self.capture_advanced_inline, text="Date subfolder", variable=self.date_folder_var
                        ).pack(side="left", padx=(16, 4))

        self.timestamp_var = tk.BooleanVar(value=self.gui_cfg.get("timestamp_after_capture", True))
        self._timestamp_cb = ttk.Checkbutton(
            self.capture_advanced_inline, text="Timestamp after capture", variable=self.timestamp_var)
        self._timestamp_cb.pack(side="left", padx=4)

        self.timestamped_only_var = tk.BooleanVar(value=self.gui_cfg.get("timestamped_only", True))
        ttk.Checkbutton(self.capture_advanced_inline, text="Keep only timestamped images",
                        variable=self.timestamped_only_var).pack(side="left", padx=4)
        self.timestamped_only_var.trace_add("write", self._sync_timestamp_options)
        self._sync_timestamp_options()

        self.save_session_var = tk.BooleanVar(value=self.gui_cfg.get("save_session_after_login", True))
        ttk.Checkbutton(self.capture_advanced_inline, text="Save session after login", variable=self.save_session_var
                        ).pack(side="left", padx=4)

        # Row 3: delay, no-overwrite, category filter
        r3 = ttk.Frame(top)
        r3.pack(fill="x", padx=6, pady=(4, 8))
        self.capture_advanced_row = r3

        ttk.Label(r3, text="Default delay (s):").pack(side="left")
        self.delay_var = tk.IntVar(value=3)
        ttk.Spinbox(r3, textvariable=self.delay_var, from_=0, to=60,
                     width=4).pack(side="left", padx=(4, 16))

        self.no_overwrite_var = tk.BooleanVar(value=self.gui_cfg.get("skip_existing_files", False))
        ttk.Checkbutton(r3, text="Skip existing files",
                        variable=self.no_overwrite_var).pack(side="left", padx=4)

        self.censor_during_capture_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(r3, text="Censor during capture",
                        variable=self.censor_during_capture_var).pack(side="left", padx=4)
        ttk.Label(r3, text="⚠ slow", foreground="#cc6600").pack(side="left")

        self.headed_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(r3, text="Show browser",
                        variable=self.headed_var).pack(side="left", padx=(12, 4))

        ttk.Label(r3, text="Category filter:").pack(side="left", padx=(16, 0))
        self.category_var = tk.StringVar(value="")
        ttk.Entry(r3, textvariable=self.category_var, width=26).pack(side="left", padx=4)
        ttk.Label(r3, text="(comma-separated, case-insensitive, empty = all)",
                  foreground="gray").pack(side="left")

        # Live-filter evidence checkboxes when category text changes
        self.category_var.trace_add("write", lambda *_: self._apply_category_filter())

        # ---- Middle: system + evidence selection + session recap ----
        mid_pane = ttk.PanedWindow(frame, orient="horizontal")
        mid_pane.pack(fill="both", expand=True, padx=8, pady=4)

        mid = ttk.LabelFrame(mid_pane, text="Systems & Evidence (check to include)")
        mid_pane.add(mid, weight=3)

        # Toolbar: expand/collapse all
        toolbar = ttk.Frame(mid)
        toolbar.grid(row=0, column=0, columnspan=2, sticky="w", padx=4, pady=(2, 0))
        ttk.Button(toolbar, text="▼ Expand All", width=12,
                   command=self._expand_all_evidence).pack(side="left", padx=(0, 4))
        ttk.Button(toolbar, text="▶ Collapse All", width=12,
                   command=self._collapse_all_evidence).pack(side="left")

        # Scrollable canvas
        canvas = tk.Canvas(mid, highlightthickness=0)
        vsb = ttk.Scrollbar(mid, orient="vertical", command=canvas.yview)
        hsb = ttk.Scrollbar(mid, orient="horizontal", command=canvas.xview)
        self.evidence_frame = ttk.Frame(canvas)
        self.evidence_frame.bind(
            "<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        self._evidence_canvas_win = canvas.create_window((0, 0), window=self.evidence_frame, anchor="nw")
        canvas.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        # Stretch inner frame to fill canvas width, but never shrink it
        def _sync_frame_width(event):
            frame_w = self.evidence_frame.winfo_reqwidth()
            canvas.itemconfigure(self._evidence_canvas_win, width=max(event.width, frame_w))
        canvas.bind("<Configure>", _sync_frame_width)

        canvas.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")
        mid.rowconfigure(1, weight=1)
        mid.columnconfigure(0, weight=1)

        # Bind mousewheel (macOS trackpad + mouse)
        def _on_mousewheel(event):
            canvas.yview_scroll(_wheel_scroll_units(event), "units")
        canvas.bind("<Enter>", lambda e: _bind_scroll(canvas, _on_mousewheel, all_widgets=True))
        canvas.bind("<Leave>", lambda e: _unbind_all_scroll(canvas))

        self._populate_evidence_tree()

        # ---- Right side: Active sessions recap (read-only) ----
        session_recap = ttk.LabelFrame(mid_pane, text="Active Sessions")
        mid_pane.add(session_recap, weight=0)

        self.session_recap_frame = ttk.Frame(session_recap)
        self.session_recap_frame.pack(fill="x", padx=6, pady=(6, 0))

        ttk.Button(session_recap, text="📋 Manage Sessions",
                   command=self._go_to_sessions_tab).pack(
                       fill="x", padx=6, pady=6)

        self._refresh_session_recap()

        # ---- Bottom buttons ----
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill="x", padx=8, pady=(4, 8))

        ttk.Button(btn_frame, text="Select All", command=self._select_all).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="Select with session",
                   command=self._select_with_session).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="Deselect All", command=self._deselect_all).pack(side="left", padx=2)
        self.capture_dry_run_btn = ttk.Button(btn_frame, text="Dry Run",
                              command=self._run_dry)
        self.capture_dry_run_btn.pack(side="left", padx=(16, 2))
        self.capture_readme_btn = ttk.Button(btn_frame, text="📖 README",
                             command=self._open_readme)
        self.capture_readme_btn.pack(side="left", padx=(16, 2))
        self.capture_start_btn = ttk.Button(
            btn_frame, text="▶  Start Capture", command=self._run_capture)
        self.capture_start_btn.pack(side="right", padx=2)

    # ── Session Tab ──────────────────────────────────────────────────────

    def _build_session_tab(self):
        """Build the Sessions tab with HAR import, session list, and login actions."""
        frame = self.session_tab

        self.session_title = ttk.Label(
            frame, text="1. Set up sessions", font=("", 13, "bold"))
        self.session_title.pack(anchor="w", padx=8, pady=(10, 2))
        self.session_intro = ttk.Label(frame,
                  text="Review the configured session method and expiry for each system. "
                  "Edit these values in Configuration → System.",
                  foreground="gray", wraplength=900)
        self.session_intro.pack(anchor="w", padx=8, pady=(0, 6))

        # ---- HAR import section ----
        har_lf = ttk.LabelFrame(frame, text="Import from HAR")
        har_lf.pack(fill="x", padx=8, pady=(0, 4))
        har_inner = ttk.Frame(har_lf)
        har_inner.pack(fill="x", padx=6, pady=4)

        self.har_folder_var = tk.StringVar(value=str(SCRIPT_DIR / "har_imports"))
        har_row = ttk.Frame(har_inner)
        har_row.pack(fill="x")
        ttk.Entry(har_row, textvariable=self.har_folder_var, width=50).pack(
            side="left", fill="x", expand=True)
        ttk.Button(har_row, text="Browse…",
                   command=self._browse_har_folder).pack(side="left", padx=(4, 0))

        har_btns = ttk.Frame(har_inner)
        har_btns.pack(fill="x", pady=(4, 0))
        ttk.Button(har_btns, text="Import All",
                   command=self._import_har_folder).pack(side="left")
        ttk.Button(har_btns, text="Open folder",
                   command=self._open_har_folder).pack(side="left", padx=(8, 0))
        ttk.Button(har_btns, text="How to export HAR",
                   command=self._show_cookie_help).pack(side="left", padx=(8, 0))

        # ---- Session list with configured method ----
        sess_lf = ttk.LabelFrame(frame, text="Sessions")
        sess_lf.pack(fill="x", padx=8, pady=4)

        sp = ttk.Frame(sess_lf)
        sp.pack(fill="both", expand=True, padx=8, pady=(8, 4))

        # Use grid layout so the scrollable area gets proper vertical space
        # Row 0: headers, Row 1: separator, Row 2: scrollable list (expands)
        hdr = ttk.Frame(sp)
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self.session_system_header = ttk.Label(
            hdr, text="System", font=("", 10, "bold"), anchor="w")
        self.session_method_header = ttk.Label(
            hdr, text="Method", font=("", 10, "bold"), anchor="w")
        self.session_expiry_header = ttk.Label(
            hdr, text="Expiry", font=("", 10, "bold"), anchor="w")
        self.session_status_header = ttk.Label(
            hdr, text="Session Status", font=("", 10, "bold"), anchor="w")
        self.session_system_header.grid(row=0, column=0, sticky="w", padx=(0, 4))
        self.session_method_header.grid(row=0, column=1, sticky="w", padx=4)
        self.session_expiry_header.grid(row=0, column=2, sticky="w", padx=4)
        self.session_status_header.grid(row=0, column=3, sticky="w", padx=(4, 0))
        # Match column widths with the data rows
        hdr.columnconfigure(0, minsize=155)
        hdr.columnconfigure(1, minsize=105)
        hdr.columnconfigure(2, minsize=95)
        hdr.columnconfigure(3, weight=1)

        sep = ttk.Separator(sp, orient="horizontal")
        sep.grid(row=1, column=0, sticky="ew", pady=(0, 4))

        # Session list (scrollable canvas for many systems)
        sess_canvas = tk.Canvas(sp, highlightthickness=0, borderwidth=0, height=60)
        sess_scrollbar = ttk.Scrollbar(sp, orient="vertical", command=sess_canvas.yview)
        self.session_frame = ttk.Frame(sess_canvas)

        def _fit_session_list(_event=None):
            """Size the list to its rows, capped to the space left in the tab."""
            content_h = self.session_frame.winfo_reqheight()
            other_h = frame.winfo_reqheight() - sess_canvas.winfo_reqheight()
            available_h = frame.winfo_height() - other_h
            target_h = max(60, min(content_h, available_h))
            if target_h != sess_canvas.winfo_reqheight():
                sess_canvas.configure(height=target_h)

        def _on_session_content_change(_event=None):
            sess_canvas.configure(scrollregion=sess_canvas.bbox("all"))
            self.after_idle(_fit_session_list)

        self.session_frame.bind("<Configure>", _on_session_content_change)
        frame.bind("<Configure>", lambda e: self.after_idle(_fit_session_list))
        self._sess_canvas_win = sess_canvas.create_window(
            (0, 0), window=self.session_frame, anchor="nw")
        sess_canvas.configure(yscrollcommand=sess_scrollbar.set)
        sess_canvas.bind(
            "<Configure>",
            lambda e: sess_canvas.itemconfig(self._sess_canvas_win, width=e.width))

        sess_canvas.grid(row=2, column=0, sticky="nsew")
        sess_scrollbar.grid(row=2, column=1, sticky="ns")

        sp.rowconfigure(2, weight=1)
        sp.columnconfigure(0, weight=1)

        # Mousewheel scrolling
        def _on_sess_mousewheel(event):
            if sess_canvas.yview() != (0.0, 1.0):
                sess_canvas.yview_scroll(_wheel_scroll_units(event), "units")

        def _bind_sess_scroll(event):
            _bind_scroll(sess_canvas, _on_sess_mousewheel, all_widgets=True)

        def _unbind_sess_scroll(event):
            _unbind_all_scroll(sess_canvas)

        sess_canvas.bind("<Enter>", _bind_sess_scroll)
        sess_canvas.bind("<Leave>", _unbind_sess_scroll)

        self.session_vars: dict[str, tk.BooleanVar] = {}
        self._refresh_session_status()

        # ---- Bottom action buttons ----
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill="x", padx=8, pady=(4, 8))

        top_btns = ttk.Frame(btn_frame)
        top_btns.pack(fill="x", pady=(0, 4))
        ttk.Button(top_btns, text="Check All",
                   command=self._check_all_sessions).pack(side="left", padx=2)
        ttk.Button(top_btns, text="Uncheck All",
                   command=self._uncheck_all_sessions).pack(side="left", padx=2)
        ttk.Button(top_btns, text="Check All with Valid Session",
                   command=self._check_valid_sessions).pack(side="left", padx=2)
        ttk.Button(top_btns, text="Clear Expired Sessions",
                   command=self._clear_expired_sessions).pack(side="left", padx=(12, 2))
        self.session_advanced_actions = ttk.Frame(top_btns)
        self.session_advanced_actions.pack(side="left", padx=(12, 0))
        ttk.Button(self.session_advanced_actions, text="Clear Selected Sessions",
               command=self._clear_selected_sessions).pack(side="left", padx=2)
        ttk.Button(self.session_advanced_actions, text="Clear All Sessions",
               command=self._clear_all_sessions).pack(side="left", padx=2)

        ttk.Separator(btn_frame, orient="horizontal").pack(fill="x", pady=4)

        action_btns = ttk.Frame(btn_frame)
        action_btns.pack(fill="x")
        self.session_hint_var = tk.StringVar()
        ttk.Label(
            action_btns, textvariable=self.session_hint_var,
            foreground="#075985",
        ).pack(side="right", padx=4)
        self._method_icons = {m: _load_icon(SCRIPT_DIR / "assets" / f"{m}.png")
                              for m in ("interactive", "isolated")}
        self.session_select_interactive_btn = ttk.Button(
            action_btns, text="Select all Interactive", image=self._method_icons["interactive"] or "",
            compound="left", command=lambda: self._select_method_systems("interactive"))
        self.session_select_interactive_btn.pack(side="left", padx=2)
        self.session_select_isolated_btn = ttk.Button(
            action_btns, text="Select all Isolated", image=self._method_icons["isolated"] or "",
            compound="left", command=lambda: self._select_method_systems("isolated"))
        self.session_select_isolated_btn.pack(side="left", padx=2)
        self.session_login_selected_btn = ttk.Button(
            action_btns, text="🔑 Login & Save Selected",
            command=self._login_save_selected)
        self.session_login_selected_btn.pack(side="left", padx=(12, 2))
        self.session_continue_btn = ttk.Button(
            action_btns, text="▶  Continue to Capture",
            command=self._go_capture_with_session)
        self.session_continue_btn.pack(side="left", padx=(16, 2))

    def _go_to_sessions_tab(self):
        """Switch to the Sessions tab."""
        self.notebook.select(self.session_tab)

    def _go_capture_with_session(self):
        """Copy the selected session systems to Capture and switch to it."""
        selected = {
            name for name, var in self.session_vars.items() if var.get()
        }
        self._select_capture_systems(selected)
        self._capture_selection_custom = True
        self.notebook.select(self.capture_tab)
        self._update_workflow_guidance()

    def _update_workflow_guidance(self):
        """Emphasize the next action in the normal session-to-capture flow."""
        required = (
            "session_login_selected_btn", "session_select_isolated_btn", "session_select_interactive_btn",
            "session_continue_btn", "session_hint_var",
            "capture_start_btn", "capture_hint_var",
        )
        if not all(hasattr(self, name) for name in required):
            return

        selected_sessions = {
            name for name, var in self.session_vars.items() if var.get()
        }
        valid_sessions = set(self._systems_with_session())
        sessions_ready = bool(selected_sessions) and selected_sessions <= valid_sessions

        if not selected_sessions:
            self.session_hint_var.set("Next: select one or more systems")
        elif sessions_ready:
            self.session_hint_var.set("Next: continue to Capture")
        else:
            self.session_hint_var.set("Next: log in and save the selected sessions")

        self.session_login_selected_btn.configure(
            style="Guide.TButton" if selected_sessions and not sessions_ready else "TButton",
            state="normal" if selected_sessions else "disabled",
        )
        for method, btn in (("isolated", self.session_select_isolated_btn),
                            ("interactive", self.session_select_interactive_btn)):
            btn.configure(state="normal" if self._login_method_systems(method) else "disabled")
        self.session_continue_btn.configure(
            style="Guide.TButton" if sessions_ready else "TButton",
            state="normal" if sessions_ready else "disabled",
        )

        capture_ready = any(var.get() for var in self.system_vars.values())
        self.capture_hint_var.set(
            "Next: start the capture" if capture_ready
            else "Select systems with valid sessions"
        )
        self.capture_start_btn.configure(
            style="Guide.TButton" if capture_ready else "TButton",
            state="normal" if capture_ready else "disabled",
        )

    def _update_session_summary(self):
        """Update the compact session status label in the Capture tab."""
        total = 0
        active = 0
        for sys_name, sys_cfg in self.systems.items():
            if not sys_cfg.get("login_url"):
                continue
            total += 1
            if sys_cfg.get("session_disabled"):
                continue
            sessions_dir = SCRIPT_DIR / "sessions"
            for suffix in (".har.json", ".login.json"):
                if (sessions_dir / f"{sys_name}{suffix}").exists():
                    active += 1
                    break
        self._refresh_session_recap()

    def _refresh_session_recap(self):
        """Rebuild the compact active-sessions list in the Capture tab."""
        if not hasattr(self, "session_recap_frame"):
            return
        for w in self.session_recap_frame.winfo_children():
            w.destroy()

        sessions_dir = SCRIPT_DIR / "sessions"
        any_shown = False

        for sys_name in sorted(self.systems):
            sys_cfg = self.systems[sys_name]
            if not sys_cfg.get("login_url"):
                continue
            if sys_cfg.get("session_disabled"):
                continue

            har_path = sessions_dir / f"{sys_name}.har.json"
            login_path = sessions_dir / f"{sys_name}.login.json"
            has_har = har_path.exists()
            has_login = login_path.exists()

            if not has_har and not has_login:
                continue

            # Pick the active source
            current_file = sys_cfg.get("session_file", "")
            if has_login and current_file.endswith(".login.json"):
                source_path, source_label = login_path, "Login"
            elif has_har:
                source_path, source_label = har_path, "HAR"
            else:
                source_path, source_label = login_path, "Login"

            date_str, _detail, color, short = self._session_age(source_path, sys_name)

            row = ttk.Frame(self.session_recap_frame)
            row.pack(anchor="w", fill="x", pady=1)
            ttk.Label(row, text=sys_name,
                      width=14, anchor="w").pack(side="left")
            ttk.Label(row, text=f"{source_label} {short}",
                      foreground=color, font=("", 11)).pack(side="left")
            any_shown = True

        if not any_shown:
            ttk.Label(self.session_recap_frame,
                      text="No active sessions.\nGo to Sessions tab to set up.",
                      foreground="gray").pack(pady=8)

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
        # (system checked, checked evidence names, known evidence names)
        previous: dict[str, tuple[bool, set[str], set[str]]] = {}
        if self._capture_selection_custom:
            for sys_name, svar in self.system_vars.items():
                names = self._evidence_names.get(sys_name, {})
                checked = {
                    names[idx] for idx, evar in self.evidence_vars.get(sys_name, {}).items()
                    if evar.get() and idx in names
                }
                previous[sys_name] = (svar.get(), checked, set(names.values()))

        for w in self.evidence_frame.winfo_children():
            w.destroy()
        self.system_vars.clear()
        self.evidence_vars.clear()
        self._evidence_names.clear()
        self._evidence_widgets.clear()
        self._system_header_widgets.clear()

        # Pre-select only systems with an enabled, unexpired session.
        with_session = set(self._systems_with_session())

        for sys_name, sys_cfg in sorted(self.systems.items()):
            # Skip disabled systems in the Capture tab
            if sys_cfg.get("disabled"):
                continue

            # Keep the user's choice; otherwise auto-select systems with an active session
            selected, checked_names, known_names = previous.get(
                sys_name, (sys_name in with_session, set(), set()))
            svar = tk.BooleanVar(value=selected)
            svar.trace_add("write", lambda *_: self._update_workflow_guidance())
            self.system_vars[sys_name] = svar
            self.evidence_vars[sys_name] = {}
            self._evidence_names[sys_name] = {}
            self._evidence_widgets[sys_name] = []

            evidence_items = self._sorted_evidence(sys_cfg.get("evidence", []))
            count = len(evidence_items)
            collapsed = sys_name in self._collapsed_systems

            login_label = sys_cfg.get("login_url") or "public (no login)"

            # System header row — checkbox + collapse toggle
            sys_row = ttk.Frame(self.evidence_frame)
            sys_row.pack(anchor="w", fill="x", padx=4, pady=(8, 0))
            self._system_header_widgets[sys_name] = sys_row

            arrow_label = ttk.Label(sys_row, text="▶" if collapsed else "▼",
                                    cursor="hand2", width=2)
            arrow_label.pack(side="left")

            sys_cb = ttk.Checkbutton(
                sys_row,
                text=f"  {sys_name.upper()}   —   {login_label}  ({count})",
                variable=svar,
                command=lambda n=sys_name: self._toggle_system(n),
                style="Bold.TCheckbutton",
            )
            sys_cb.pack(side="left")

            for idx, item in evidence_items:
                name = item["file_name"]
                evar = tk.BooleanVar(
                    value=name in checked_names if name in known_names else selected)
                self.evidence_vars[sys_name][idx] = evar
                self._evidence_names[sys_name][idx] = name
                cat = f" [{item.get('category', '')}]" if item.get("category") else ""
                label = f"{item['file_name']}{cat}  —  {item['description']}"
                ecb = ttk.Checkbutton(
                    self.evidence_frame, text=label, variable=evar,
                    command=lambda n=sys_name: self._on_evidence_toggle(n),
                )
                ecb.pack(anchor="w", padx=32)
                self._evidence_widgets[sys_name].append(ecb)
                if collapsed:
                    ecb.pack_forget()

            # Bind click on arrow to toggle collapse
            arrow_label.bind("<Button-1>",
                lambda e, n=sys_name, lbl=arrow_label: self._toggle_collapse(n, lbl))

    def _toggle_collapse(self, sys_name: str, arrow_label: ttk.Label):
        """Toggle collapse/expand of evidence items for a system."""
        if sys_name in self._collapsed_systems:
            self._collapsed_systems.discard(sys_name)
            arrow_label.configure(text="▼")
            # Re-pack widgets in order immediately after the system header row
            prev = self._system_header_widgets[sys_name]
            for w in self._evidence_widgets.get(sys_name, []):
                w.pack(anchor="w", padx=32, after=prev)
                prev = w
        else:
            self._collapsed_systems.add(sys_name)
            arrow_label.configure(text="▶")
            for w in self._evidence_widgets.get(sys_name, []):
                w.pack_forget()
    def _expand_all_evidence(self):
        """Expand all collapsed systems."""
        for sys_name in list(self._collapsed_systems):
            header = self._system_header_widgets.get(sys_name)
            if header:
                # Find the arrow label (first child of header)
                for child in header.winfo_children():
                    if isinstance(child, ttk.Label):
                        self._toggle_collapse(sys_name, child)
                        break

    def _collapse_all_evidence(self):
        """Collapse all expanded systems."""
        for sys_name in list(self._evidence_widgets.keys()):
            if sys_name not in self._collapsed_systems:
                header = self._system_header_widgets.get(sys_name)
                if header:
                    for child in header.winfo_children():
                        if isinstance(child, ttk.Label):
                            self._toggle_collapse(sys_name, child)
                            break

    def _toggle_system(self, sys_name: str):
        self._capture_selection_custom = True
        val = self.system_vars[sys_name].get()
        for evar in self.evidence_vars.get(sys_name, {}).values():
            evar.set(val)

    def _on_evidence_toggle(self, sys_name: str):
        """Auto-select/deselect the parent system based on evidence state."""
        self._capture_selection_custom = True
        any_checked = any(v.get() for v in self.evidence_vars[sys_name].values())
        self.system_vars[sys_name].set(any_checked)

    def _apply_category_filter(self):
        """Check/uncheck evidence items based on the category filter text."""
        self._capture_selection_custom = True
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
        self._capture_selection_custom = True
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

    def _process_ui_queue(self):
        try:
            for _ in range(200):
                callback, args = self._ui_queue.get_nowait()
                callback(*args)
        except Empty:
            pass
        finally:
            self.after(50, self._process_ui_queue)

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
        self._ui_queue.put((_do, ()))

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
        output_dir = self._current_output_dir()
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

    def _current_output_dir(self) -> Path:
        """Return the evidence directory used by the current capture settings."""
        output_dir = Path(self.output_var.get())
        if self.date_folder_var.get():
            output_dir /= datetime.now().strftime("%Y-%m-%d")
        return output_dir

    def _open_evidence_folder(self):
        """Open the current evidence output directory in the file manager."""
        output_dir = getattr(self, "_last_evidence_dir", self._current_output_dir())
        if not output_dir.is_dir():
            messagebox.showinfo(
                "Evidence Folder",
                f"No evidence folder exists yet:\n{output_dir}\n\nRun a capture first.",
            )
            return
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(output_dir)])
            elif sys.platform == "win32":
                os.startfile(str(output_dir))
            else:
                subprocess.Popen(["xdg-open", str(output_dir)])
        except OSError as exc:
            messagebox.showwarning(
                "Evidence Folder", f"Could not open {output_dir}:\n{exc}"
            )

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
        ttk.Button(btn_bar, text="Open Evidence Folder",
                 command=self._open_evidence_folder).pack(side="left", padx=2)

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
                  "Timestamped copies are saved into a 'timestamped/' subfolder, or replace the "
                  "originals when 'Keep only timestamped images' is on (Capture tab).",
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

        # ── Side-by-side: settings (left) + preview (right) ──
        panes = ttk.PanedWindow(frame, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=8, pady=(8, 4))

        # ── Left pane: settings ──
        left = ttk.Frame(panes)

        # Settings fields
        settings_frame = ttk.LabelFrame(left, text="Timestamp Overlay Settings")
        settings_frame.pack(fill="both", expand=True, pady=(0, 4))

        inner = ttk.Frame(settings_frame)
        inner.pack(fill="x", padx=6, pady=6)
        inner.columnconfigure(1, weight=1)

        wm = self.timestamp_cfg
        fields = {}
        frow = 0

        def add_field(label, key, width=10):
            nonlocal frow
            ttk.Label(inner, text=label).grid(row=frow, column=0, sticky="w", padx=(0, 8), pady=2)
            val = wm.get(key, TIMESTAMP_DEFAULTS.get(key, ""))
            var = tk.StringVar(value=str(val))
            ttk.Entry(inner, textvariable=var, width=width).grid(row=frow, column=1, sticky="w", pady=2)
            fields[key] = var
            frow += 1

        ttk.Label(inner, text="Position:").grid(row=frow, column=0, sticky="w", padx=(0, 8), pady=2)
        pos_var = tk.StringVar(value=wm.get("position", "bottom-right"))
        ttk.Combobox(inner, textvariable=pos_var, values=VALID_POSITIONS,
                     state="readonly", width=14).grid(row=frow, column=1, sticky="w", pady=2)
        fields["position"] = pos_var
        frow += 1

        add_field("Opacity (0-255):", "opacity")
        add_field("Font Size:", "font_size")
        add_field("Margin (px):", "margin")
        add_field("Border Width:", "border_width")

        def add_color(label, key):
            nonlocal frow
            ttk.Label(inner, text=label).grid(row=frow, column=0, sticky="w", padx=(0, 8), pady=2)
            c = wm.get(key, TIMESTAMP_DEFAULTS[key])
            var = tk.StringVar(value=f"{c[0]},{c[1]},{c[2]}")
            ttk.Entry(inner, textvariable=var, width=14).grid(row=frow, column=1, sticky="w", pady=2)
            fields[key] = var
            frow += 1

        add_color("Background (R,G,B):", "bg_color")
        add_color("Text Color (R,G,B):", "text_color")
        add_color("Border Color (R,G,B):", "border_color")

        def save_ts():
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

        ttk.Button(inner, text="Apply Changes", command=save_ts).grid(
            row=frow, column=0, columnspan=2, pady=(8, 4), sticky="w")

        # ── Right pane: preview ──
        right = ttk.Frame(panes)

        ttk.Label(right, text="Preview", font=("", 12, "bold")).pack(anchor="w", pady=(0, 4))

        preview_canvas = tk.Canvas(right, width=520, height=280, bg="#e0e0e0",
                                   highlightthickness=1, highlightbackground="#999")
        preview_canvas.pack(anchor="nw", pady=2)
        self._wm_preview_canvas = preview_canvas
        self._wm_preview_photo = None

        def refresh_preview():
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

            pw, ph = 520, 280
            img = Image.new("RGBA", (pw, ph), (210, 215, 220, 255))
            draw = ImageDraw.Draw(img)
            draw.rectangle([0, 0, pw, 24], fill=(50, 60, 80, 255))
            for y_off in range(36, ph - 10, 14):
                draw.rectangle([16, y_off, pw - 16, y_off + 8], fill=(190, 195, 200, 255))

            overlay = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
            od = ImageDraw.Draw(overlay)

            scale = pw / 1920
            scaled_font = max(10, int(font_size * scale * 2.5))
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
                x, y = scaled_margin, scaled_margin + 24
            elif position == "top-right":
                x, y = pw - box_w - scaled_margin, scaled_margin + 24
            elif position == "bottom-left":
                x, y = scaled_margin, ph - box_h - scaled_margin
            else:
                x, y = pw - box_w - scaled_margin, ph - box_h - scaled_margin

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

        for var in fields.values():
            var.trace_add("write", lambda *_: refresh_preview())

        panes.add(left, weight=1)
        panes.add(right, weight=2)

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
        if self.timestamped_only_var.get():
            cmd.append("--in-place")
        if self.ts_skip_existing_var.get():
            cmd.append("--no-overwrite")
        self._run_in_log(cmd, "Timestamp")

    # ── Censor Tab ───────────────────────────────────────────────────────

    def _build_censor_tab(self):
        frame = self.censor_tab

        ttk.Label(frame, text="Censor sensitive data in evidence screenshots",
                  font=("", 12, "bold")).pack(anchor="w", padx=8, pady=(12, 4))
        ttk.Label(frame, text="Select an evidence folder. Censored copies are saved into a "
                  "'censored/' subfolder. Uses OCR + regex patterns from config.yaml.",
                  foreground="gray", wraplength=800).pack(anchor="w", padx=8, pady=(0, 8))

        # Folder picker
        folder_frame = ttk.LabelFrame(frame, text="Evidence Folder")
        folder_frame.pack(fill="x", padx=8, pady=4)

        row = ttk.Frame(folder_frame)
        row.pack(fill="x", padx=6, pady=6)

        self.censor_folder_var = tk.StringVar(
            value=str(SCRIPT_DIR / "evidence" / datetime.now().strftime("%Y-%m-%d"))
        )
        ttk.Entry(row, textvariable=self.censor_folder_var, width=60).pack(side="left", padx=(0, 4))
        ttk.Button(row, text="Browse…", command=self._browse_censor_folder).pack(side="left")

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
                self._censor_quick_var = tk.StringVar()
                cb = ttk.Combobox(pick_frame, textvariable=self._censor_quick_var,
                                  values=date_dirs, state="readonly", width=20)
                cb.pack(side="left", padx=4)
                cb.bind("<<ComboboxSelected>>", lambda e: self.censor_folder_var.set(
                    str(evidence_dir / self._censor_quick_var.get())))

        # Source selection + buttons (compact row)
        ctrl_frame = ttk.Frame(frame)
        ctrl_frame.pack(fill="x", padx=8, pady=(4, 4))

        self.censor_source_var = tk.StringVar(value="timestamped")
        ttk.Label(ctrl_frame, text="Source:").pack(side="left")
        ttk.Radiobutton(ctrl_frame, text="Timestamped",
                        variable=self.censor_source_var, value="timestamped").pack(side="left", padx=(4, 8))
        ttk.Radiobutton(ctrl_frame, text="DOM-censored",
                        variable=self.censor_source_var, value="dom-censored").pack(side="left", padx=(0, 8))
        ttk.Radiobutton(ctrl_frame, text="Raw",
                        variable=self.censor_source_var, value=".").pack(side="left", padx=(0, 16))

        self.censor_skip_existing_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(ctrl_frame, text="Skip existing",
                        variable=self.censor_skip_existing_var).pack(side="left", padx=(0, 16))

        ttk.Button(ctrl_frame, text="Dry Run", command=self._run_censor_dry).pack(side="left", padx=2)
        ttk.Button(ctrl_frame, text="▶  Censor", command=self._run_censor).pack(side="left", padx=2)
        ttk.Separator(ctrl_frame, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Button(ctrl_frame, text="✎  Manual Censor", command=self._manual_censor).pack(side="left", padx=2)
        ttk.Button(ctrl_frame, text="▶  Replay Recipes", command=self._replay_recipes).pack(side="left", padx=2)

        # ── Side-by-side: settings (left, narrow) + patterns (right, wide) ──
        panes = ttk.PanedWindow(frame, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=8, pady=(4, 4))

        # ── Left pane: OCR + DOM settings (scrollable) ──
        left = ttk.Frame(panes)

        left_canvas = tk.Canvas(left, highlightthickness=0)
        left_vsb = ttk.Scrollbar(left, orient="vertical", command=left_canvas.yview)
        left_inner = ttk.Frame(left_canvas)

        left_inner.bind("<Configure>",
                        lambda e: left_canvas.configure(scrollregion=left_canvas.bbox("all")))
        self._censor_left_win = left_canvas.create_window((0, 0), window=left_inner, anchor="nw")

        def _cl_sync_width(event):
            left_canvas.itemconfigure(self._censor_left_win,
                                      width=max(event.width, left_inner.winfo_reqwidth()))
        left_canvas.bind("<Configure>", _cl_sync_width)
        left_canvas.configure(yscrollcommand=left_vsb.set)
        left_canvas.pack(side="left", fill="both", expand=True)
        left_vsb.pack(side="right", fill="y")

        def _cl_mousewheel(event):
            left_canvas.yview_scroll(_wheel_scroll_units(event), "units")
        left_canvas.bind("<Enter>", lambda e: _bind_scroll(left_canvas, _cl_mousewheel, all_widgets=True))
        left_canvas.bind("<Leave>", lambda e: _unbind_all_scroll(left_canvas))

        cc = self.censor_cfg
        ocr_cfg = cc.get("ocr", CENSOR_DEFAULTS["ocr"])
        dom_cfg = cc.get("dom", CENSOR_DEFAULTS["dom"])

        # OCR settings
        ocr_frame = ttk.LabelFrame(left_inner, text="OCR Settings (image censoring)")
        ocr_frame.pack(fill="x", pady=(0, 8))

        ocr_inner = ttk.Frame(ocr_frame)
        ocr_inner.pack(fill="x", padx=6, pady=6)
        ocr_inner.columnconfigure(1, weight=1)

        gen_fields = {}
        grow = 0
        for label, key in [("Pixelate Block Size:", "pixelate_block_size"),
                           ("Padding (px):", "padding"),
                           ("Min OCR Confidence:", "min_confidence"),
                           ("Entropy Min Length:", "entropy_min_length"),
                           ("Entropy Threshold:", "entropy_threshold")]:
            ttk.Label(ocr_inner, text=label).grid(row=grow, column=0, sticky="w", padx=(0, 8), pady=2)
            var = tk.StringVar(value=str(ocr_cfg.get(key, CENSOR_DEFAULTS["ocr"].get(key, ""))))
            ttk.Entry(ocr_inner, textvariable=var, width=10).grid(row=grow, column=1, sticky="w", pady=2)
            gen_fields[key] = var
            grow += 1

        # OCR preview
        ocr_preview = tk.Canvas(ocr_frame, width=280, height=50, bg="#e0e0e0",
                                highlightthickness=1, highlightbackground="#999")
        ocr_preview.pack(padx=6, pady=(0, 6))
        self._ocr_preview_photo = None

        def refresh_ocr_preview():
            try:
                block = int(gen_fields["pixelate_block_size"].get())
                pad = int(gen_fields["padding"].get())
            except ValueError:
                return
            pw, ph = 280, 50
            img = Image.new("RGB", (pw, ph), (240, 240, 240))
            draw = ImageDraw.Draw(img)
            try:
                font = ImageFont.truetype("Courier New.ttf", 16)
            except OSError:
                try:
                    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 16)
                except OSError:
                    font = ImageFont.load_default()
            sample = "226817515299"
            bbox = draw.textbbox((0, 0), sample, font=font)
            tx = 10
            ty = (ph - (bbox[3] - bbox[1])) // 2
            draw.text((tx, ty), sample, fill=(30, 30, 30), font=font)
            rx1 = max(0, tx - pad)
            ry1 = max(0, ty - pad)
            rx2 = min(pw, tx + (bbox[2] - bbox[0]) + pad)
            ry2 = min(ph, ty + (bbox[3] - bbox[1]) + pad)
            block = max(2, block)
            region = img.crop((rx1, ry1, rx2, ry2))
            rw, rh = region.size
            small = region.resize((max(1, rw // block), max(1, rh // block)), Image.BILINEAR)
            pixelated = small.resize((rw, rh), Image.NEAREST)
            img.paste(pixelated, (rx1, ry1))
            draw2 = ImageDraw.Draw(img)
            try:
                sfont = ImageFont.truetype("Courier New.ttf", 11)
            except OSError:
                sfont = font
            draw2.text((rx2 + 6, ty + 2), "← pixelated", fill=(100, 100, 100), font=sfont)
            photo = ImageTk.PhotoImage(img)
            self._ocr_preview_photo = photo
            ocr_preview.delete("all")
            ocr_preview.create_image(0, 0, anchor="nw", image=photo)

        refresh_ocr_preview()
        for var in [gen_fields["pixelate_block_size"], gen_fields["padding"]]:
            var.trace_add("write", lambda *_: refresh_ocr_preview())

        # DOM settings
        dom_frame = ttk.LabelFrame(left_inner, text="DOM Settings (capture censoring)")
        dom_frame.pack(fill="x", pady=(0, 8))

        dom_inner = ttk.Frame(dom_frame)
        dom_inner.pack(fill="x", padx=6, pady=6)
        dom_inner.columnconfigure(1, weight=1)

        dom_fields = {}
        ttk.Label(dom_inner, text="Replacement CSS:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        dom_style_var = tk.StringVar(value=dom_cfg.get("replacement_style",
                                                        CENSOR_DEFAULTS["dom"]["replacement_style"]))
        ttk.Entry(dom_inner, textvariable=dom_style_var, width=30).grid(row=0, column=1, sticky="ew", pady=2)
        dom_fields["replacement_style"] = dom_style_var
        ttk.Label(dom_inner, text="CSS applied to matched text (e.g. background:#000; color:#000)",
                  foreground="gray").grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 2))

        # DOM preview
        dom_preview = tk.Canvas(dom_frame, width=280, height=50, bg="#ffffff",
                                highlightthickness=1, highlightbackground="#999")
        dom_preview.pack(padx=6, pady=(0, 6))
        self._dom_preview_photo = None

        def _parse_css_color(css_val):
            css_val = css_val.strip().lower()
            named = {"black": (0, 0, 0), "white": (255, 255, 255), "red": (255, 0, 0),
                     "green": (0, 128, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0),
                     "gray": (128, 128, 128), "grey": (128, 128, 128)}
            if css_val in named:
                return named[css_val]
            if css_val.startswith("#"):
                h = css_val[1:]
                if len(h) == 3:
                    h = h[0]*2 + h[1]*2 + h[2]*2
                if len(h) == 6:
                    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
            return None

        def _parse_css_props(css_str):
            bg = (0, 0, 0)
            fg = (0, 0, 0)
            for prop in css_str.split(";"):
                prop = prop.strip()
                if not prop or ":" not in prop:
                    continue
                key, val = prop.split(":", 1)
                key = key.strip().lower()
                parsed = _parse_css_color(val)
                if parsed is None:
                    continue
                if key == "background" or key == "background-color":
                    bg = parsed
                elif key == "color":
                    fg = parsed
            return bg, fg

        def refresh_dom_preview():
            css = dom_fields["replacement_style"].get()
            bg_color, fg_color = _parse_css_props(css)
            pw, ph = 280, 50
            img = Image.new("RGB", (pw, ph), (255, 255, 255))
            draw = ImageDraw.Draw(img)
            try:
                font = ImageFont.truetype("Courier New.ttf", 16)
            except OSError:
                try:
                    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 16)
                except OSError:
                    font = ImageFont.load_default()
            draw.text((10, 5), "Account:", fill=(80, 80, 80), font=font)
            sample = "226817515299"
            bbox = draw.textbbox((0, 0), sample, font=font)
            tx = 120
            ty = 5
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            draw.rectangle([tx - 2, ty - 1, tx + tw + 2, ty + th + 3], fill=bg_color)
            draw.text((tx, ty), sample, fill=fg_color, font=font)
            draw.text((10, 28), "Email:", fill=(80, 80, 80), font=font)
            email = "user@example.com"
            ebbox = draw.textbbox((0, 0), email, font=font)
            ew = ebbox[2] - ebbox[0]
            eh = ebbox[3] - ebbox[1]
            draw.rectangle([120 - 2, 28 - 1, 120 + ew + 2, 28 + eh + 3], fill=bg_color)
            draw.text((120, 28), email, fill=fg_color, font=font)
            photo = ImageTk.PhotoImage(img)
            self._dom_preview_photo = photo
            dom_preview.delete("all")
            dom_preview.create_image(0, 0, anchor="nw", image=photo)

        refresh_dom_preview()
        dom_style_var.trace_add("write", lambda *_: refresh_dom_preview())

        # Save button at bottom of left pane
        def save_censor():
            try:
                cc["ocr"] = {
                    "pixelate_block_size": int(gen_fields["pixelate_block_size"].get()),
                    "padding": int(gen_fields["padding"].get()),
                    "min_confidence": int(gen_fields["min_confidence"].get()),
                    "entropy_min_length": int(gen_fields["entropy_min_length"].get()),
                    "entropy_threshold": float(gen_fields["entropy_threshold"].get()),
                }
                cc["dom"] = {
                    "replacement_style": dom_fields["replacement_style"].get(),
                }
            except ValueError as e:
                messagebox.showerror("Invalid Value", f"Check numeric fields: {e}")
                return

            gp = []
            for line in self._censor_gp_text.get("1.0", "end").strip().splitlines():
                line = line.strip()
                if not line:
                    continue
                if ": " in line:
                    label, pattern = line.split(": ", 1)
                    gp.append({"label": label, "pattern": pattern})
                else:
                    gp.append({"label": line, "pattern": line})
            cc["global_patterns"] = gp

            gs = [s.strip() for s in self._censor_gs_text.get("1.0", "end").strip().splitlines() if s.strip()]
            cc["global_strings"] = gs

            sp: dict[str, list] = {}
            for line in self._censor_sp_text.get("1.0", "end").strip().splitlines():
                line = line.strip()
                if not line or " | " not in line:
                    continue
                sys_part, rest = line.split(" | ", 1)
                sys_name = sys_part.strip()
                if ": " in rest:
                    label, pattern = rest.split(": ", 1)
                    sp.setdefault(sys_name, []).append({"label": label, "pattern": pattern})
                else:
                    sp.setdefault(sys_name, []).append({"label": rest, "pattern": rest})
            cc["system_patterns"] = sp

            ss: dict[str, list] = {}
            for line in self._censor_ss_text.get("1.0", "end").strip().splitlines():
                line = line.strip()
                if not line or " | " not in line:
                    continue
                sys_part, string_val = line.split(" | ", 1)
                ss.setdefault(sys_part.strip(), []).append(string_val.strip())
            cc["system_strings"] = ss

            self.censor_cfg = cc
            self._save_config()

        ttk.Button(left_inner, text="Save Changes", command=save_censor).pack(anchor="w", pady=(4, 8), padx=4)

        # ── Right pane: patterns + strings (scrollable) ──
        right = ttk.Frame(panes)

        right_canvas = tk.Canvas(right, highlightthickness=0)
        right_vsb = ttk.Scrollbar(right, orient="vertical", command=right_canvas.yview)
        right_inner = ttk.Frame(right_canvas)

        right_inner.bind("<Configure>",
                         lambda e: right_canvas.configure(scrollregion=right_canvas.bbox("all")))
        self._censor_right_win = right_canvas.create_window((0, 0), window=right_inner, anchor="nw")

        def _cr_sync_width(event):
            right_canvas.itemconfigure(self._censor_right_win,
                                       width=max(event.width, right_inner.winfo_reqwidth()))
        right_canvas.bind("<Configure>", _cr_sync_width)
        right_canvas.configure(yscrollcommand=right_vsb.set)
        right_canvas.pack(side="left", fill="both", expand=True)
        right_vsb.pack(side="right", fill="y")

        def _cr_mousewheel(event):
            right_canvas.yview_scroll(_wheel_scroll_units(event), "units")
        right_canvas.bind("<Enter>", lambda e: _bind_scroll(right_canvas, _cr_mousewheel, all_widgets=True))
        right_canvas.bind("<Leave>", lambda e: _unbind_all_scroll(right_canvas))

        def _make_text_widget(parent, label, hint, content, height=10):
            """Create a LabelFrame with a scrollable Text widget."""
            lf = ttk.LabelFrame(parent, text=label)
            lf.pack(fill="x", pady=(0, 6))

            txt_frame = ttk.Frame(lf)
            txt_frame.pack(fill="x", padx=4, pady=4)

            txt = tk.Text(txt_frame, font=("Menlo", 11), wrap="none", height=height)
            vsb = ttk.Scrollbar(txt_frame, orient="vertical", command=txt.yview)
            hsb = ttk.Scrollbar(txt_frame, orient="horizontal", command=txt.xview)
            txt.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
            txt.pack(side="left", fill="x", expand=True)
            vsb.pack(side="right", fill="y")
            hsb_frame = ttk.Frame(lf)
            hsb_frame.pack(fill="x", padx=4)
            hsb.master = hsb_frame
            hsb.pack(fill="x")
            ttk.Label(lf, text=hint, foreground="gray").pack(
                anchor="w", padx=4, pady=(0, 2))
            txt.insert("1.0", content)

            # Mousewheel: scroll text if it has overflow, otherwise propagate to canvas
            def _txt_mousewheel(event, t=txt):
                # Check if text has more content than visible
                if t.yview() != (0.0, 1.0):
                    t.yview_scroll(_wheel_scroll_units(event), "units")
                    return "break"
            _bind_scroll(txt, _txt_mousewheel)

            return txt

        # Global patterns
        gp_lines = []
        for p in cc.get("global_patterns", []):
            gp_lines.append(f"{p.get('label', '')}: {p['pattern']}")
        self._censor_gp_text = _make_text_widget(
            right_inner, "Global Patterns (all systems)",
            "Format: label: regex (one per line)",
            "\n".join(gp_lines), height=12)

        # Global strings
        gs_lines = cc.get("global_strings", [])
        self._censor_gs_text = _make_text_widget(
            right_inner, "Global Strings (all systems)",
            "One literal string per line",
            "\n".join(gs_lines), height=4)

        # System patterns
        sp_lines = []
        for sys_name, patterns in sorted(cc.get("system_patterns", {}).items()):
            for p in patterns:
                sp_lines.append(f"{sys_name} | {p.get('label', '')}: {p['pattern']}")
        self._censor_sp_text = _make_text_widget(
            right_inner, "System Patterns (per-system)",
            "Format: system | label: regex (one per line)",
            "\n".join(sp_lines), height=14)

        # System strings
        ss_lines = []
        for sys_name, strings in sorted(cc.get("system_strings", {}).items()):
            for s in strings:
                ss_lines.append(f"{sys_name} | {s}")
        self._censor_ss_text = _make_text_widget(
            right_inner, "System Strings (per-system)",
            "Format: system | literal_string (one per line)",
            "\n".join(ss_lines), height=6)

        panes.add(left, weight=1)
        panes.add(right, weight=2)

    def _browse_censor_folder(self):
        path = filedialog.askdirectory(
            title="Select evidence folder",
            initialdir=str(SCRIPT_DIR / "evidence"),
        )
        if path:
            self.censor_folder_var.set(path)

    def _run_censor_dry(self):
        self._do_run_censor(dry_run=True)

    def _run_censor(self):
        self._do_run_censor(dry_run=False)

    def _do_run_censor(self, dry_run: bool = False):
        folder = self.censor_folder_var.get().strip()
        if not folder:
            messagebox.showwarning("Censor", "No folder selected.")
            return
        p = Path(folder)
        if not p.is_dir():
            messagebox.showwarning("Censor", f"Folder not found:\n{folder}")
            return

        source = self.censor_source_var.get()
        cmd = _censor_cmd([folder, "--source", source])
        if self.censor_skip_existing_var.get():
            cmd.append("--skip-existing")
        if dry_run:
            cmd.append("--dry-run")
        self._run_in_log(cmd, "Censor (dry run)" if dry_run else "Censor")

    def _manual_censor(self):
        """Open the image picker → manual censor editor."""
        folder = self.censor_folder_var.get().strip()
        if not folder:
            messagebox.showwarning("Manual Censor", "No folder selected.")
            return
        evidence_dir = Path(folder)
        if not evidence_dir.is_dir():
            messagebox.showwarning("Manual Censor", f"Folder not found:\n{folder}")
            return
        source = self.censor_source_var.get()
        from censor_manual import ImagePickerDialog, ManualCensorEditor, resolve_source_dir

        source_dir = resolve_source_dir(evidence_dir, source)
        if not source_dir.is_dir():
            messagebox.showwarning("Manual Censor",
                                   f"Source folder not found:\n{source_dir}")
            return

        picker = ImagePickerDialog(self, source_dir)
        if not picker.selected:
            return
        ManualCensorEditor(self, picker.selected, source_dir,
                           output_dir=evidence_dir / "censored",
                           log_callback=self._log_append)

    def _replay_recipes(self):
        """Re-apply saved manual censor recipes to the selected folder."""
        folder = self.censor_folder_var.get().strip()
        if not folder:
            messagebox.showwarning("Replay", "No folder selected.")
            return
        evidence_dir = Path(folder)
        if not evidence_dir.is_dir():
            messagebox.showwarning("Replay", f"Folder not found:\n{folder}")
            return
        source = self.censor_source_var.get()

        from censor_manual import replay_recipes
        import io
        from contextlib import redirect_stdout
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        buf = io.StringIO()
        with redirect_stdout(buf):
            count = replay_recipes(evidence_dir, source)
        output = buf.getvalue()
        self._log_append(f"\n{'=' * 50}\n  [Replay Manual Recipes] Started at {now}\n{'=' * 50}\n")
        self._log_append(output)
        self.notebook.select(self.log_tab)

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
        imported_systems: set[str] = set()
        for har_file in har_files:
            result = detect_system_from_har(str(har_file), self.systems)
            if result is None:
                self._log_append(
                    f"  [SKIP]  {har_file.name} — no matching system found.\n"
                    f"          ⚠ This can happen if the HAR was captured after the page "
                    f"loaded (only sub-resources recorded).\n"
                    f"          → Re-export: open DevTools Network tab, RELOAD the page, "
                    f"then right-click → 'Save all as HAR'.\n"
                )
                continue
            if isinstance(result, list):
                # Ambiguous — check if all candidates share the same session_file
                session_files = {self.systems[s].get("session_file") for s in result}
                session_files.discard(None)
                if len(session_files) == 1:
                    # All matched systems share a session file — import to that path
                    system = result[0]
                else:
                    # Genuinely ambiguous — ask user to pick
                    system = self._ask_har_system(har_file.name, result)
                    if not system:
                        self._log_append(f"  [SKIP]  {har_file.name} — skipped (ambiguous)\n")
                        continue
            else:
                system = result
            try:
                from capture import evidence_urls
                ev_urls = evidence_urls(self.systems.get(system, {}))
                # Use existing session_file path if configured, otherwise auto-generate
                existing_path = self.systems[system].get("session_file")
                if existing_path:
                    out_dir = str((SCRIPT_DIR / existing_path).parent)
                    out_name = Path(existing_path).stem.removesuffix(".har")
                else:
                    out_dir = str(SCRIPT_DIR / "sessions")
                    out_name = system
                buf = io.StringIO()
                with redirect_stdout(buf):
                    import_cookies_to_session(
                        str(har_file), out_name, out_dir,
                        evidence_urls=ev_urls)
                self._log_append(buf.getvalue())
                # Update config — set session_file for all systems sharing this path
                rel_path = existing_path or str(Path("sessions") / f"{system}.har.json")
                matched_systems = result if isinstance(result, list) else [system]
                for sys_name in matched_systems:
                    if sys_name in self.systems:
                        self.systems[sys_name]["session_file"] = rel_path
                        self.systems[sys_name].pop("session_disabled", None)
                        imported_systems.add(sys_name)
                imported += 1
            except Exception as e:
                self._log_append(f"  [FAIL]  {har_file.name} → {system} — {e}\n")

        # Save config with all updated session_file entries
        self.cfg["systems"] = self.systems
        save_config(self.config_path, self.cfg)
        has_failures = imported < len(har_files)
        self._refresh_session_status()
        for sys_name in imported_systems:
            if sys_name in self.session_vars:
                self.session_vars[sys_name].set(True)
        self._update_workflow_guidance()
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
                    try:
                        old_path.rename(new_path)
                    except OSError:
                        continue
                    sys_cfg["session_file"] = str(Path("sessions") / f"{sys_name}.har.json")
                    changed = True
        if changed:
            save_config(self.config_path, self.cfg)

    def _auto_import_har(
        self,
        settle_attempt: int = 0,
        previous_stats: dict[str, tuple[int, int]] | None = None,
    ):
        """Auto-import stable HAR files that are newer than existing sessions."""
        from capture import detect_system_from_har, import_cookies_to_session
        import io
        from contextlib import redirect_stdout

        folder = Path(self.har_folder_var.get())
        if not folder.is_dir():
            return

        har_files = list(folder.glob("*.har"))
        if not har_files:
            return

        current_stats = {
            str(path): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in har_files
        }
        if previous_stats is None:
            self.after(
                1000,
                lambda stats=current_stats: self._auto_import_har(0, stats),
            )
            return

        sessions_dir = SCRIPT_DIR / "sessions"
        to_import = []
        unstable_found = False
        for har_file in har_files:
            if previous_stats.get(str(har_file)) != current_stats[str(har_file)]:
                unstable_found = True
                continue
            result = detect_system_from_har(str(har_file), self.systems)
            if result is None or isinstance(result, list):
                continue  # Skip unmatched and ambiguous files on auto-import
            session_path = sessions_dir / f"{result}.har.json"
            # Import if missing, newer, or created before source paths were tracked.
            if session_path.exists() and har_file.stat().st_mtime <= session_path.stat().st_mtime:
                try:
                    session_data = json.loads(session_path.read_text(encoding="utf-8"))
                    if session_data.get("source_har_path"):
                        continue
                except (OSError, json.JSONDecodeError):
                    pass
            to_import.append((har_file, result))

        if unstable_found and settle_attempt < 3:
            self.after(
                1000,
                lambda stats=current_stats: self._auto_import_har(
                    settle_attempt + 1, stats),
            )

        if not to_import:
            return

        self._log_append(f"\n{'=' * 50}\n  Auto-importing {len(to_import)} newer HAR file(s)…\n{'=' * 50}\n")
        imported = 0
        for har_file, system in to_import:
            try:
                from capture import evidence_urls
                ev_urls = evidence_urls(self.systems.get(system, {}))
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
                        self.systems[system].pop("session_disabled", None)
                imported += 1
            except Exception as e:
                self._log_append(f"  [FAIL]  {har_file.name} → {system} — {e}\n")

        if imported:
            self.cfg["systems"] = self.systems
            save_config(self.config_path, self.cfg)
            self._refresh_session_status()
        self._log_append(f"\n  Auto-import done — {imported} session(s) updated.\n")
        if imported:
            self._clear_expired_sessions(confirm=False)

    def _reconcile_har_sessions(self):
        """Delete HAR sessions whose source exports no longer exist."""
        from capture import detect_system_from_har

        har_folder = Path(self.har_folder_var.get())
        har_files = list(har_folder.glob("*.har")) if har_folder.is_dir() else []
        systems_with_har: set[str] = set()
        for har_file in har_files:
            try:
                result = detect_system_from_har(str(har_file), self.systems)
            except Exception:
                continue
            if isinstance(result, str):
                systems_with_har.add(result)
            elif isinstance(result, list):
                systems_with_har.update(result)

        removed = []
        sessions_dir = SCRIPT_DIR / "sessions"
        for sys_name, sys_cfg in self.systems.items():
            candidates = {sessions_dir / f"{sys_name}.har.json"}
            configured = sys_cfg.get("session_file", "")
            if configured.endswith(".har.json"):
                configured_path = Path(configured)
                candidates.add(
                    configured_path if configured_path.is_absolute()
                    else SCRIPT_DIR / configured_path
                )
            for session_path in candidates:
                if not session_path.exists():
                    continue
                source_exists = False
                try:
                    session_data = json.loads(session_path.read_text(encoding="utf-8"))
                    source = session_data.get("source_har_path")
                    source_exists = bool(source and Path(source).exists())
                except (OSError, json.JSONDecodeError):
                    pass
                if source_exists or sys_name in systems_with_har:
                    continue
                try:
                    session_path.unlink()
                except OSError as exc:
                    self._log_append(f"  Could not delete {session_path.name}: {exc.strerror or exc}\n")
                    continue
                removed.append(sys_name)

        if removed:
            self._log_append(
                "  Cleared HAR sessions with missing source files: "
                + ", ".join(sorted(set(removed))) + "\n"
            )
            self._refresh_session_status()

    def _systems_with_session(self, include_disabled: bool = False) -> list[str]:
        """Return list of system names that have a valid and enabled session file."""
        result: list[str] = []
        for sys_name, sys_cfg in self.systems.items():
            if sys_cfg.get("session_disabled") and not include_disabled:
                continue

            candidates: list[Path] = []
            configured = sys_cfg.get("session_file", "")
            if configured:
                configured_path = Path(configured)
                if not configured_path.is_absolute():
                    configured_path = SCRIPT_DIR / configured_path
                candidates.append(configured_path)
            candidates.extend([
                SCRIPT_DIR / "sessions" / f"{sys_name}.har.json",
                SCRIPT_DIR / "sessions" / f"{sys_name}.login.json",
            ])

            session_path = next((path for path in candidates if path.exists()), None)
            if session_path is None:
                continue

            expiry_mins = sys_cfg.get("session_expiry_minutes")
            from capture import session_expired
            if session_expired(session_path, expiry_mins, sys_cfg.get("session_expiry_cookie")):
                continue
            result.append(sys_name)
        return result

    def _select_with_session(self):
        """Select only systems that have an enabled session file."""
        self._select_capture_systems(set(self._systems_with_session()))

    def _select_capture_systems(self, selected: set[str]):
        """Select exactly the supplied systems and their evidence in Capture."""
        for sys_name, svar in self.system_vars.items():
            svar.set(sys_name in selected)
        for sys_name, evars in self.evidence_vars.items():
            for evar in evars.values():
                evar.set(sys_name in selected)

    def _login_method_systems(self, method: str | None = None) -> list[str]:
        """Interactive systems using *method* ("interactive" or "isolated"), or either when None."""
        methods = (method,) if method else INTERACTIVE_METHODS
        return [
            name for name, config in self.systems.items()
            if config.get("session_hint") in methods and config.get("login_url")
        ]

    def _select_method_systems(self, method: str):
        """Add every system using *method* to the Sessions selection."""
        for name in self._login_method_systems(method):
            if name in self.session_vars:
                self.session_vars[name].set(True)
        self._update_workflow_guidance()

    def _login_save_selected(self):
        """Interactively log in only the systems checked in Sessions."""
        selected = [
            name for name, var in self.session_vars.items() if var.get()
        ]
        login_systems = [
            name for name in selected if self.systems[name].get("login_url")
        ]
        if not login_systems:
            messagebox.showwarning(
                "Login & Save", "Select at least one system with a login URL."
            )
            return

        self._login_save_systems(login_systems)

    def _login_save_systems(self, login_systems: list[str]):
        """Run the interactive login and session-save flow for supplied systems."""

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
            for system_name in login_systems:
                if system_name in self.session_vars:
                    self.session_vars[system_name].set(True)
            self._select_capture_systems(set(login_systems))
            self._capture_selection_custom = True
            self._update_workflow_guidance()
            self._log_config_change(f"Sessions saved for: {', '.join(login_systems)}")

        self._run_in_log(cmd, "Login & Save Session", on_complete=on_done)

    def _on_session_toggle(self, sys_name: str):
        """Called when a session checkbox is toggled (selection only; the session stays usable)."""
        self._update_workflow_guidance()

    def _check_all_sessions(self):
        """Tick every system that has any session file."""
        sessions_dir = SCRIPT_DIR / "sessions"
        for sys_name, var in self.session_vars.items():
            has_any = ((sessions_dir / f"{sys_name}.har.json").exists()
                       or (sessions_dir / f"{sys_name}.login.json").exists())
            if has_any:
                var.set(True)
        self._update_workflow_guidance()

    def _uncheck_all_sessions(self):
        """Untick all systems."""
        for var in self.session_vars.values():
            var.set(False)
        self._update_workflow_guidance()

    def _check_valid_sessions(self):
        """Check exactly the systems that have a valid (unexpired) session."""
        valid = set(self._systems_with_session(include_disabled=True))
        for sys_name, var in self.session_vars.items():
            var.set(sys_name in valid)
            if sys_name in valid:
                self.systems[sys_name].pop("session_disabled", None)
        if not valid:
            messagebox.showinfo("Check All with Valid Session", "No systems have a valid session.")
        self._update_workflow_guidance()

    def _clear_selected_sessions(self):
        """Delete session files for checked systems in the session tab."""
        selected = [s for s, v in self.session_vars.items() if v.get()]
        if not selected:
            messagebox.showinfo("Clear Selected Sessions", "No systems selected.")
            return
        if not messagebox.askyesno("Clear Selected Sessions",
                f"Delete session files for {len(selected)} selected system(s)?\n\n"
                + "\n".join(f"  • {s}" for s in selected)
                + "\n\nYou will need to re-import or log in again."):
            return
        sessions_dir = SCRIPT_DIR / "sessions"
        cleared = []
        for sys_name in selected:
            removed_any = False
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
            messagebox.showinfo("Clear Selected Sessions", "No sessions to clear for selected systems.")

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

    def _expired_session_files(self) -> dict[str, list[Path]]:
        """Return expired session files per system."""
        from capture import session_expired
        sessions_dir = SCRIPT_DIR / "sessions"
        expired: dict[str, list[Path]] = {}
        for sys_name, sys_cfg in self.systems.items():
            candidates = {
                sessions_dir / f"{sys_name}.har.json",
                sessions_dir / f"{sys_name}.login.json",
            }
            configured = sys_cfg.get("session_file")
            if configured:
                configured_path = Path(configured)
                candidates.add(
                    configured_path if configured_path.is_absolute()
                    else SCRIPT_DIR / configured_path
                )
            expiry = sys_cfg.get("session_expiry_minutes")
            expiry_cookie = sys_cfg.get("session_expiry_cookie")
            paths = sorted(
                path for path in candidates
                if path.exists() and session_expired(path, expiry, expiry_cookie)
            )
            if paths:
                expired[sys_name] = paths
        return expired

    def _clear_expired_sessions(self, confirm: bool = True) -> list[str]:
        """Delete expired session files and the HAR exports they came from."""
        expired = self._expired_session_files()
        if not expired:
            if confirm:
                messagebox.showinfo("Clear Expired Sessions", "No expired sessions found.")
            return []

        def source_har(path: Path) -> Path | None:
            try:
                source = json.loads(path.read_text(encoding="utf-8")).get("source_har_path")
            except (OSError, json.JSONDecodeError):
                return None
            return Path(source) if source else None

        expired_paths = {p for paths in expired.values() for p in paths}
        # Keep a HAR if a still-valid session was imported from it.
        in_use = {
            source for path in (SCRIPT_DIR / "sessions").glob("*.json")
            if path not in expired_paths and (source := source_har(path))
        }
        # Only HARs inside the HAR import folder; never files imported from elsewhere.
        har_folder = Path(self.har_folder_var.get()).resolve()
        hars = {
            source for path in expired_paths
            if (source := source_har(path)) and source.exists() and source not in in_use
            and source.resolve().is_relative_to(har_folder)
        }

        if confirm and not messagebox.askyesno(
            "Clear Expired Sessions",
            "Delete expired sessions for:\n\n"
            + "\n".join(f"  • {s}" for s in sorted(expired))
            + ("\n\nThis also deletes their HAR export(s):\n\n"
               + "\n".join(f"  • {h.name}" for h in sorted(hars)) if hars else "")
            + "\n\nYou will need to re-import or log in again for these systems.",
        ):
            return []

        failed = []
        for path in expired_paths | hars:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                failed.append(f"{path.name} ({exc.strerror or exc})")
        hars = {h for h in hars if not h.exists()}

        sessions_dir = SCRIPT_DIR / "sessions"
        for sys_name in expired:
            sys_cfg = self.systems[sys_name]
            configured = sys_cfg.get("session_file")
            if configured and (SCRIPT_DIR / configured).exists():
                continue
            remaining = next(
                (f"{sys_name}{suffix}" for suffix in (".login.json", ".har.json")
                 if (sessions_dir / f"{sys_name}{suffix}").exists()),
                None,
            )
            if remaining:
                sys_cfg["session_file"] = str(Path("sessions") / remaining)
            else:
                sys_cfg.pop("session_file", None)
                sys_cfg.pop("session_disabled", None)

        self.cfg["systems"] = self.systems
        save_config(self.config_path, self.cfg)
        self._refresh_session_status()
        cleared = sorted(expired)
        har_note = f" and {len(hars)} HAR export(s)" if hars else ""
        self._log_config_change(
            f"Removed expired sessions{har_note} for: {', '.join(cleared)}"
        )
        if failed:
            self._log_append("  Could not delete: " + ", ".join(failed) + "\n")
        return cleared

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
        """Rebuild session rows with read-only method, expiry, and status."""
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

            # Also check if session_file points to a shared/non-standard path
            configured_session = self.systems[sys_name].get("session_file", "")
            configured_path = None
            if configured_session and not has_har and not has_login:
                configured_path = SCRIPT_DIR / configured_session
                if configured_path.exists():
                    has_har = True
                    har_path = configured_path

            is_disabled = self.systems[sys_name].get("session_disabled", False)
            current_file = self.systems[sys_name].get("session_file", "")

            row = ttk.Frame(self.session_frame)
            row.pack(anchor="w", fill="x", padx=4, pady=2)
            row.columnconfigure(0, minsize=155)
            row.columnconfigure(1, minsize=175)
            row.columnconfigure(2, minsize=95)
            row.columnconfigure(3, weight=1)

            # Start with no systems selected for login or session actions.
            var = tk.BooleanVar(value=False)
            var.trace_add("write", lambda *_: self._update_workflow_guidance())
            cb = ttk.Checkbutton(
                row, text=sys_name, variable=var,
                command=lambda s=sys_name: self._on_session_toggle(s),
            )
            self.session_vars[sys_name] = var
            cb.grid(row=0, column=0, sticky="w", padx=(0, 4))

            current_method = self.systems[sys_name].get("session_hint", "any")
            ttk.Label(row, text=SESSION_METHOD_LABELS.get(current_method, current_method.upper())).grid(
                row=0, column=1, sticky="w", padx=(4, 4))

            # Expiry column: Auto when a detected expiry is in effect, else the configured value
            current_mins = self.systems[sys_name].get("session_expiry_minutes", None)
            current_label = (
                EXPIRY_MINUTES_TO_LABEL.get(current_mins, f"{current_mins} min")
                if current_mins else "Auto"
            )
            if has_login and (current_file.endswith(".login.json") or not has_har):
                active_path = login_path
            else:
                active_path = har_path if has_har else None
            if active_path is not None and current_mins:
                from capture import session_expiry, CONFIGURED_EXPIRY_SOURCE
                _, source = session_expiry(
                    active_path, current_mins, self.systems[sys_name].get("session_expiry_cookie"))
                if source != CONFIGURED_EXPIRY_SOURCE:
                    current_label = "Auto"
            ttk.Label(row, text=current_label).grid(
                row=0, column=2, sticky="w", padx=4)

            # Session status info
            status_frame = ttk.Frame(row)
            status_frame.grid(row=0, column=3, sticky="w", padx=(4, 0))

            if not has_har and not has_login:
                ttk.Label(status_frame, text="(no session)",
                          foreground="gray").pack(side="left")
            elif has_har and has_login:
                # Both exist — radio buttons to pick active source
                source_var = tk.StringVar(
                    value="har" if current_file.endswith(".har.json") else "login")

                def _on_source_change(s=sys_name, sv=source_var):
                    chosen = sv.get()
                    rel = str(Path("sessions") / f"{s}.{'har' if chosen == 'har' else 'login'}.json")
                    self.systems[s]["session_file"] = rel
                    self.systems[s].pop("session_disabled", None)
                    self.session_vars[s].set(True)
                    save_config(self.config_path, self.cfg)
                    self._log_config_change(f"Session source for '{s}' → {chosen.upper()}")

                for source, path in [("har", har_path), ("login", login_path)]:
                    _date, detail, _color, _short = self._session_age(path, sys_name)
                    label = f"{'HAR' if source == 'har' else 'Login'} — {detail}"
                    ttk.Radiobutton(
                        status_frame, text=label, variable=source_var, value=source,
                        command=_on_source_change,
                    ).pack(side="left", padx=(0, 8))
            else:
                # Only one source — show date inline
                source_path = har_path if has_har else login_path
                _date, detail, age_color, _short = self._session_age(source_path, sys_name)
                color = age_color if not is_disabled else "gray"
                ttk.Label(status_frame, text=detail,
                          foreground=color).pack(side="left")

                # Ensure session_file points to the right file
                if configured_path is not None and source_path == configured_path:
                    expected = configured_session
                else:
                    expected = str(Path("sessions") / source_path.name)
                if self.systems[sys_name].get("session_file") != expected:
                    self.systems[sys_name]["session_file"] = expected
                    save_config(self.config_path, self.cfg)

        self._update_session_summary()
        if not self._capture_selection_custom:
            self._select_with_session()
        self._update_workflow_guidance()

    def _session_age(self, path: Path, sys_name: str | None = None) -> tuple[str, str, str, str]:
        """Return (obtained, detail, color, short) for a session file.

        Uses the detected expiry (Bearer token or login cookie) or the configured
        fallback. Without any known expiry, color is age-based: green ≤3d,
        orange 4-7d, red >7d.
        """
        from capture import session_created_at, session_expiry

        sys_cfg = self.systems.get(sys_name or path.name.split(".")[0], {})
        created = session_created_at(path)
        created_dt = datetime.fromtimestamp(created)
        date_str = created_dt.strftime("%d %b %H:%M")
        age_str = _relative_day_label(created_dt)

        expires_at, source = session_expiry(
            path, sys_cfg.get("session_expiry_minutes"), sys_cfg.get("session_expiry_cookie"))
        if expires_at is None:
            age_days = (time.time() - created) / 86400
            color = "green" if age_days <= 3 else "#cc6600" if age_days <= 7 else "red"
            return date_str, "expiry unknown", color, age_str

        expires_label = datetime.fromtimestamp(expires_at).strftime("%d %b %H:%M")
        remaining = expires_at - time.time()
        if remaining <= 0:
            return (date_str, f"EXPIRED {expires_label}",
                    "red", "EXPIRED")
        left = _format_duration(remaining)
        lifetime = max(expires_at - created, 1)
        color = "#cc6600" if remaining < lifetime * 0.25 else "green"
        return (date_str, f"expires {expires_label} (in {left})",
                color, f"{left} left")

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
                from capture import evidence_urls
                for url in evidence_urls(sys_cfg):
                    try:
                        host = urlparse(url).hostname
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
            "How to export HAR from your browser\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "Export a HAR file from your browser's DevTools and\n"
            "import it. The tool auto-detects which system each\n"
            "HAR belongs to by matching domains.\n\n"
            "CHROME / EDGE:\n"
            "  1. Open the site and log in.\n"
            "  2. Open DevTools (F12) → Settings (gear icon ⚙\n"
            "     in the top-right of the DevTools bar).\n"
            "  3. In the Settings page, find the 'Network'\n"
            "     section and check 'Allow to generate HAR\n"
            "     with sensitive data'. Close Settings (X in\n"
            "     the top-right).\n"
            "  4. Back in the main DevTools panel, click the\n"
            "     'Network' tab in the top tab bar (next to\n"
            "     Elements, Console, Sources…). This is a\n"
            "     different place from the Settings section in\n"
            "     step 3. Then reload the page (F5 / Cmd+R).\n"
            "  5. Click the download button (↓) and select\n"
            "     'Export HAR (with sensitive data)'.\n"
            "  6. Save to the HAR folder shown in the panel.\n\n"
            "  ⚠ Without step 3, Chrome strips all cookies from\n"
            "    the export and the session won't work.\n\n"
            "FIREFOX:\n"
            "  1. Open the site and log in.\n"
            "  2. Open DevTools (F12) → Network tab.\n"
            "  3. Reload the page to capture requests.\n"
            "  4. Click the gear icon (⚙) in the Network toolbar.\n"
            "  5. Select 'Save All As HAR'.\n"
            "  6. Save to the HAR folder shown in the panel.\n\n"
            "After exporting, click 'Import All' in this panel.\n\n"
            "TIPS:\n"
            "  • Export while you are logged in to the site.\n"
            "  • Cookies expire — re-export if sessions stop working.\n"
            "  • SharePoint & GitLab often require MFA; importing\n"
            "    cookies lets you skip re-authenticating each run."
        )
        _show_text_dialog(self, "How to Export HAR", help_text)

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

        if self.censor_during_capture_var.get():
            cmd.append("--censor")

        if self.headed_var.get():
            cmd.append("--headed")

        # Proxy from Run Settings in Configuration tab
        if self.gui_cfg.get("proxy_enabled") and self.gui_cfg.get("proxy"):
            cmd += ["--proxy", self.gui_cfg["proxy"]]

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
        # Show non-default options
        opts = []
        if self.headed_var.get():
            opts.append("Show browser (not headless)")
        if self.gui_cfg.get("proxy_enabled") and self.gui_cfg.get("proxy"):
            opts.append(f"Proxy: {self.gui_cfg['proxy']}")
        if self.censor_during_capture_var.get():
            opts.append("Censor during capture")
        if self.no_overwrite_var.get():
            opts.append("Skip existing files")
        if opts:
            msg += "\n\n⚙ Options:\n" + "\n".join(f"  ▸ {o}" for o in opts)
        if not messagebox.askyesno(label, msg):
            return

        self._last_evidence_dir = self._current_output_dir()
        self._run_in_log(cmd, label, timestamp_after=self.timestamp_var.get(),
                         timestamp_in_place=self.timestamped_only_var.get())

    def _sync_timestamp_options(self, *_args):
        """Keeping only timestamped images implies timestamping after capture."""
        only = self.timestamped_only_var.get()
        if only:
            self.timestamp_var.set(True)
        self._timestamp_cb.configure(state="disabled" if only else "normal")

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

    def _run_in_log(self, cmd: list[str], title: str, *, timestamp_after=False,
                    timestamp_in_place=False, on_complete=None):
        # Separator between runs (don't clear previous output)
        self._log_append(f"\n{'═' * 60}\n")
        # Switch to the Log tab so the user sees the output
        self.notebook.select(self.log_tab)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._log_append(f"[{title}] Started at {now}\n")
        self._log_append(f"[{title}] $ {' '.join(cmd)}\n\n")
        output_dir = None
        if timestamp_after:
            output_dir = self.output_var.get()
            if self.date_folder_var.get():
                output_dir = str(Path(output_dir) / datetime.now().strftime("%Y-%m-%d"))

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
                self._ui_queue.put((self._set_continue_btn, (True,)))
                for line in proc.stdout:
                    self._log_append(line)
                proc.wait()
                self._running_proc = None
                self._ui_queue.put((self._set_continue_btn, (False,)))
                self._log_append(f"\n{'─' * 50}\nProcess exited with code {proc.returncode}\n")

                if timestamp_after and proc.returncode == 2:
                    self._log_append(
                        "Some evidence failed — timestamping the successful captures.\n")
                if timestamp_after and proc.returncode in (0, 2):
                    ts_cmd = _timestamp_cmd([output_dir] + (["--in-place"] if timestamp_in_place else []))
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
                    self._ui_queue.put((on_complete, ()))

            except Exception as e:
                self._log_append(f"\nError: {e}\n")
            finally:
                self._running_proc = None
                self._ui_queue.put((self._set_continue_btn, (False,)))

        threading.Thread(target=run_thread, daemon=True).start()

    # ── Configuration Tab ────────────────────────────────────────────────

    def _build_config_tab(self):
        frame = self.config_tab

        # Orientation toggle persisted in gui config
        self._config_orient = self.gui_cfg.get("config_layout", "horizontal")

        # Container that holds the PanedWindow (so we can swap it)
        self._config_pane_container = ttk.Frame(frame)
        self._config_pane_container.pack(fill="both", expand=True, padx=8, pady=(8, 0))

        # ---- Left/Top: tree view of systems / evidence ----
        self._config_left = left = ttk.Frame()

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
        thsb = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=tsb.set, xscrollcommand=thsb.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        tsb.grid(row=0, column=1, sticky="ns")
        thsb.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_click)
        self._populate_tree()

        # Tree action buttons
        tree_btns = ttk.Frame(left)
        tree_btns.pack(fill="x", pady=4)
        ttk.Button(tree_btns, text="Add System…", command=self._add_system).pack(side="left", padx=2)
        ttk.Button(tree_btns, text="Add Evidence…", command=self._add_evidence).pack(side="left", padx=2)
        ttk.Button(tree_btns, text="Duplicate Evidence", command=self._duplicate_selected_evidence).pack(side="left", padx=2)
        ttk.Button(tree_btns, text="Delete Selected", command=self._delete_selected).pack(side="left", padx=2)
        ttk.Button(tree_btns, text="Reload Config", command=self._reload_config).pack(side="right", padx=2)
        ttk.Button(tree_btns, text="Save Config", command=self._save_config).pack(side="right", padx=2)

        # ---- Right/Bottom: detail editor (scrollable) ----
        self._config_right = right = ttk.Frame()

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
        # Stretch inner frame to canvas width, but never shrink below its natural size
        def _sync_detail_width(event):
            frame_w = self.detail_frame.winfo_reqwidth()
            detail_canvas.itemconfigure(self._detail_canvas_win, width=max(event.width, frame_w))
        detail_canvas.bind("<Configure>", _sync_detail_width)

        detail_canvas.grid(row=0, column=0, sticky="nsew")
        detail_vsb.grid(row=0, column=1, sticky="ns")
        detail_hsb.grid(row=1, column=0, sticky="ew")
        detail_container.rowconfigure(0, weight=1)
        detail_container.columnconfigure(0, weight=1)

        # Mousewheel for detail panel
        def _detail_mousewheel(event):
            detail_canvas.yview_scroll(_wheel_scroll_units(event), "units")
        detail_canvas.bind("<Enter>", lambda e: _bind_scroll(detail_canvas, _detail_mousewheel, all_widgets=True))
        detail_canvas.bind("<Leave>", lambda e: _unbind_all_scroll(detail_canvas))

        # Placeholder
        self._show_detail_placeholder()

        # ---- Layout toggle button ----
        bottom_bar = ttk.Frame(frame)
        bottom_bar.pack(fill="x", padx=8, pady=(0, 8))
        self._config_layout_btn = ttk.Button(
            bottom_bar, text="", command=self._toggle_config_layout)
        self._config_layout_btn.pack(side="right", padx=2)

        # Build initial pane layout
        self._build_config_pane()

    def _build_config_pane(self):
        """Create (or recreate) the PanedWindow with the current orientation."""
        orient = self._config_orient
        container = self._config_pane_container

        # Destroy old pane if it exists
        if hasattr(self, "_config_panes"):
            self._config_panes.destroy()

        panes = ttk.PanedWindow(container, orient=orient)
        panes.pack(fill="both", expand=True)
        self._config_panes = panes

        left = self._config_left
        right = self._config_right

        panes.add(left, weight=1)
        panes.add(right, weight=2)

        # Update button label
        if orient == "horizontal":
            self._config_layout_btn.configure(text="⬍  Stack vertically")
        else:
            self._config_layout_btn.configure(text="⬌  Side by side")

    def _toggle_config_layout(self):
        """Swap the Configuration tab between side-by-side and stacked layout."""
        if self._config_orient == "horizontal":
            self._config_orient = "vertical"
        else:
            self._config_orient = "horizontal"
        # Persist
        self.gui_cfg["config_layout"] = self._config_orient
        self.cfg["gui"] = self.gui_cfg
        save_config(self.config_path, self.cfg)
        self._build_config_pane()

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
        self._pending_evidence = None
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
        pending = self._pending_evidence
        if pending and item_id == pending["id"]:
            return
        if not self._resolve_unapplied_evidence(rebuild_on_discard=False):
            self.tree.selection_set(pending["id"])
            self.tree.see(pending["id"])
            return
        self._pending_evidence = None
        if item_id == "cfg:gui":
            self._show_gui_settings_detail()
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
            return
        # Don't manually toggle if the click was on the expand/collapse arrow
        # — the Treeview already handles that natively
        region = self.tree.identify_region(event.x, event.y)
        if region == "tree":
            return
        if item_id.startswith("sys:"):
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
        add_field("Expiry Cookie:", "session_expiry_cookie", "")

        ttk.Label(parent, text="Method:").grid(
            row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        method_var = tk.StringVar(value=SESSION_METHOD_LABELS.get(sys_cfg.get("session_hint", "any"), "ANY"))
        ttk.Combobox(
            parent, textvariable=method_var,
            values=list(SESSION_METHOD_LABELS.values()),
            state="readonly", width=24,
        ).grid(row=row, column=1, sticky="w", pady=2)
        row += 1
        ttk.Label(
            parent,
            text="Interactive: your Google Chrome; all Interactive systems share one profile, so one\n"
                 "sign-in (Okta, Microsoft or other) covers them and Microsoft device checks pass.\n"
                 "Interactive – Isolated: a separate built-in browser per system. Use it for several\n"
                 "accounts on the same site (e.g. the AWS accounts).",
            foreground="gray", font=("", 9), justify="left",
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=(0, 4))
        row += 1

        ttk.Label(parent, text="Expiry:").grid(
            row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        current_expiry = sys_cfg.get("session_expiry_minutes")
        expiry_var = tk.StringVar(
            value=EXPIRY_MINUTES_TO_LABEL.get(current_expiry, "")
            if current_expiry else ""
        )
        ttk.Combobox(
            parent, textvariable=expiry_var, values=EXPIRY_LABELS,
            state="readonly", width=12,
        ).grid(row=row, column=1, sticky="w", pady=2)
        row += 1
        ttk.Label(
            parent,
            text="Expiry is detected automatically from the Bearer token or login cookie when possible\n"
                 "(set Expiry Cookie to name the cookie). Set a fixed Expiry above when the site ends\n"
                 "sessions sooner (e.g. Microsoft sign-in policies) or nothing can be detected:\n"
                 "the earlier of the two is used.",
            foreground="gray", font=("", 9), justify="left",
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=(0, 4))
        row += 1

        # Disabled toggle
        disabled_var = tk.BooleanVar(value=bool(sys_cfg.get("disabled")))
        ttk.Checkbutton(parent, text="Disabled (hidden from Capture tab)",
                        variable=disabled_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(8, 0))
        row += 1
        capture_first_var = tk.BooleanVar(value=bool(sys_cfg.get("capture_first")))
        ttk.Checkbutton(parent, text="Capture first (short session: captured before other systems)",
                        variable=capture_first_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(4, 0))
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
            if capture_first_var.get():
                sys_cfg["capture_first"] = True
            else:
                sys_cfg.pop("capture_first", None)
            method = next((k for k, v in SESSION_METHOD_LABELS.items() if v == method_var.get()), "any")
            if method == "any":
                sys_cfg.pop("session_hint", None)
            else:
                sys_cfg["session_hint"] = method
            expiry_minutes = EXPIRY_LABEL_TO_MINUTES.get(expiry_var.get())
            if expiry_minutes:
                sys_cfg["session_expiry_minutes"] = expiry_minutes
            else:
                sys_cfg.pop("session_expiry_minutes", None)
            if method == "public":
                sys_cfg.pop("login_url", None)
                sys_cfg.pop("session_file", None)
                sys_cfg.pop("session_disabled", None)
                sys_cfg.pop("session_expiry_minutes", None)
                sys_cfg.pop("session_expiry_cookie", None)
            sys_cfg.pop("session_expiry_hours", None)
            self._populate_tree()
            self._populate_evidence_tree()
            self._refresh_session_status()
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

        # ── URL Type (static vs dynamic vs JQL) ─────────────────────
        available_templates = templates_for_system(sys_name)

        # Frames for static URL, variable URL, dynamic URL, and JQL fields
        url_static_frame = ttk.Frame(parent)
        url_variable_frame = ttk.Frame(parent)
        url_dynamic_frame = ttk.Frame(parent)
        url_jql_frame = ttk.Frame(parent)

        # Static URL field
        ttk.Label(url_static_frame, text="URL:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        url_var = tk.StringVar(value=str(item.get("url", "")))
        ttk.Entry(url_static_frame, textvariable=url_var, width=60).grid(row=0, column=1, sticky="ew", pady=2)
        url_static_frame.columnconfigure(1, weight=1)
        fields["url"] = url_var

        ttk.Label(url_variable_frame, text="URL Template:").grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        url_template_var = tk.StringVar(value=str(item.get("url_template", "")))
        ttk.Entry(url_variable_frame, textvariable=url_template_var, width=60).grid(
            row=0, column=1, sticky="ew", pady=2)
        ttk.Label(url_variable_frame, text="Variable Name:").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=2)
        url_variable_var = tk.StringVar(value=str(item.get("url_variable", "date")))
        ttk.Entry(url_variable_frame, textvariable=url_variable_var, width=20).grid(
            row=1, column=1, sticky="w", pady=2)
        ttk.Label(url_variable_frame, text="Values (one per line):").grid(
            row=2, column=0, sticky="nw", padx=(0, 8), pady=2)
        configured_values = item.get("url_values")
        if configured_values is None:
            configured_values = [item.get("url_date", "")]
        elif not isinstance(configured_values, list):
            configured_values = [configured_values]
        url_values_text = tk.Text(url_variable_frame, width=40, height=4)
        url_values_text.grid(row=2, column=1, sticky="ew", pady=2)
        url_values_text.insert("1.0", "\n".join(str(value) for value in configured_values))
        ttk.Label(
            url_variable_frame,
            text="Use {NAME} in the URL, file name, description or selectors; each value creates one capture",
            foreground="gray", font=("", 9),
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(0, 4))
        url_variable_frame.columnconfigure(1, weight=1)

        # Dynamic URL fields — built dynamically based on template fields
        dyn_field_vars: dict[str, tk.StringVar] = {}
        dyn_r = [0]

        def _rebuild_dynamic_fields(template_key: str):
            """Rebuild the dynamic URL field entries for the selected template."""
            for w in url_dynamic_frame.winfo_children():
                w.destroy()
            dyn_field_vars.clear()
            dyn_r[0] = 0
            tpl = available_templates.get(template_key, {}) if available_templates else {}
            for field_name in tpl.get("fields", []):
                label = _template_field_label(tpl, field_name) + ":"
                ttk.Label(url_dynamic_frame, text=label).grid(
                    row=dyn_r[0], column=0, sticky="w", padx=(0, 8), pady=2)
                var = tk.StringVar(value=str(
                    item.get(field_name, tpl.get("defaults", {}).get(field_name, ""))))
                _template_field_widget(url_dynamic_frame, tpl, field_name, var, 40).grid(
                    row=dyn_r[0], column=1, sticky="ew" if field_name not in tpl.get("field_choices", {}) else "w", pady=2)
                dyn_field_vars[field_name] = var
                fields[field_name] = var
                dyn_r[0] += 1
            if not tpl.get("fields"):
                ttk.Label(url_dynamic_frame, text="No extra fields needed — URL resolved automatically",
                          foreground="gray", font=("", 9)).grid(
                    row=dyn_r[0], column=0, columnspan=2, sticky="w", padx=(0, 8), pady=(0, 4))
            else:
                ttk.Label(url_dynamic_frame, text=tpl.get("hint", "URL resolved automatically at capture time"),
                          foreground="gray", font=("", 9), justify="left").grid(
                    row=dyn_r[0], column=0, columnspan=2, sticky="w", padx=(0, 8), pady=(0, 4))
            url_dynamic_frame.columnconfigure(1, weight=1)

        # Initialize with current template
        _rebuild_dynamic_fields(item.get("dynamic_url", ""))

        # JQL Search fields
        jql_var = tk.StringVar(value=str(item.get("dynamic_jql", "")))
        jql_count_var = tk.StringVar(value=str(item.get("count", "1")))
        ttk.Label(url_jql_frame, text="JQL:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        ttk.Entry(url_jql_frame, textvariable=jql_var, width=60).grid(row=0, column=1, sticky="ew", pady=2)
        ttk.Label(url_jql_frame, text="Count:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=2)
        ttk.Entry(url_jql_frame, textvariable=jql_count_var, width=8).grid(row=1, column=1, sticky="w", pady=2)
        ttk.Label(url_jql_frame, text="Placeholders for file name / description: {key}, {index}, {summary}",
                  foreground="gray", font=("", 9)).grid(
            row=2, column=0, columnspan=2, sticky="w", padx=(0, 8), pady=(0, 4))
        url_jql_frame.columnconfigure(1, weight=1)
        fields["_jql"] = jql_var
        fields["_jql_count"] = jql_count_var

        # Determine current URL type
        _JQL_LABEL = "JQL Search"
        _STATIC_VARIABLE_LABEL = "Static URL with variable"
        is_jql = bool(item.get("dynamic_jql"))
        is_static_variable = bool(item.get("url_template"))

        # JQL Search is Jira-only; keep it for an item that already uses it
        current_dynamic = item.get("dynamic_url", "")
        type_choices: dict[str, str] = {
            "Static URL": "",
            _STATIC_VARIABLE_LABEL: "__static_variable__",
        }
        if _is_jira_system(sys_name) or is_jql:
            type_choices[_JQL_LABEL] = "__jql__"
        for key, tpl in available_templates.items():
            type_choices[tpl["label"]] = key

        # Find current label
        current_label = "Static URL"
        if is_jql:
            current_label = _JQL_LABEL
        elif is_static_variable:
            current_label = _STATIC_VARIABLE_LABEL
        else:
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
            url_static_frame.grid_remove()
            url_variable_frame.grid_remove()
            url_dynamic_frame.grid_remove()
            url_jql_frame.grid_remove()
            if selected_key == "__jql__":
                url_jql_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
            elif selected_key == "__static_variable__":
                url_variable_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
            elif selected_key:
                _rebuild_dynamic_fields(selected_key)
                url_dynamic_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
            else:
                url_static_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")

        url_type_var.trace_add("write", on_url_type_change)

        # Initial state
        if is_jql:
            url_jql_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
        elif is_static_variable:
            url_variable_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
        elif current_dynamic:
            url_dynamic_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")
        else:
            url_static_frame.grid(row=url_row, column=0, columnspan=2, sticky="ew")

        add_field("File Name:", "file_name")
        add_field("Description:", "description")
        add_field("Control ID:", "control_id", "")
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
            "click_wait_for_selector", "click_timeout", "click_all", "click_all_pause",
            "expand_selector", "click_steps",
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
        add_field("Click Wait For Selector:", "click_wait_for_selector", "", parent_w=adv_frame, row_ref=adv_r)
        add_field("Click Timeout (s):", "click_timeout", "", width=8, parent_w=adv_frame, row_ref=adv_r)
        add_field("Click Pause (s):", "click_pause", "", width=8, parent_w=adv_frame, row_ref=adv_r)
        add_field("Click All Selector:", "click_all", "", parent_w=adv_frame, row_ref=adv_r)
        add_field("Click All Pause (s):", "click_all_pause", "", width=8, parent_w=adv_frame, row_ref=adv_r)
        add_field("Expand Selector:", "expand_selector", "", parent_w=adv_frame, row_ref=adv_r)
        if item.get("click_steps"):
            steps = "  →  ".join(
                f"{s.get('selector', '?')}{' (optional)' if s.get('optional') else ''}"
                for s in item["click_steps"]
            )
            ttk.Label(adv_frame, text="Click Steps:").grid(
                row=adv_r[0], column=0, sticky="nw", padx=(0, 8), pady=2)
            ttk.Label(adv_frame, text=f"{steps}\n(edit in config.yaml)", foreground="gray",
                      wraplength=520, justify="left").grid(
                row=adv_r[0], column=1, sticky="w", pady=2)
            adv_r[0] += 1
        adv_frame.columnconfigure(1, weight=1)

        # Show or hide based on initial state
        if has_advanced:
            adv_frame.grid(row=adv_row, column=0, columnspan=2, sticky="nsew")
        else:
            adv_frame.grid(row=adv_row, column=0, columnspan=2, sticky="nsew")
            adv_frame.grid_remove()

        parent.columnconfigure(1, weight=1)

        def save():
            file_name = fields["file_name"].get().strip()
            if not file_name:
                messagebox.showwarning("Evidence", "File Name is required.")
                return
            if self._evidence_filename_exists(sys_name, file_name, exclude_index=idx):
                messagebox.showwarning(
                    "Evidence",
                    f"File Name '{file_name}' is already used by another evidence item in {sys_name}.",
                )
                return

            # Determine if this is a dynamic or static URL
            dynamic_key = ""
            if "_url_type" in fields:
                selected_label = fields["_url_type"].get()
                for label, key in type_choices.items():
                    if label == selected_label:
                        dynamic_key = key
                        break

            if dynamic_key == "__jql__":
                # JQL Search — store dynamic_jql + count; clear url/dynamic_url
                jql_val = fields["_jql"].get().strip()
                count_val = fields["_jql_count"].get().strip()
                if jql_val:
                    item["dynamic_jql"] = jql_val
                item["count"] = int(count_val) if count_val.isdigit() else 1
                item.pop("url", None)
                item.pop("dynamic_url", None)
                # Remove any template field values
                if available_templates:
                    for tpl in available_templates.values():
                        for f in tpl.get("fields", []):
                            item.pop(f, None)
                item.pop("url_template", None)
                item.pop("url_date", None)
                item.pop("url_variable", None)
                item.pop("url_values", None)
            elif dynamic_key == "__static_variable__":
                template_value = url_template_var.get().strip()
                variable_value = url_variable_var.get().strip()
                values = _parse_url_values(url_values_text.get("1.0", "end"))
                from capture import STATIC_VARIABLE_TEXT_FIELDS
                text_values = {
                    key: fields[key].get().strip()
                    for key in STATIC_VARIABLE_TEXT_FIELDS if key in fields
                }
                try:
                    _validate_static_url_input(
                        template_value, variable_value, values, file_name, text_values,
                    )
                except ValueError as exc:
                    messagebox.showwarning(
                        "Evidence",
                        f"Invalid URL template variable: {exc}.",
                    )
                    return
                item["url_template"] = template_value
                item["url_variable"] = variable_value
                item["url_values"] = values
                item.pop("url_date", None)
                item.pop("url", None)
                item.pop("dynamic_url", None)
                item.pop("dynamic_jql", None)
                item.pop("count", None)
            elif dynamic_key:
                # Dynamic URL — store dynamic_url + template fields; clear url
                tpl = available_templates.get(dynamic_key, {})
                error = _template_field_error(
                    tpl, {f: v.get() for f, v in dyn_field_vars.items()})
                if error:
                    messagebox.showwarning("Evidence", error)
                    return
                item["dynamic_url"] = dynamic_key
                for field_name in tpl.get("fields", []):
                    if field_name in dyn_field_vars:
                        val = dyn_field_vars[field_name].get().strip()
                        if val:
                            item[field_name] = int(val) if val.isdigit() else val
                        else:
                            item.pop(field_name, None)
                # Drop leftovers from other templates (and JQL's count) not used by this one
                for other in available_templates.values():
                    for f in other.get("fields", []):
                        if f not in tpl.get("fields", []):
                            item.pop(f, None)
                if "count" not in tpl.get("fields", []):
                    item.pop("count", None)
                item.pop("url", None)
                item.pop("dynamic_jql", None)
                item.pop("url_template", None)
                item.pop("url_date", None)
                item.pop("url_variable", None)
                item.pop("url_values", None)
            else:
                # Static URL — store url; clear dynamic fields
                item.pop("dynamic_url", None)
                item.pop("dynamic_jql", None)
                item.pop("count", None)
                item.pop("url_template", None)
                item.pop("url_date", None)
                item.pop("url_variable", None)
                item.pop("url_values", None)
                # Remove any template field values
                if available_templates:
                    for tpl in available_templates.values():
                        for f in tpl.get("fields", []):
                            item.pop(f, None)

            for key, var in fields.items():
                if key in ("_url_type", "_jql", "_jql_count", "url") or key in dyn_field_vars:
                    continue  # Handled above
                val = var.get().strip()
                if not val or val == "None":
                    item.pop(key, None)
                elif key in ("delay", "page_timeout", "click_timeout", "click_pause", "click_all_pause"):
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

            # Reset before _populate_tree, whose reselect would otherwise prompt.
            pending["baseline"] = form_state()
            pending["name"] = item["file_name"]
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
        ttk.Button(
            btn_row, text="Duplicate Evidence",
            command=self._duplicate_selected_evidence,
        ).pack(side="left", padx=8)
        ttk.Button(btn_row, text="Test Capture This System", command=test_capture).pack(side="left", padx=8)

        def form_state():
            return (
                {key: var.get() for key, var in fields.items()},
                url_template_var.get(), url_variable_var.get(),
                url_values_text.get("1.0", "end-1c"),
                vp_w_var.get(), vp_h_var.get(),
            )

        pending = {
            "id": f"evi:{sys_name}:{idx}",
            "name": item["file_name"],
            "state": form_state,
            "baseline": form_state(),
            "apply": save,
            "discard": lambda: self._show_evidence_detail(sys_name, idx),
        }
        self._pending_evidence = pending

    def _evidence_has_unapplied_changes(self) -> bool:
        pending = self._pending_evidence
        if not pending:
            return False
        try:
            return pending["state"]() != pending["baseline"]
        except tk.TclError:
            return False

    def _resolve_unapplied_evidence(self, rebuild_on_discard: bool = True) -> bool:
        """Ask about unapplied evidence edits; return False to keep editing."""
        if not self._evidence_has_unapplied_changes():
            return True
        pending = self._pending_evidence
        answer = messagebox.askyesnocancel(
            "Unapplied Changes",
            f"Evidence '{pending['name']}' has changes that were not applied.\n\n"
            "Apply them now?\n\n"
            "Yes = apply, No = discard, Cancel = keep editing",
        )
        if answer is None:
            return False
        if answer:
            pending["apply"]()
            return not self._evidence_has_unapplied_changes()
        if rebuild_on_discard:
            pending["discard"]()
        else:
            self._pending_evidence = None
        return True

    # ---- Add / delete ----

    def _evidence_filename_exists(
        self, sys_name: str, file_name: str, exclude_index: int | None = None,
    ) -> bool:
        """Return whether a system already uses an evidence filename."""
        target = file_name.strip().casefold()
        return any(
            index != exclude_index
            and str(item.get("file_name", "")).strip().casefold() == target
            for index, item in enumerate(self.systems[sys_name].get("evidence", []))
        )

    def _duplicate_selected_evidence(self):
        """Duplicate the selected evidence with a unique filename."""
        selection = self.tree.selection()
        if not selection or not selection[0].startswith("evi:"):
            messagebox.showinfo("Duplicate Evidence", "Select an evidence item first.")
            return
        _, sys_name, index_text = selection[0].split(":", 2)
        index = int(index_text)
        evidence = self.systems[sys_name]["evidence"]
        duplicate = copy.deepcopy(evidence[index])
        base_name = str(duplicate.get("file_name", "evidence"))
        candidate = f"{base_name}-copy"
        suffix = 2
        while self._evidence_filename_exists(sys_name, candidate):
            candidate = f"{base_name}-copy-{suffix}"
            suffix += 1
        duplicate["file_name"] = candidate
        evidence.insert(index + 1, duplicate)
        self._config_dirty = True
        self._populate_tree(select_id=f"evi:{sys_name}:{index + 1}")
        self._populate_evidence_tree()
        self._log_config_change(
            f"Duplicated evidence '{base_name}' as '{candidate}' in {sys_name}"
        )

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

        info = ttk.Label(win, text="A blank system will have no evidence entries.",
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
                new_sys = {"evidence": []}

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
            self._collapsed_systems.add(name)
            self.system_vars[name] = tk.BooleanVar(value=True)
            self.evidence_vars[name] = {}
            self._populate_tree()
            self._populate_evidence_tree()
            self._refresh_session_status()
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
        _center_window(win, self, 580, 640)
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

        # Frames for static, variable, dynamic, and JQL fields
        static_frame = ttk.Frame(form)
        variable_frame = ttk.Frame(form)
        dynamic_frame = ttk.Frame(form)
        jql_frame = ttk.Frame(form)

        vars_ = {}

        # Static URL field
        sr = ttk.Frame(static_frame)
        sr.pack(fill="x", pady=3)
        ttk.Label(sr, text="URL:", width=16, anchor="w").pack(side="left")
        url_var = tk.StringVar(value="https://")
        ttk.Entry(sr, textvariable=url_var, width=48).pack(side="left", fill="x", expand=True)
        vars_["url"] = url_var

        vr1 = ttk.Frame(variable_frame)
        vr1.pack(fill="x", pady=3)
        ttk.Label(vr1, text="URL Template:", width=16, anchor="w").pack(side="left")
        url_template_add_var = tk.StringVar(value="https://")
        ttk.Entry(vr1, textvariable=url_template_add_var, width=48).pack(
            side="left", fill="x", expand=True)
        vr2 = ttk.Frame(variable_frame)
        vr2.pack(fill="x", pady=3)
        ttk.Label(vr2, text="Variable Name:", width=16, anchor="w").pack(side="left")
        url_variable_add_var = tk.StringVar(value="QUERY")
        ttk.Entry(vr2, textvariable=url_variable_add_var, width=20).pack(side="left")
        vr3 = ttk.Frame(variable_frame)
        vr3.pack(fill="x", pady=3)
        ttk.Label(vr3, text="Values:", width=16, anchor="nw").pack(side="left")
        url_values_add_text = tk.Text(vr3, width=40, height=4)
        url_values_add_text.pack(side="left", fill="x", expand=True)
        ttk.Label(variable_frame, text="One value per line; use {NAME} in URL, file name or description",
                  foreground="gray", font=("", 9)).pack(anchor="w", pady=(2, 0))

        # Dynamic URL fields — rebuilt when template changes
        dyn_add_vars: dict[str, tk.StringVar] = {}

        def _rebuild_add_dynamic_fields(template_key: str):
            """Rebuild dynamic field entries for the selected template."""
            for w in dynamic_frame.winfo_children():
                w.destroy()
            dyn_add_vars.clear()
            tpl = DYNAMIC_TEMPLATES.get(template_key, {})
            for field_name in tpl.get("fields", []):
                r = ttk.Frame(dynamic_frame)
                r.pack(fill="x", pady=3)
                label = _template_field_label(tpl, field_name) + ":"
                ttk.Label(r, text=label, width=16, anchor="w").pack(side="left")
                var = tk.StringVar()
                _template_field_widget(r, tpl, field_name, var, 40).pack(
                    side="left", fill="x", expand=field_name not in tpl.get("field_choices", {}))
                dyn_add_vars[field_name] = var
                vars_[field_name] = var
            if not tpl.get("fields"):
                ttk.Label(dynamic_frame, text="No extra fields needed — URL resolved automatically",
                          foreground="gray", font=("", 9)).pack(anchor="w", pady=(2, 0))
            else:
                ttk.Label(dynamic_frame, text=tpl.get("hint", "URL resolved automatically at capture time"),
                          foreground="gray", font=("", 9), justify="left").pack(anchor="w", pady=(2, 0))

        # JQL Search fields
        jr1 = ttk.Frame(jql_frame)
        jr1.pack(fill="x", pady=3)
        ttk.Label(jr1, text="JQL Query:", width=16, anchor="w").pack(side="left")
        jql_add_var = tk.StringVar()
        ttk.Entry(jr1, textvariable=jql_add_var, width=48).pack(side="left", fill="x", expand=True)
        vars_["_jql"] = jql_add_var

        jr2 = ttk.Frame(jql_frame)
        jr2.pack(fill="x", pady=3)
        ttk.Label(jr2, text="Count:", width=16, anchor="w").pack(side="left")
        jql_count_add_var = tk.StringVar(value="1")
        ttk.Entry(jr2, textvariable=jql_count_add_var, width=8).pack(side="left")
        vars_["_jql_count"] = jql_count_add_var

        ttk.Label(jql_frame, text="Placeholders for file name / description: {key}, {index}, {summary}",
                  foreground="gray", font=("", 9)).pack(anchor="w", pady=(2, 0))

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
        add_row("Control ID:", "control_id", "")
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
            current_type_choices["Static URL with variable"] = "__static_variable__"
            if _is_jira_system(sname):
                current_type_choices["JQL Search"] = "__jql__"
            for key, tpl in templates.items():
                current_type_choices[tpl["label"]] = key
            url_type_combo["values"] = list(current_type_choices.keys())
            type_row.pack(fill="x", pady=3, after=srow)
            url_type_var.set("Static URL")
            on_type_change()

        def on_type_change(*_args):
            """Show/hide static vs dynamic vs JQL fields based on URL type."""
            selected_key = current_type_choices.get(url_type_var.get(), "")
            static_frame.pack_forget()
            variable_frame.pack_forget()
            dynamic_frame.pack_forget()
            jql_frame.pack_forget()
            if selected_key == "__jql__":
                jql_frame.pack(fill="x", after=type_row)
                hint_label.configure(text="Fill in JQL, File Name pattern, and Description pattern.")
            elif selected_key == "__static_variable__":
                variable_frame.pack(fill="x", after=type_row)
                hint_label.configure(
                    text="Each variable value creates one capture; include the placeholder in File Name."
                )
            elif selected_key:
                _rebuild_add_dynamic_fields(selected_key)
                dynamic_frame.pack(fill="x", after=type_row)
                tpl = DYNAMIC_TEMPLATES.get(selected_key, {})
                tpl_fields = tpl.get("fields", [])
                if tpl_fields:
                    field_names = ", ".join(f.replace("_", " ").title() for f in tpl_fields)
                    hint_label.configure(text=f"Fill in {field_names}, File Name, and Description.")
                else:
                    hint_label.configure(text="Fill in File Name and Description.")
                # Pre-fill defaults from template
                defaults = tpl.get("defaults", {})
                for k, v in defaults.items():
                    if k in vars_ and not vars_[k].get().strip():
                        vars_[k].set(v)
            else:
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

            if fname and self._evidence_filename_exists(sname, fname):
                messagebox.showwarning(
                    "Add Evidence",
                    f"File Name '{fname}' is already used by another evidence item in {sname}.",
                )
                return

            if selected_key == "__jql__":
                # JQL Search
                jql_val = vars_["_jql"].get().strip()
                count_val = vars_["_jql_count"].get().strip()
                if not jql_val or not fname or not desc:
                    messagebox.showwarning("Add Evidence", "JQL Query, File Name, and Description are required.")
                    return
                new_item: dict = {
                    "dynamic_jql": jql_val,
                    "count": int(count_val) if count_val.isdigit() else 1,
                    "file_name": fname,
                    "description": desc,
                }
            elif selected_key == "__static_variable__":
                template_value = url_template_add_var.get().strip()
                variable_value = url_variable_add_var.get().strip()
                values = _parse_url_values(url_values_add_text.get("1.0", "end"))
                try:
                    _validate_static_url_input(
                        template_value, variable_value, values, fname,
                        {"description": desc},
                    )
                except ValueError as exc:
                    messagebox.showwarning(
                        "Add Evidence",
                        f"Invalid URL template variable: {exc}.",
                    )
                    return
                if not fname or not desc:
                    messagebox.showwarning(
                        "Add Evidence",
                        "File Name and Description are required.",
                    )
                    return
                new_item = {
                    "url_template": template_value,
                    "url_variable": variable_value,
                    "url_values": values,
                    "file_name": fname,
                    "description": desc,
                }
            elif selected_key:
                # Dynamic URL
                tpl = DYNAMIC_TEMPLATES.get(selected_key, {})
                tpl_fields = tpl.get("fields", [])
                field_error = _template_field_error(
                    tpl, {f: v.get() for f, v in dyn_add_vars.items()})
                if field_error:
                    messagebox.showwarning("Add Evidence", field_error)
                    return
                missing = []
                if not fname:
                    missing.append("File Name")
                if not desc:
                    missing.append("Description")
                if missing:
                    messagebox.showwarning("Add Evidence",
                        f"{', '.join(missing)} required.")
                    return
                new_item: dict = {
                    "dynamic_url": selected_key,
                    "file_name": fname,
                    "description": desc,
                }
                for f in tpl_fields:
                    val = dyn_add_vars[f].get().strip()
                    if val:
                        new_item[f] = int(val) if val.isdigit() else val
            else:
                # Static URL
                url = vars_["url"].get().strip()
                if not url or not fname or not desc:
                    messagebox.showwarning("Add Evidence", "URL, File Name, and Description are required.")
                    return
                new_item = {"url": url, "file_name": fname, "description": desc}

            control_id = vars_["control_id"].get().strip()
            if control_id:
                new_item["control_id"] = control_id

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
        if not self._resolve_unapplied_evidence():
            return
        self.cfg["systems"] = self.systems
        self.cfg["profiles"] = self.profiles
        self.cfg["timestamp"] = self.timestamp_cfg
        self.cfg["censor"] = self.censor_cfg
        self.cfg["gui"] = self.gui_cfg
        save_config(self.config_path, self.cfg)
        self._config_dirty = False
        self._populate_evidence_tree()
        self._refresh_session_status()
        self._log_config_change("Config saved to disk")

    def _reload_config(self):
        self.cfg = load_config(self.config_path)
        self.profiles = self.cfg.get("profiles", {})
        self.systems = self.cfg.get("systems", {})
        self.timestamp_cfg = {**TIMESTAMP_DEFAULTS, **self.cfg.get("timestamp", {})}
        self.censor_cfg = _merge_censor_cfg(self.cfg.get("censor", {}))
        self.gui_cfg = {**GUI_DEFAULTS, **self.cfg.get("gui", {})}
        # Apply persisted run settings to capture tab
        self.date_folder_var.set(self.gui_cfg.get("date_subfolder", True))
        self.timestamp_var.set(self.gui_cfg.get("timestamp_after_capture", True))
        self.timestamped_only_var.set(self.gui_cfg.get("timestamped_only", True))
        self.save_session_var.set(self.gui_cfg.get("save_session_after_login", True))
        self.no_overwrite_var.set(self.gui_cfg.get("skip_existing_files", False))
        self._populate_tree()
        self._populate_evidence_tree()
        self._refresh_session_status()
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
        ts_cb = ttk.Checkbutton(parent, text="Timestamp after capture", variable=ts_var)
        ts_cb.grid(row=row, column=0, columnspan=2, sticky="w", pady=4)
        row += 1

        ts_only_var = tk.BooleanVar(value=gui.get("timestamped_only", True))
        ttk.Checkbutton(parent, text="Keep only timestamped images (replace originals, no 'timestamped/' folder)",
                        variable=ts_only_var).grid(row=row, column=0, columnspan=2, sticky="w", pady=4)
        row += 1

        def sync_ts(*_args):
            if ts_only_var.get():
                ts_var.set(True)
            ts_cb.configure(state="disabled" if ts_only_var.get() else "normal")

        ts_only_var.trace_add("write", sync_ts)
        sync_ts()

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

        ttk.Label(parent, text="HTTP Proxy:").grid(row=row, column=0, sticky="w", pady=4)
        proxy_var = tk.StringVar(value=gui.get("proxy", "127.0.0.1:8080"))
        proxy_entry = ttk.Entry(parent, textvariable=proxy_var, width=24)
        proxy_entry.grid(row=row, column=1, sticky="w", pady=4)
        proxy_enabled_var = tk.BooleanVar(value=gui.get("proxy_enabled", False))
        ttk.Checkbutton(parent, text="Enable", variable=proxy_enabled_var).grid(
            row=row, column=2, sticky="w", pady=4, padx=(4, 0))
        row += 1

        def save():
            gui["date_subfolder"] = date_var.get()
            gui["timestamp_after_capture"] = ts_var.get()
            gui["timestamped_only"] = ts_only_var.get()
            gui["maximize_window"] = max_var.get()
            gui["auto_import_har"] = auto_har_var.get()
            gui["save_session_after_login"] = save_sess_var.get()
            gui["skip_existing_files"] = skip_var.get()
            gui["proxy"] = proxy_var.get()
            gui["proxy_enabled"] = proxy_enabled_var.get()
            self.gui_cfg = gui
            # Sync capture tab checkboxes
            self.date_folder_var.set(gui["date_subfolder"])
            self.timestamp_var.set(gui["timestamp_after_capture"])
            self.timestamped_only_var.set(gui["timestamped_only"])
            self.save_session_var.set(gui["save_session_after_login"])
            self.no_overwrite_var.set(gui["skip_existing_files"])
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
