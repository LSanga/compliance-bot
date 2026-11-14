#!/usr/bin/env python3
"""
Compliance Evidence Timestamp Tool

Adds a timestamp overlay to each screenshot captured by capture.py.
Reads manifest.json to get the exact capture timestamp for each image.
By default originals are kept and timestamped copies go into a 'timestamped/'
subfolder; with --in-place the originals are replaced by the timestamped image.

Usage:
    python timestamp.py evidence/2026-03-09
    python timestamp.py evidence/2026-03-09 --in-place
    python timestamp.py evidence/2026-03-09 --position top-left --opacity 180
"""

import argparse
import json
import os
import sys
from pathlib import Path

import yaml
from PIL import Image, ImageDraw, ImageFont
from PIL.PngImagePlugin import PngInfo

# PNG text chunk written into every timestamped image, so --in-place never stamps twice.
TIMESTAMP_MARKER = "compliance-bot-timestamp"

# Hard-coded fallbacks (used when config.yaml is missing)
FALLBACK_DEFAULTS = {
    "opacity": 200,
    "font_size": 28,
    "position": "bottom-right",
    "margin": 20,
    "bg_color": [0, 0, 0],
    "text_color": [255, 255, 255],
    "border_color": [255, 0, 0],
    "border_width": 3,
}

VALID_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right")


def load_timestamp_config(config_path: Path | None = None) -> dict:
    """Load timestamp settings from config.yaml, falling back to built-in defaults."""
    cfg = dict(FALLBACK_DEFAULTS)
    if config_path is None:
        if getattr(sys, 'frozen', False):
            config_path = Path(sys.executable).resolve().parent / "config.yaml"
        else:
            config_path = Path(__file__).parent / "config.yaml"
    if config_path.exists():
        with open(config_path, "r") as f:
            data = yaml.safe_load(f) or {}
        cfg.update(data.get("timestamp", {}))
    return cfg


def load_manifest(evidence_dir: Path) -> tuple[list[dict], Path]:
    """Load manifest.json from the evidence directory.

    If evidence_dir is a system subfolder (e.g. evidence/2026-03-12/aws),
    looks for manifest.json in the parent and filters entries to that system.

    Returns (manifest_entries, base_dir) where base_dir is the directory
    that contains manifest.json.
    """
    manifest_path = evidence_dir / "manifest.json"
    system_filter = None

    if not manifest_path.exists():
        # Check parent directory (user may have pointed at a system subfolder)
        parent_manifest = evidence_dir.parent / "manifest.json"
        if parent_manifest.exists():
            system_filter = evidence_dir.name
            manifest_path = parent_manifest
            evidence_dir = evidence_dir.parent
        else:
            print(f"Error: manifest.json not found in {evidence_dir}")
            print("Run capture.py first to generate evidence and manifest.")
            print("Hint: point at the date folder (e.g. evidence/2026-03-12), not a system subfolder.")
            sys.exit(1)

    with open(manifest_path, "r") as f:
        entries = json.load(f)

    if system_filter:
        entries = [e for e in entries if e.get("system") == system_filter]
        if not entries:
            print(f"No entries found for system '{system_filter}' in manifest.")
            sys.exit(1)
        print(f"  Filtered to system: {system_filter}")

    return entries, evidence_dir


def calculate_position(
    img_width: int,
    img_height: int,
    text_width: int,
    text_height: int,
    position: str,
    margin: int,
) -> tuple[int, int]:
    """Calculate the x, y position for the timestamp text box."""
    padding = 10  # internal padding of the background box
    box_w = text_width + padding * 2
    box_h = text_height + padding * 2

    if position == "top-left":
        return margin, margin
    elif position == "top-right":
        return img_width - box_w - margin, margin
    elif position == "bottom-left":
        return margin, img_height - box_h - margin
    else:  # bottom-right
        return img_width - box_w - margin, img_height - box_h - margin


def is_timestamped(path: Path) -> bool:
    # Unreadable images count as not timestamped; apply_timestamp then reports them as [FAIL]
    try:
        with Image.open(path) as img:
            return TIMESTAMP_MARKER in getattr(img, "text", {})
    except (OSError, SyntaxError, ValueError):
        return False


def apply_timestamp(
    src_path: Path,
    dst_path: Path,
    timestamp: str,
    position: str,
    opacity: int,
    font_size: int,
    ts_cfg: dict,
):
    """Apply a timestamp overlay to an image and save to dst_path."""
    img = Image.open(src_path).convert("RGBA")

    # Create a transparent overlay for the timestamp
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Try to use a monospace font, fall back to default
    try:
        font = ImageFont.truetype("Courier New.ttf", font_size)
    except OSError:
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", font_size)
        except OSError:
            font = ImageFont.load_default()

    # Format the timestamp text
    text = f"Captured: {timestamp}"

    # Measure text
    bbox = draw.textbbox((0, 0), text, font=font)
    text_width = bbox[2] - bbox[0]
    text_height = bbox[3] - bbox[1]

    margin = ts_cfg["margin"]
    padding = 10
    x, y = calculate_position(
        img.width, img.height, text_width, text_height, position, margin
    )

    # Draw semi-transparent background box with border
    bg_color = (*tuple(ts_cfg["bg_color"]), opacity)
    border_color = (*tuple(ts_cfg["border_color"]), 255)
    border_width = ts_cfg["border_width"]
    box_coords = [x, y, x + text_width + padding * 2, y + text_height + padding * 2]
    draw.rectangle(box_coords, fill=bg_color, outline=border_color, width=border_width)

    # Draw text
    text_color = (*tuple(ts_cfg["text_color"]), 255)
    draw.text((x + padding, y + padding), text, font=font, fill=text_color)

    # Composite and save
    timestamped = Image.alpha_composite(img, overlay)
    # Convert back to RGB for PNG without alpha issues
    timestamped = timestamped.convert("RGB")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    info = PngInfo()
    info.add_text(TIMESTAMP_MARKER, timestamp)
    # Write then rename, so an interrupted run never leaves a half-written original
    tmp_path = dst_path.with_name(f".{dst_path.name}.tmp")
    timestamped.save(str(tmp_path), format="PNG", pnginfo=info)
    os.replace(tmp_path, dst_path)


def main():
    ts_cfg = load_timestamp_config()

    parser = argparse.ArgumentParser(
        description="Add timestamp overlays to compliance evidence screenshots",
    )
    parser.add_argument(
        "evidence_dir",
        help="Path to the evidence output directory (e.g., evidence/2026-03-09)",
    )
    parser.add_argument(
        "--position",
        choices=VALID_POSITIONS,
        default=ts_cfg["position"],
        help=f"Timestamp position (default: {ts_cfg['position']})",
    )
    parser.add_argument(
        "--opacity",
        type=int,
        default=ts_cfg["opacity"],
        help=f"Background opacity 0-255 (default: {ts_cfg['opacity']})",
    )
    parser.add_argument(
        "--font-size",
        type=int,
        default=ts_cfg["font_size"],
        help=f"Font size in pixels (default: {ts_cfg['font_size']})",
    )
    parser.add_argument(
        "--output",
        metavar="DIR",
        help="Custom output directory for timestamped images (default: <evidence_dir>/timestamped)",
    )
    parser.add_argument(
        "--no-overwrite",
        action="store_true",
        help="Skip images that already have a timestamped version",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Replace the original images with the timestamped version (no 'timestamped/' "
             "folder); images that are already timestamped are skipped",
    )
    args = parser.parse_args()

    evidence_dir = Path(args.evidence_dir)
    if not evidence_dir.is_dir():
        print(f"Error: directory not found: {evidence_dir}")
        sys.exit(1)

    manifest, evidence_dir = load_manifest(evidence_dir)
    if not manifest:
        print("Manifest is empty. No evidence to timestamp.")
        return

    if args.in_place and args.output:
        print("Error: --in-place and --output can't be used together.")
        sys.exit(1)
    timestamped_dir = evidence_dir if args.in_place else (
        Path(args.output) if args.output else evidence_dir / "timestamped")

    processed = 0
    skipped = 0
    failed = 0

    # Determine which source prefixes to timestamp:
    # Always process originals, plus any censored subfolders that exist.
    # In place, censored/ is skipped: OCR censoring then works on already-stamped images.
    source_prefixes = [None]  # None = originals (file_path as-is)
    for subfolder in ("dom-censored",) if args.in_place else ("dom-censored", "censored"):
        if (evidence_dir / subfolder).is_dir():
            source_prefixes.append(subfolder)

    for entry in manifest:
        timestamp = entry.get("captured_at", "unknown")

        for prefix in source_prefixes:
            if prefix:
                src = evidence_dir / prefix / entry["file_path"]
                dst = timestamped_dir / prefix / entry["file_path"]
            else:
                src = evidence_dir / entry["file_path"]
                dst = timestamped_dir / entry["file_path"]

            if not src.exists():
                if prefix is None:
                    # Only warn for missing originals
                    print(f"  [SKIP] Source not found: {src}")
                    failed += 1
                continue

            if args.no_overwrite and dst.exists() and not args.in_place:
                print(f"  [SKIP] Already exists: {dst.relative_to(evidence_dir)}")
                skipped += 1
                continue

            if args.in_place and is_timestamped(src):
                print(f"  [SKIP] Already timestamped: {dst.relative_to(evidence_dir)}")
                skipped += 1
                continue

            try:
                apply_timestamp(src, dst, timestamp, args.position, args.opacity, args.font_size, ts_cfg)
                rel = dst.relative_to(evidence_dir)
                print(f"  [OK]   {rel}")
                processed += 1
            except Exception as e:
                rel = dst.relative_to(evidence_dir)
                print(f"  [FAIL] {rel} — {e}")
                failed += 1

    total = processed + skipped + failed
    print(f"\nTimestamped {processed}/{total} images.")
    if skipped:
        print(f"{skipped} skipped (already {'timestamped' if args.in_place else 'exist'}).")
    if failed:
        print(f"{failed} failed — see errors above.")
    print(f"Output: {timestamped_dir}" + (" (originals replaced)" if args.in_place else ""))


if __name__ == "__main__":
    main()
