#!/usr/bin/env python3
"""
Compliance Evidence Timestamp Tool

Adds a timestamp overlay to a copy of each screenshot captured by capture.py.
Reads manifest.json to get the exact capture timestamp for each image.
Originals are never modified — timestamped copies go into a 'timestamped/' subfolder.

Usage:
    python timestamp.py evidence/2026-03-09
    python timestamp.py evidence/2026-03-09 --position top-left --opacity 180
"""

import argparse
import json
import sys
from pathlib import Path

import yaml
from PIL import Image, ImageDraw, ImageFont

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
    timestamped.save(str(dst_path))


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
    args = parser.parse_args()

    evidence_dir = Path(args.evidence_dir)
    if not evidence_dir.is_dir():
        print(f"Error: directory not found: {evidence_dir}")
        sys.exit(1)

    manifest, evidence_dir = load_manifest(evidence_dir)
    if not manifest:
        print("Manifest is empty. No evidence to timestamp.")
        return

    timestamped_dir = Path(args.output) if args.output else evidence_dir / "timestamped"

    processed = 0
    skipped = 0
    failed = 0

    for entry in manifest:
        src = evidence_dir / entry["file_path"]
        dst = timestamped_dir / entry["file_path"]
        timestamp = entry.get("captured_at", "unknown")

        if not src.exists():
            print(f"  [SKIP] Source not found: {src}")
            failed += 1
            continue

        if args.no_overwrite and dst.exists():
            print(f"  [SKIP] Already exists: {entry['file_path']}")
            skipped += 1
            continue

        try:
            apply_timestamp(src, dst, timestamp, args.position, args.opacity, args.font_size, ts_cfg)
            print(f"  [OK]   {entry['file_path']}")
            processed += 1
        except Exception as e:
            print(f"  [FAIL] {entry['file_path']} — {e}")
            failed += 1

    print(f"\nTimestamped {processed}/{len(manifest)} images.")
    if skipped:
        print(f"{skipped} skipped (already exist).")
    if failed:
        print(f"{failed} failed — see errors above.")
    print(f"Output: {timestamped_dir}")


if __name__ == "__main__":
    main()
