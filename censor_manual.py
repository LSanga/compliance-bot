#!/usr/bin/env python3
"""
Manual Censor — Interactive rectangle-based image censoring with recipe persistence.

Two modes:
  1. Interactive editor — draw rectangles on images, save recipes to censor-manual.yaml
  2. Replay — re-apply saved recipes to images (no GUI needed)

Usage:
    # Interactive (launched from GUI or standalone)
    python censor_manual.py edit evidence/2026-04-20 --source timestamped

    # Replay saved recipes onto images
    python censor_manual.py replay evidence/2026-04-20 --source timestamped
"""

import argparse
import sys
import time
import tkinter as tk
from datetime import datetime, timezone
from pathlib import Path
from tkinter import messagebox, ttk

import yaml
from PIL import Image, ImageDraw, ImageTk

SCRIPT_DIR = Path(__file__).resolve().parent
RECIPE_FILE = SCRIPT_DIR / "censor-manual.yaml"
DEFAULT_BLOCK_SIZE = 15
OUTPUT_FOLDERS = {"censored", "dom-censored", "timestamped"}


def list_source_images(source_dir: Path) -> list[Path]:
    """PNGs to censor; in the date folder itself, skip the generated subfolders."""
    images = sorted(source_dir.rglob("*.png"))
    if not (source_dir / "manifest.json").exists():
        return images
    return [p for p in images if p.relative_to(source_dir).parts[0] not in OUTPUT_FOLDERS]


# ── Recipe I/O ───────────────────────────────────────────────────────────────


def load_recipes(path: Path | None = None) -> dict[str, list[list[int]]]:
    """Load manual censor recipes from YAML. Returns {key: [[x1,y1,x2,y2], ...]}."""
    p = path or RECIPE_FILE
    if not p.exists():
        return {}
    with open(p, "r") as f:
        data = yaml.safe_load(f) or {}
    return data.get("recipes", {})


def save_recipes(recipes: dict[str, list[list[int]]], path: Path | None = None):
    """Save manual censor recipes to YAML."""
    p = path or RECIPE_FILE
    with open(p, "w") as f:
        yaml.dump({"recipes": recipes}, f, default_flow_style=None, sort_keys=True)


def image_key(system: str, file_name: str) -> str:
    """Build the recipe lookup key: system/file_name (no extension)."""
    stem = Path(file_name).stem
    return f"{system}/{stem}"


# ── Pixelation ───────────────────────────────────────────────────────────────


def pixelate_rect(image: Image.Image, x1: int, y1: int, x2: int, y2: int,
                  block_size: int = DEFAULT_BLOCK_SIZE) -> Image.Image:
    """Irreversibly pixelate a rectangle [x1, y1, x2, y2]."""
    img_w, img_h = image.size
    x1 = max(0, min(x1, img_w))
    y1 = max(0, min(y1, img_h))
    x2 = max(0, min(x2, img_w))
    y2 = max(0, min(y2, img_h))
    if x1 >= x2 or y1 >= y2:
        return image
    w, h = x2 - x1, y2 - y1
    region = image.crop((x1, y1, x2, y2))
    small_w = max(1, w // block_size)
    small_h = max(1, h // block_size)
    small = region.resize((small_w, small_h), Image.Resampling.BILINEAR)
    pixelated = small.resize((w, h), Image.Resampling.NEAREST)
    image.paste(pixelated, (x1, y1))
    return image


def apply_recipe(src: Path, dst: Path, rects: list[list[int]],
                 block_size: int = DEFAULT_BLOCK_SIZE):
    """Apply a list of [x1, y1, x2, y2] rectangles to an image."""
    img = Image.open(src).convert("RGB")
    for r in rects:
        x1, y1, x2, y2 = r
        pixelate_rect(img, x1, y1, x2, y2, block_size)
    dst.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(dst))


# ── Image picker dialog ─────────────────────────────────────────────────────


class ImagePickerDialog(tk.Toplevel):
    """Select which images to manually censor from a source folder."""

    def __init__(self, parent, source_dir: Path):
        super().__init__(parent)
        self.title("Select Images to Censor")
        w, h = 520, 480
        sx = self.winfo_screenwidth() // 2 - w // 2
        sy = self.winfo_screenheight() // 2 - h // 2
        self.geometry(f"{w}x{h}+{sx}+{sy}")
        self.resizable(True, True)
        self.transient(parent)
        self.grab_set()

        self.selected: list[Path] = []
        self._all_images = list_source_images(source_dir)

        if not self._all_images:
            messagebox.showinfo("No Images", f"No PNG files found in:\n{source_dir}",
                                parent=self)
            self.destroy()
            return

        # ── Controls ──
        top = ttk.Frame(self)
        top.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(top, text=f"{len(self._all_images)} images in {source_dir.name}/",
                  font=("", 11, "bold")).pack(side="left")
        ttk.Button(top, text="Select All", command=self._select_all).pack(side="right", padx=2)
        ttk.Button(top, text="Deselect All", command=self._deselect_all).pack(side="right", padx=2)

        # ── Scrollable checklist ──
        list_frame = ttk.Frame(self)
        list_frame.pack(fill="both", expand=True, padx=8, pady=4)

        canvas = tk.Canvas(list_frame, highlightthickness=0)
        vsb = ttk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        # Mouse wheel and trackpad
        from gui import _bind_scroll, _unbind_all_scroll, _wheel_scroll_units
        canvas.bind("<Enter>", lambda e: _bind_scroll(
            canvas, lambda ev: canvas.yview_scroll(_wheel_scroll_units(ev), "units"), all_widgets=True))
        canvas.bind("<Leave>", lambda e: _unbind_all_scroll(canvas))

        self._vars: list[tuple[tk.BooleanVar, Path]] = []
        # Load existing recipes to mark images that already have one
        recipes = load_recipes()

        current_system = None
        for img_path in self._all_images:
            rel = img_path.relative_to(source_dir)
            system = rel.parts[0] if len(rel.parts) > 1 else ""

            if system != current_system:
                current_system = system
                lbl = ttk.Label(inner, text=f"── {system} ──" if system else "── root ──",
                                font=("", 10, "bold"))
                lbl.pack(anchor="w", padx=4, pady=(8, 2))

            var = tk.BooleanVar(value=True)
            key = image_key(system, img_path.name)
            has_recipe = key in recipes
            display = rel.as_posix()
            if has_recipe:
                display += "  ✦ recipe"
            cb = ttk.Checkbutton(inner, text=display, variable=var)
            cb.pack(anchor="w", padx=16)
            self._vars.append((var, img_path))

        # ── Bottom buttons ──
        bottom = ttk.Frame(self)
        bottom.pack(fill="x", padx=8, pady=(4, 8))
        ttk.Button(bottom, text="Open Editor", command=self._open).pack(side="right", padx=2)
        ttk.Button(bottom, text="Cancel", command=self.destroy).pack(side="right", padx=2)

        self.wait_window()

    def _select_all(self):
        for var, _ in self._vars:
            var.set(True)

    def _deselect_all(self):
        for var, _ in self._vars:
            var.set(False)

    def _open(self):
        self.selected = [path for var, path in self._vars if var.get()]
        self.destroy()


# ── Interactive rectangle editor ─────────────────────────────────────────────


class ManualCensorEditor(tk.Toplevel):
    """Draw rectangles on images to censor. Saves recipes to censor-manual.yaml."""

    def __init__(self, parent, images: list[Path], source_dir: Path,
                 output_dir: Path | None = None, block_size: int = DEFAULT_BLOCK_SIZE,
                 log_callback=None):
        super().__init__(parent)
        self._log = log_callback or (lambda msg: print(msg, end=""))
        self.title("Manual Censor Editor")
        w, h = 1100, 750
        sx = self.winfo_screenwidth() // 2 - w // 2
        sy = self.winfo_screenheight() // 2 - h // 2
        self.geometry(f"{w}x{h}+{sx}+{sy}")
        self.minsize(800, 500)

        self._images = images
        self._source_dir = source_dir
        self._output_dir = output_dir
        self._block_size = block_size
        self._idx = 0
        self._recipes = load_recipes()
        self._scale = 1.0
        self._offset_x = 0
        self._offset_y = 0

        # Current image state
        self._pil_img: Image.Image | None = None
        self._tk_img: ImageTk.PhotoImage | None = None
        self._rects: list[list[int]] = []  # [[x1,y1,x2,y2], ...]
        self._canvas_rects: list[int] = []  # canvas item IDs
        self._drag_start: tuple[int, int] | None = None
        self._drag_rect_id: int | None = None

        self._build_ui()
        self._load_image(0)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        # ── Toolbar ──
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", padx=8, pady=(8, 4))

        self._nav_label = ttk.Label(toolbar, text="", font=("", 11, "bold"))
        self._nav_label.pack(side="left")

        ttk.Button(toolbar, text="◀ Prev", command=self._prev).pack(side="left", padx=(16, 2))
        ttk.Button(toolbar, text="Next ▶", command=self._next).pack(side="left", padx=2)

        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=8)

        ttk.Button(toolbar, text="Undo", command=self._undo).pack(side="left", padx=2)
        ttk.Button(toolbar, text="Clear All", command=self._clear_all).pack(side="left", padx=2)

        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=8)

        ttk.Button(toolbar, text="Fit", command=self._fit_zoom).pack(side="left", padx=2)
        ttk.Button(toolbar, text="100%", command=self._zoom_100).pack(side="left", padx=2)

        self._zoom_label = ttk.Label(toolbar, text="100%")
        self._zoom_label.pack(side="left", padx=(4, 0))

        ttk.Button(toolbar, text="Save & Close", command=self._on_close).pack(side="right", padx=2)

        # ── Canvas ──
        canvas_frame = ttk.Frame(self)
        canvas_frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        self._canvas = tk.Canvas(canvas_frame, bg="#2b2b2b", cursor="crosshair",
                                 highlightthickness=0)
        self._h_scroll = ttk.Scrollbar(canvas_frame, orient="horizontal",
                                        command=self._canvas.xview)
        self._v_scroll = ttk.Scrollbar(canvas_frame, orient="vertical",
                                        command=self._canvas.yview)
        self._canvas.configure(xscrollcommand=self._h_scroll.set,
                               yscrollcommand=self._v_scroll.set)

        self._canvas.grid(row=0, column=0, sticky="nsew")
        self._v_scroll.grid(row=0, column=1, sticky="ns")
        self._h_scroll.grid(row=1, column=0, sticky="ew")
        canvas_frame.grid_rowconfigure(0, weight=1)
        canvas_frame.grid_columnconfigure(0, weight=1)

        # Bindings
        self._canvas.bind("<ButtonPress-1>", self._on_press)
        self._canvas.bind("<B1-Motion>", self._on_drag)
        self._canvas.bind("<ButtonRelease-1>", self._on_release)
        self._canvas.bind("<Configure>", lambda e: self._redraw())
        # Mousewheel zoom
        self._canvas.bind("<MouseWheel>",
                          lambda e: self._zoom_step(1.1 if e.delta > 0 else 0.9))
        # Status bar
        self._status = ttk.Label(self, text="Click and drag to draw censor rectangles",
                                 relief="sunken", anchor="w")
        self._status.pack(fill="x", padx=0, pady=0)

    # ── Image loading ────────────────────────────────────────────────────

    def _current_key(self) -> str:
        path = self._images[self._idx]
        rel = path.relative_to(self._source_dir)
        system = rel.parts[0] if len(rel.parts) > 1 else ""
        return image_key(system, path.name)

    def _save_current_rects(self):
        """Save current rectangles to recipe dict (in memory)."""
        key = self._current_key()
        if self._rects:
            self._recipes[key] = [list(r) for r in self._rects]
        else:
            self._recipes.pop(key, None)

    def _load_image(self, idx: int):
        if self._pil_img is not None:
            self._save_current_rects()

        self._idx = idx
        path = self._images[idx]
        self._pil_img = Image.open(path).convert("RGB")

        # Load existing recipe
        key = self._current_key()
        self._rects = [list(r) for r in self._recipes.get(key, [])]

        rel = path.relative_to(self._source_dir)
        self._nav_label.config(text=f"[{idx + 1}/{len(self._images)}]  {rel.as_posix()}")
        self._status.config(text=f"{self._pil_img.size[0]}×{self._pil_img.size[1]}  —  "
                                 f"{len(self._rects)} rectangle(s)")

        self._fit_zoom()

    # ── Zoom / pan ───────────────────────────────────────────────────────

    def _fit_zoom(self):
        if not self._pil_img:
            return
        cw = self._canvas.winfo_width()
        ch = self._canvas.winfo_height()
        if cw < 2 or ch < 2:
            # Canvas not laid out yet — schedule retry
            self.after(50, self._fit_zoom)
            return
        iw, ih = self._pil_img.size
        self._scale = min(cw / iw, ch / ih, 1.0)
        self._redraw()

    def _zoom_100(self):
        self._scale = 1.0
        self._redraw()

    def _zoom_step(self, factor: float):
        self._scale = max(0.1, min(5.0, self._scale * factor))
        self._redraw()

    def _redraw(self):
        if not self._pil_img:
            return
        iw, ih = self._pil_img.size
        sw = max(1, int(iw * self._scale))
        sh = max(1, int(ih * self._scale))

        # Render image with existing rectangles overlaid
        display = self._pil_img.copy()
        overlay = Image.new("RGBA", display.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        for r in self._rects:
            x1, y1, x2, y2 = r
            draw.rectangle([x1, y1, x2, y2], fill=(200, 0, 0, 80),
                           outline=(255, 0, 0, 200), width=2)
        display = Image.alpha_composite(display.convert("RGBA"), overlay).convert("RGB")
        display = display.resize((sw, sh), Image.Resampling.LANCZOS)

        self._tk_img = ImageTk.PhotoImage(display)
        self._canvas.delete("all")
        self._canvas.create_image(0, 0, anchor="nw", image=self._tk_img)
        self._canvas.configure(scrollregion=(0, 0, sw, sh))
        self._zoom_label.config(text=f"{int(self._scale * 100)}%")
        self._status.config(text=f"{iw}×{ih}  —  {len(self._rects)} rectangle(s)")

    # ── Drawing ──────────────────────────────────────────────────────────

    def _canvas_to_image(self, cx: int, cy: int) -> tuple[int, int]:
        """Convert canvas coordinates to image pixel coordinates."""
        # Account for canvas scroll position
        x = self._canvas.canvasx(cx)
        y = self._canvas.canvasy(cy)
        ix = int(x / self._scale)
        iy = int(y / self._scale)
        if self._pil_img:
            ix = max(0, min(ix, self._pil_img.size[0]))
            iy = max(0, min(iy, self._pil_img.size[1]))
        return ix, iy

    def _on_press(self, event):
        self._drag_start = self._canvas_to_image(event.x, event.y)
        # Draw a temporary rectangle on canvas
        cx = self._canvas.canvasx(event.x)
        cy = self._canvas.canvasy(event.y)
        self._drag_rect_id = self._canvas.create_rectangle(
            cx, cy, cx, cy, outline="red", width=2, dash=(4, 4))

    def _on_drag(self, event):
        if self._drag_rect_id is None:
            return
        sx, sy = self._drag_start
        cx1 = sx * self._scale
        cy1 = sy * self._scale
        cx2 = self._canvas.canvasx(event.x)
        cy2 = self._canvas.canvasy(event.y)
        self._canvas.coords(self._drag_rect_id, cx1, cy1, cx2, cy2)

    def _on_release(self, event):
        if self._drag_start is None:
            return
        ix1, iy1 = self._drag_start
        ix2, iy2 = self._canvas_to_image(event.x, event.y)
        self._drag_start = None
        if self._drag_rect_id:
            self._canvas.delete(self._drag_rect_id)
            self._drag_rect_id = None

        # Normalize coordinates
        x1, x2 = min(ix1, ix2), max(ix1, ix2)
        y1, y2 = min(iy1, iy2), max(iy1, iy2)

        # Ignore tiny accidental clicks (< 5px)
        if (x2 - x1) < 5 or (y2 - y1) < 5:
            return

        self._rects.append([x1, y1, x2, y2])
        self._redraw()

    # ── Actions ──────────────────────────────────────────────────────────

    def _undo(self):
        if self._rects:
            self._rects.pop()
            self._redraw()

    def _clear_all(self):
        if self._rects:
            self._rects.clear()
            self._redraw()

    def _prev(self):
        if self._idx > 0:
            self._load_image(self._idx - 1)

    def _next(self):
        if self._idx < len(self._images) - 1:
            self._load_image(self._idx + 1)

    def _on_close(self):
        self._save_current_rects()
        save_recipes(self._recipes)

        # Apply recipes and produce censored output
        applied = 0
        self._log(f"\n{'=' * 50}\n  Manual Censor\n{'=' * 50}\n")
        for img_path in self._images:
            rel = img_path.relative_to(self._source_dir)
            system = rel.parts[0] if len(rel.parts) > 1 else ""
            key = image_key(system, img_path.name)
            rects = self._recipes.get(key)
            if not rects:
                self._log(f"  [SKIP] {rel.as_posix()} — no rectangles\n")
                continue
            if self._output_dir:
                dst = self._output_dir / rel
            else:
                dst = self._source_dir.parent / "censored" / rel
            apply_recipe(img_path, dst, rects, self._block_size)
            self._log(f"  [OK]   {rel.as_posix()} — {len(rects)} region(s)\n")
            applied += 1

        self._log(f"\n  Saved {len(self._recipes)} recipe(s), "
                  f"applied to {applied} image(s).\n")
        self.destroy()


# ── Replay (non-interactive) ─────────────────────────────────────────────────


def resolve_source_dir(evidence_dir: Path, source: str) -> Path:
    """Folder to censor from; 'timestamped' means the date folder when images were timestamped in place."""
    if source == "." or (source == "timestamped" and not (evidence_dir / source).is_dir()):
        return evidence_dir
    return evidence_dir / source


def replay_recipes(evidence_dir: Path, source: str = "timestamped",
                   output_dir: Path | None = None,
                   block_size: int = DEFAULT_BLOCK_SIZE) -> int:
    """Re-apply saved recipes to images. Returns count of images processed."""
    recipes = load_recipes()
    if not recipes:
        print("No manual censor recipes found.")
        return 0

    source_dir = resolve_source_dir(evidence_dir, source)
    if not source_dir.is_dir():
        print(f"Source folder not found: {source_dir}")
        return 0

    out = output_dir or (evidence_dir / "censored")
    applied = 0
    t0 = time.monotonic()

    for key, rects in recipes.items():
        # key is "system/file_name" (no extension)
        png = source_dir / f"{key}.png"
        if not png.exists():
            continue
        dst = out / f"{key}.png"
        apply_recipe(png, dst, rects, block_size)
        print(f"  [OK]   {key}  ({len(rects)} region(s)) → {dst}")
        applied += 1

    elapsed = time.monotonic() - t0
    print(f"\nApplied {applied}/{len(recipes)} recipe(s) in {elapsed:.1f}s.")
    print(f"Output: {out}")
    return applied


# ── CLI ──────────────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(description="Manual image censoring with recipes")
    sub = parser.add_subparsers(dest="command", required=True)

    # edit
    edit_p = sub.add_parser("edit", help="Open interactive editor")
    edit_p.add_argument("evidence_dir", help="Evidence date folder")
    edit_p.add_argument("--source", default="timestamped",
                        help="Source subfolder (default: timestamped)")

    # replay
    replay_p = sub.add_parser("replay", help="Re-apply saved recipes")
    replay_p.add_argument("evidence_dir", help="Evidence date folder")
    replay_p.add_argument("--source", default="timestamped",
                          help="Source subfolder (default: timestamped)")
    replay_p.add_argument("--output", metavar="DIR",
                          help="Custom output directory")

    args = parser.parse_args()
    evidence_dir = Path(args.evidence_dir)

    if not evidence_dir.is_dir():
        print(f"Error: directory not found: {evidence_dir}")
        sys.exit(1)

    source_dir = resolve_source_dir(evidence_dir, args.source)

    if args.command == "replay":
        out = Path(args.output) if args.output else None
        replay_recipes(evidence_dir, args.source, out)
    elif args.command == "edit":
        if not source_dir.is_dir():
            print(f"Source folder not found: {source_dir}")
            sys.exit(1)
        images = list_source_images(source_dir)
        if not images:
            print(f"No PNG files found in {source_dir}")
            sys.exit(1)

        root = tk.Tk()
        root.withdraw()
        editor = ManualCensorEditor(root, images, source_dir, output_dir=evidence_dir / "censored")
        root.mainloop()


if __name__ == "__main__":
    main()
