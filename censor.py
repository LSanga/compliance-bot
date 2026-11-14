#!/usr/bin/env python3
"""
Compliance Evidence Censoring Tool

Produces censored copies of evidence screenshots using OCR-based text detection
and regex pattern matching, plus optional fixed-region redaction.
Originals are never modified — censored copies go into a 'censored/' subfolder.

Censoring is irreversible: matched regions are pixelated by downscaling and
nearest-neighbour upscaling, destroying the original pixel data.

Usage:
    python censor.py evidence/2026-04-09
    python censor.py evidence/2026-04-09 --dry-run
    python censor.py --folder /path/to/any/images
    python censor.py evidence/2026-04-09 --skip-existing
"""

import argparse
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml
from PIL import Image

try:
    import pytesseract
except ImportError:
    pytesseract = None

# ── Hard-coded fallbacks (used when config.yaml is missing or incomplete) ────

FALLBACK_DEFAULTS = {
    "pixelate_block_size": 15,
    "padding": 5,
    "min_confidence": 40,
    "entropy_min_length": 8,
    "entropy_threshold": 3.5,
    "global_patterns": [],
    "system_patterns": {},
}

# ── Config loading ───────────────────────────────────────────────────────────


def load_censor_config(config_path: Path | None = None) -> dict:
    """Load censor settings from config.yaml, falling back to built-in defaults.

    OCR-specific settings live under censor.ocr in config.yaml but are
    flattened to the top level for backward compatibility with all callers.
    """
    cfg = dict(FALLBACK_DEFAULTS)
    if config_path is None:
        if getattr(sys, "frozen", False):
            config_path = Path(sys.executable).resolve().parent / "config.yaml"
        else:
            config_path = Path(__file__).parent / "config.yaml"
    if config_path.exists():
        with open(config_path, "r") as f:
            data = yaml.safe_load(f) or {}
        censor_section = data.get("censor", {})
        cfg.update(censor_section)
        # Flatten OCR sub-section to top level
        ocr = censor_section.get("ocr", {})
        cfg.update(ocr)
        # Keep dom section as-is for capture.py to read
        if "dom" in censor_section:
            cfg["dom"] = censor_section["dom"]
    return cfg


def load_systems_config(config_path: Path | None = None) -> dict:
    """Load the full systems config to access per-evidence censor_regions and censor_patterns."""
    if config_path is None:
        if getattr(sys, "frozen", False):
            config_path = Path(sys.executable).resolve().parent / "config.yaml"
        else:
            config_path = Path(__file__).parent / "config.yaml"
    if config_path.exists():
        with open(config_path, "r") as f:
            data = yaml.safe_load(f) or {}
        return data.get("systems", {})
    return {}


# ── Manifest loading (same approach as timestamp.py) ────────────────────────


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
        parent_manifest = evidence_dir.parent / "manifest.json"
        if parent_manifest.exists():
            system_filter = evidence_dir.name
            manifest_path = parent_manifest
            evidence_dir = evidence_dir.parent
        else:
            return [], evidence_dir

    with open(manifest_path, "r") as f:
        entries = json.load(f)

    if system_filter:
        entries = [e for e in entries if e.get("system") == system_filter]
        if entries:
            print(f"  Filtered to system: {system_filter}")

    return entries, evidence_dir


# ── Evidence config lookup ──────────────────────────────────────────────────


def find_evidence_config(systems_cfg: dict, system_name: str, file_name: str) -> dict | None:
    """Find the evidence item config for a given system and file_name."""
    system = systems_cfg.get(system_name, {})
    for item in system.get("evidence", []):
        if item.get("file_name") == file_name:
            return item
    return None


# ── OCR text detection ──────────────────────────────────────────────────────


def ocr_detect_text(image: Image.Image, min_confidence: int) -> list[dict]:
    """Run Tesseract OCR on an image and return text detections with bounding boxes.

    Returns a list of dicts: {text, x, y, w, h, confidence}
    """
    if pytesseract is None:
        print("  [WARN] pytesseract not installed — skipping OCR detection")
        return []

    try:
        data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
    except Exception as e:
        print(f"  [WARN] OCR failed: {e}")
        return []

    detections = []
    n = len(data["text"])
    for i in range(n):
        text = data["text"][i].strip()
        conf = int(data["conf"][i]) if data["conf"][i] != "-1" else -1
        if not text or conf < min_confidence:
            continue
        detections.append({
            "text": text,
            "x": data["left"][i],
            "y": data["top"][i],
            "w": data["width"][i],
            "h": data["height"][i],
            "confidence": conf,
        })
    return detections


# ── Pattern matching ────────────────────────────────────────────────────────


def compile_patterns(pattern_list: list[dict], string_list: list[str] | None = None) -> list[dict]:
    """Compile a list of {pattern, label} dicts into {regex, label} dicts.

    Also accepts an optional list of literal strings to match.
    """
    compiled = []
    for p in pattern_list:
        try:
            compiled.append({
                "regex": re.compile(p["pattern"]),
                "label": p.get("label", p["pattern"]),
            })
        except re.error as e:
            print(f"  [WARN] Invalid regex pattern '{p['pattern']}': {e}")
    for s in (string_list or []):
        compiled.append({
            "regex": re.compile(re.escape(s)),
            "label": f"string:{s}",
        })
    return compiled


def match_detections(
    detections: list[dict],
    patterns: list[dict],
) -> list[dict]:
    """Match OCR detections against compiled patterns.

    Returns list of {x, y, w, h, label, matched_text} for each match.
    """
    matches = []
    for det in detections:
        for pat in patterns:
            if pat["regex"].search(det["text"]):
                matches.append({
                    "x": det["x"],
                    "y": det["y"],
                    "w": det["w"],
                    "h": det["h"],
                    "label": pat["label"],
                    "matched_text": det["text"],
                })
                break  # one match per detection is enough
    return matches


# Sometimes OCR splits a single token across multiple word detections
# (e.g. "226817515299" might become "226817" + "515299").  We reconstruct
# full-line text by grouping detections on the same OCR line and scanning
# the concatenated text, then map any hit back to the individual word
# bounding boxes that contributed.

def _group_by_line(detections: list[dict]) -> dict[tuple, list[dict]]:
    """Group detections by (page_num, block_num, par_num, line_num) when
    available, falling back to a y-coordinate proximity heuristic."""
    lines: dict[tuple, list[dict]] = {}
    for d in detections:
        key = d.get("_line_key")
        if key is None:
            # fallback: bucket by y midpoint rounded to nearest 8 px
            key = (round((d["y"] + d["h"] / 2) / 8),)
        lines.setdefault(key, []).append(d)
    # sort words left-to-right within each line
    for line_dets in lines.values():
        line_dets.sort(key=lambda d: d["x"])
    return lines


def match_detections_multiword(
    detections: list[dict],
    patterns: list[dict],
) -> list[dict]:
    """Like match_detections, but also finds patterns spanning multiple
    adjacent OCR words on the same line (e.g. a 12-digit number split
    into two 6-digit fragments)."""

    # single-word matches first
    matches = match_detections(detections, patterns)
    matched_indices: set[int] = set()
    for m in matches:
        for idx, d in enumerate(detections):
            if d["x"] == m["x"] and d["y"] == m["y"]:
                matched_indices.add(idx)

    # multi-word scanning
    seen_multiword: set[tuple] = set()
    lines = _group_by_line(detections)
    for _key, line_dets in lines.items():
        if len(line_dets) < 2:
            continue
        # build concatenated text with spaces and track char→det mapping
        parts: list[tuple[int, int, dict]] = []  # (start_char, end_char, detection)
        buf = ""
        for d in line_dets:
            start = len(buf)
            buf += d["text"]
            end = len(buf)
            parts.append((start, end, d))
            buf += " "

        for pat in patterns:
            for m in pat["regex"].finditer(buf):
                span_start, span_end = m.start(), m.end()
                contributing = []
                for cs, ce, d in parts:
                    if cs < span_end and ce > span_start:
                        contributing.append(d)
                if len(contributing) <= 1:
                    continue
                x_min = min(d["x"] for d in contributing)
                y_min = min(d["y"] for d in contributing)
                x_max = max(d["x"] + d["w"] for d in contributing)
                y_max = max(d["y"] + d["h"] for d in contributing)
                match_key = (x_min, y_min, x_max, y_max, pat["label"])
                if match_key not in seen_multiword:
                    seen_multiword.add(match_key)
                    matches.append({
                        "x": x_min,
                        "y": y_min,
                        "w": x_max - x_min,
                        "h": y_max - y_min,
                        "label": pat["label"],
                        "matched_text": m.group(),
                    })

        # Also try spaceless concatenation on adjacent word pairs
        # (OCR sometimes splits tokens, e.g. "2268" + "-1751-5299")
        # Only for string-match and account-id patterns to avoid
        # greedy patterns like hex-string from over-merging.
        nospace_labels = {"string:", "aws-account-id", "aws-account-id-dashed"}
        nospace_patterns = [p for p in patterns
                           if any(p["label"].startswith(lbl) for lbl in nospace_labels)]
        if nospace_patterns:
            for i in range(len(line_dets) - 1):
                window_size = min(4, len(line_dets) - i)
                for ws in range(2, window_size + 1):
                    window = line_dets[i:i + ws]
                    nospace_text = "".join(d["text"] for d in window)
                    for pat in nospace_patterns:
                        if pat["regex"].search(nospace_text):
                            x_min = min(d["x"] for d in window)
                            y_min = min(d["y"] for d in window)
                            x_max = max(d["x"] + d["w"] for d in window)
                            y_max = max(d["y"] + d["h"] for d in window)
                            match_key = (x_min, y_min, x_max, y_max, pat["label"])
                            if match_key not in seen_multiword:
                                seen_multiword.add(match_key)
                                matches.append({
                                    "x": x_min,
                                    "y": y_min,
                                    "w": x_max - x_min,
                                    "h": y_max - y_min,
                                    "label": pat["label"],
                                    "matched_text": nospace_text,
                                })

    return matches


def _enrich_detections_with_line_keys(image: Image.Image) -> list[dict]:
    """Run OCR with full layout data so we can group by line reliably.

    Returns ALL detections (no confidence filter) so callers can decide
    which to use based on their own criteria.
    """
    if pytesseract is None:
        return []
    try:
        data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
    except Exception:
        return []

    detections = []
    n = len(data["text"])
    for i in range(n):
        text = data["text"][i].strip()
        conf = int(data["conf"][i]) if data["conf"][i] != "-1" else -1
        if not text or conf < 0:
            continue
        detections.append({
            "text": text,
            "x": data["left"][i],
            "y": data["top"][i],
            "w": data["width"][i],
            "h": data["height"][i],
            "confidence": conf,
            "_line_key": (
                data["page_num"][i],
                data["block_num"][i],
                data["par_num"][i],
                data["line_num"][i],
            ),
        })
    return detections


def _detect_dark_strips(image: Image.Image, strip_height: int = 50,
                        brightness_threshold: int = 80) -> list[tuple[int, int, int, int]]:
    """Detect dark horizontal strips at the top/bottom of an image.

    Returns list of (x, y, w, h) regions that are dark (e.g. navbars).
    """
    import numpy as np
    arr = np.array(image.convert("RGB"))
    h, w = arr.shape[:2]
    strips = []

    for y_start, y_end in [(0, min(strip_height, h)),
                           (max(0, h - strip_height), h)]:
        region = arr[y_start:y_end]
        mean_brightness = region.mean()
        if mean_brightness < brightness_threshold:
            strips.append((0, y_start, w, y_end - y_start))

    return strips


def _ocr_inverted_regions(image: Image.Image,
                          regions: list[tuple[int, int, int, int]]) -> list[dict]:
    """Run OCR on inverted crops of dark regions (e.g. navbars).

    Returns detections with coordinates mapped back to the full image.
    """
    if pytesseract is None or not regions:
        return []

    from PIL import ImageOps
    detections = []
    for rx, ry, rw, rh in regions:
        crop = image.crop((rx, ry, rx + rw, ry + rh)).convert("RGB")
        inverted = ImageOps.invert(crop)
        try:
            data = pytesseract.image_to_data(inverted, output_type=pytesseract.Output.DICT)
        except Exception:
            continue

        n = len(data["text"])
        for i in range(n):
            text = data["text"][i].strip()
            conf = int(data["conf"][i]) if data["conf"][i] != "-1" else -1
            if not text or conf < 0:
                continue
            detections.append({
                "text": text,
                "x": data["left"][i] + rx,
                "y": data["top"][i] + ry,
                "w": data["width"][i],
                "h": data["height"][i],
                "confidence": conf,
                "_line_key": (
                    0,  # page
                    data["block_num"][i],
                    data["par_num"][i],
                    data["line_num"][i],
                ),
            })
    return detections


# ── High-entropy detection ──────────────────────────────────────────────────


def _shannon_entropy(text: str) -> float:
    """Calculate Shannon entropy (bits per character) of a string."""
    if not text:
        return 0.0
    freq: dict[str, int] = {}
    for ch in text:
        freq[ch] = freq.get(ch, 0) + 1
    length = len(text)
    return -sum((c / length) * math.log2(c / length) for c in freq.values())


def detect_high_entropy(
    detections: list[dict],
    min_length: int = 8,
    threshold: float = 3.5,
    already_matched_coords: set[tuple] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Flag OCR detections that look like secrets: high entropy, long enough.

    Skips detections already matched by pattern-based rules (by coordinate).
    Also skips common false positives like URLs, dates, and plain words.

    Returns (matches, near_misses) where near_misses are items within 0.5
    bits of the threshold — useful for user review.
    """
    already = already_matched_coords or set()
    matches = []
    near_misses = []
    near_miss_floor = threshold - 0.5
    # Tokens that are obviously not secrets
    _skip_prefixes = ("http://", "https://", "www.")

    for d in detections:
        coord = (d["x"], d["y"], d["w"], d["h"])
        if coord in already:
            continue
        text = d["text"].strip().strip("'\"`,.:;()[]{}")
        if len(text) < min_length:
            continue
        if any(text.lower().startswith(p) for p in _skip_prefixes):
            continue
        # Skip pure-numeric (already caught by account-id patterns)
        if text.replace("-", "").replace(".", "").isdigit():
            continue
        # Skip simple words (all-alpha, lowercase or titlecase)
        if text.isalpha() and (text.islower() or text.istitle()):
            continue
        entropy = _shannon_entropy(text)
        entry = {
            "x": d["x"],
            "y": d["y"],
            "w": d["w"],
            "h": d["h"],
            "label": "high-entropy",
            "matched_text": d["text"],
            "entropy": round(entropy, 2),
        }
        if entropy >= threshold:
            matches.append(entry)
        elif entropy >= near_miss_floor:
            entry["label"] = "near-threshold"
            near_misses.append(entry)
    return matches, near_misses


# ── Region merging ──────────────────────────────────────────────────────────


def merge_overlapping_regions(regions: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """Merge overlapping or adjacent rectangles.

    Each region is (x, y, w, h). Returns merged list.
    """
    if not regions:
        return []

    # Convert to (x1, y1, x2, y2) for easier merging
    rects = [(x, y, x + w, y + h) for x, y, w, h in regions]
    merged = True
    while merged:
        merged = False
        new_rects = []
        used = set()
        for i in range(len(rects)):
            if i in used:
                continue
            x1, y1, x2, y2 = rects[i]
            for j in range(i + 1, len(rects)):
                if j in used:
                    continue
                bx1, by1, bx2, by2 = rects[j]
                # Check overlap
                if x1 <= bx2 and x2 >= bx1 and y1 <= by2 and y2 >= by1:
                    x1 = min(x1, bx1)
                    y1 = min(y1, by1)
                    x2 = max(x2, bx2)
                    y2 = max(y2, by2)
                    used.add(j)
                    merged = True
            new_rects.append((x1, y1, x2, y2))
            used.add(i)
        rects = new_rects

    return [(x1, y1, x2 - x1, y2 - y1) for x1, y1, x2, y2 in rects]


# ── Pixelation ──────────────────────────────────────────────────────────────


def pixelate_region(image: Image.Image, x: int, y: int, w: int, h: int, block_size: int) -> Image.Image:
    """Irreversibly pixelate a rectangular region of the image.

    Crops the region, downscales to block_size granularity, then upscales
    with NEAREST interpolation. The original pixel data is destroyed.
    """
    # Clamp to image bounds
    img_w, img_h = image.size
    x = max(0, x)
    y = max(0, y)
    w = min(w, img_w - x)
    h = min(h, img_h - y)

    if w <= 0 or h <= 0:
        return image

    region = image.crop((x, y, x + w, y + h))

    # Downscale to tiny size then upscale with NEAREST (blocky, irreversible)
    small_w = max(1, w // block_size)
    small_h = max(1, h // block_size)
    small = region.resize((small_w, small_h), Image.Resampling.BILINEAR)
    pixelated = small.resize((w, h), Image.Resampling.NEAREST)

    image.paste(pixelated, (x, y))
    return image


# ── Core censoring logic ────────────────────────────────────────────────────


def censor_image(
    src_path: Path,
    dst_path: Path,
    censor_cfg: dict,
    patterns: list[dict],
    fixed_regions: list[list[int]] | None = None,
    dry_run: bool = False,
) -> dict:
    """Censor a single image. Returns a log entry dict."""
    block_size = censor_cfg.get("pixelate_block_size", 15)
    padding = censor_cfg.get("padding", 5)
    min_confidence = censor_cfg.get("min_confidence", 40)

    image = Image.open(src_path).convert("RGB")

    # ── OCR detection & pattern matching ──
    # Two-pass approach:
    #   1. Confident detections (>= min_confidence): full multiword matching
    #   2. Low-confidence detections (< min_confidence): single-word pattern
    #      matching only — catches sensitive text OCR'd with low confidence
    #      (e.g. the AWS role bar) without introducing multiword noise.
    entropy_min_length = censor_cfg.get("entropy_min_length", 8)
    entropy_threshold = censor_cfg.get("entropy_threshold", 3.5)

    ocr_matches = []
    all_detections = []
    if pytesseract is not None:
        all_detections = _enrich_detections_with_line_keys(image)

        # Extra OCR pass on dark strips (navbars) with inverted colors
        dark_strips = _detect_dark_strips(image)
        if dark_strips:
            inverted_dets = _ocr_inverted_regions(image, dark_strips)
            all_detections.extend(inverted_dets)

    if patterns and all_detections:
        confident = [d for d in all_detections if d["confidence"] >= min_confidence]
        low_conf = [d for d in all_detections if d["confidence"] < min_confidence]

        ocr_matches = match_detections_multiword(confident, patterns)
        if low_conf:
            ocr_matches.extend(match_detections(low_conf, patterns))

    # 3. High-entropy pass on ALL detections (catches partial UUIDs,
    #    base64 tokens, and other random-looking strings)
    near_misses = []
    if all_detections and entropy_threshold > 0:
        already = {(m["x"], m["y"], m["w"], m["h"]) for m in ocr_matches}
        entropy_matches, near_misses = detect_high_entropy(
            all_detections, entropy_min_length, entropy_threshold, already
        )
        ocr_matches.extend(entropy_matches)

    # ── Build final region list (x, y, w, h) with padding ──
    regions = []
    match_details = []

    for m in ocr_matches:
        regions.append((
            m["x"] - padding,
            m["y"] - padding,
            m["w"] + padding * 2,
            m["h"] + padding * 2,
        ))
        match_details.append({
            "type": "ocr_pattern",
            "label": m["label"],
            "matched_text": m["matched_text"],
            "region": [m["x"], m["y"], m["w"], m["h"]],
        })

    if fixed_regions:
        for r in fixed_regions:
            if len(r) == 4:
                regions.append(tuple(r))
                match_details.append({
                    "type": "fixed_region",
                    "region": r,
                })

    if not regions:
        return {
            "file": str(src_path),
            "status": "clean",
            "regions_censored": 0,
            "details": [],
            "near_misses": [{"text": m["matched_text"], "entropy": m["entropy"]} for m in near_misses],
        }

    # ── Merge overlapping regions ──
    merged = merge_overlapping_regions(regions)

    if dry_run:
        return {
            "file": str(src_path),
            "status": "dry_run",
            "regions_censored": len(merged),
            "details": match_details,
            "near_misses": [{"text": m["matched_text"], "entropy": m["entropy"]} for m in near_misses],
        }

    # ── Apply pixelation ──
    for x, y, w, h in merged:
        pixelate_region(image, x, y, w, h, block_size)

    # ── Save ──
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(str(dst_path))

    return {
        "file": str(src_path),
        "output": str(dst_path),
        "status": "censored",
        "regions_censored": len(merged),
        "details": match_details,
        "near_misses": [{"text": m["matched_text"], "entropy": m["entropy"]} for m in near_misses],
    }


# ── Folder-mode processing (no manifest) ───────────────────────────────────


def process_folder(
    folder: Path,
    output_dir: Path,
    censor_cfg: dict,
    skip_existing: bool = False,
    dry_run: bool = False,
) -> list[dict]:
    """Process all PNG images in a folder (flat or nested) without manifest context.

    Only global patterns are applied (no system context available).
    """
    patterns = compile_patterns(
        censor_cfg.get("global_patterns", []),
        censor_cfg.get("global_strings", []),
    )
    images = sorted(folder.rglob("*.png"))

    if not images:
        print(f"No PNG files found in {folder}")
        return []

    print(f"Found {len(images)} images in {folder}")
    if not patterns:
        print("  [WARN] No global patterns configured — only fixed regions would apply")

    log_entries = []
    for img_path in images:
        rel = img_path.relative_to(folder)
        dst = output_dir / rel

        if skip_existing and dst.exists():
            print(f"  [SKIP] Already exists: {rel}")
            continue

        entry = censor_image(img_path, dst, censor_cfg, patterns, dry_run=dry_run)
        status = entry["status"]
        count = entry["regions_censored"]
        tag = {"censored": "CENSOR", "clean": "CLEAN", "dry_run": "DRY"}.get(status, status.upper())
        print(f"  [{tag}] {rel} ({count} regions)")

        for nm in entry.get("near_misses", []):
            print(f"         ⚠ near-threshold (entropy {nm['entropy']:.2f}): {nm['text']}")

        log_entries.append(entry)

    return log_entries


# ── Evidence-mode processing (with manifest) ───────────────────────────────


def process_evidence(
    evidence_dir: Path,
    censor_cfg: dict,
    systems_cfg: dict,
    source: str = "timestamped",
    output_dir: Path | None = None,
    skip_existing: bool = False,
    dry_run: bool = False,
) -> list[dict]:
    """Process evidence using manifest.json for system-aware censoring.

    Reads from the 'timestamped/' subfolder by default (or 'source' override).
    Outputs to 'censored/' subfolder.
    """
    requested_dir = evidence_dir
    manifest, evidence_dir = load_manifest(evidence_dir)
    system_filter = requested_dir.name if evidence_dir != requested_dir else None

    source_dir = evidence_dir / source
    if not source_dir.is_dir():
        # No timestamped folder: images were timestamped in place, or not timestamped yet
        print(f"  Source folder '{source}' not found, using the images in {evidence_dir.name}/")
        source_dir = evidence_dir

    # The manifest only lists the latest capture run; include every image on disk.
    output_folders = {"censored", "dom-censored", "timestamped"}
    listed = {str(Path(e.get("file_path", ""))) for e in manifest}
    unlisted = 0
    for png in sorted(source_dir.rglob("*.png")):
        rel = png.relative_to(source_dir)
        parts = rel.parts
        if parts[0] in output_folders or str(rel) in listed:
            continue
        system = parts[0] if len(parts) > 1 else "unknown"
        if system_filter and system != system_filter:
            continue
        manifest.append({
            "system": system,
            "file_name": png.stem,
            "file_path": str(rel),
        })
        unlisted += 1
    if not manifest:
        print("No manifest entries and no PNG files found.")
        return []
    if unlisted:
        print(f"  Added {unlisted} image(s) found on disk but missing from manifest.json")

    if output_dir is None:
        output_dir = evidence_dir / "censored"

    # ── Compile patterns ──
    global_patterns = compile_patterns(
        censor_cfg.get("global_patterns", []),
        censor_cfg.get("global_strings", []),
    )
    system_pattern_cache: dict[str, list[dict]] = {}

    print(f"Processing {len(manifest)} evidence items from {source_dir}")
    if dry_run:
        print("  (dry run — no files will be written)")

    log_entries = []
    processed = 0
    skipped = 0
    clean = 0
    failed = 0

    for entry in manifest:
        system_name = entry.get("system", "unknown")
        file_name = entry.get("file_name", "")
        file_path = entry.get("file_path", "")

        src = source_dir / file_path
        dst = output_dir / file_path

        if not src.exists():
            # Try raw evidence as fallback
            src = evidence_dir / file_path
            if not src.exists():
                print(f"  [SKIP] Source not found: {file_path}")
                failed += 1
                continue

        if skip_existing and dst.exists():
            print(f"  [SKIP] Already exists: {file_path}")
            skipped += 1
            continue

        # ── Build pattern list for this image ──
        # 1. Global patterns (always)
        img_patterns = list(global_patterns)

        # 2. System patterns (from censor config)
        if system_name not in system_pattern_cache:
            sys_patterns = censor_cfg.get("system_patterns", {}).get(system_name, [])
            sys_strings = censor_cfg.get("system_strings", {}).get(system_name, [])
            system_pattern_cache[system_name] = compile_patterns(sys_patterns, sys_strings)
        img_patterns.extend(system_pattern_cache[system_name])

        # 3. Per-evidence patterns (from systems config)
        ev_cfg = find_evidence_config(systems_cfg, system_name, file_name)
        ev_patterns = []
        if ev_cfg:
            ev_patterns = compile_patterns(
                ev_cfg.get("censor_patterns", []),
                ev_cfg.get("censor_strings", []),
            )
        img_patterns.extend(ev_patterns)

        # 4. Fixed regions (from systems config + censor system_regions)
        fixed_regions = list(ev_cfg.get("censor_regions", []) if ev_cfg else [])
        sys_regions = censor_cfg.get("system_regions", {}).get(system_name, [])
        fixed_regions.extend(sys_regions)

        # ── Censor ──
        try:
            result = censor_image(src, dst, censor_cfg, img_patterns, fixed_regions, dry_run)
            result["system"] = system_name
            result["file_name"] = file_name
            result["evidence_path"] = file_path

            status = result["status"]
            count = result["regions_censored"]
            tag = {"censored": "CENSOR", "clean": "CLEAN", "dry_run": "DRY"}.get(status, status.upper())
            print(f"  [{tag}] {file_path} ({count} regions)")

            for nm in result.get("near_misses", []):
                print(f"         ⚠ near-threshold (entropy {nm['entropy']:.2f}): {nm['text']}")

            if status == "clean":
                clean += 1
            else:
                processed += 1
            log_entries.append(result)

        except Exception as e:
            print(f"  [FAIL] {file_path} — {e}")
            log_entries.append({
                "file": str(src),
                "system": system_name,
                "file_name": file_name,
                "evidence_path": file_path,
                "status": "failed",
                "error": str(e),
            })
            failed += 1

    print(f"\nCensored {processed}/{len(manifest)} images.")
    if clean:
        print(f"{clean} clean (no patterns matched).")
    if skipped:
        print(f"{skipped} skipped (already exist).")
    if failed:
        print(f"{failed} failed — see errors above.")
    print(f"Output: {output_dir}")

    return log_entries


# ── Log writing ─────────────────────────────────────────────────────────────


def write_censor_log(output_dir: Path, entries: list[dict], dry_run: bool = False):
    """Write censor_log.json to the output directory."""
    log = {
        "censored_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
        "total_images": len(entries),
        "censored": sum(1 for e in entries if e.get("status") == "censored"),
        "clean": sum(1 for e in entries if e.get("status") == "clean"),
        "failed": sum(1 for e in entries if e.get("status") == "failed"),
        "entries": entries,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / "censor_log.json"
    with open(log_path, "w") as f:
        json.dump(log, f, indent=2)
    print(f"Log: {log_path}")


# ── CLI ─────────────────────────────────────────────────────────────────────


def main():
    censor_cfg = load_censor_config()

    parser = argparse.ArgumentParser(
        description="Censor sensitive data in compliance evidence screenshots",
    )
    parser.add_argument(
        "evidence_dir",
        nargs="?",
        help="Path to the evidence output directory (e.g., evidence/2026-04-09)",
    )
    parser.add_argument(
        "--folder",
        metavar="DIR",
        help="Process all PNGs in a folder (no manifest needed)",
    )
    parser.add_argument(
        "--source",
        default="timestamped",
        help="Source subfolder within evidence dir (default: timestamped)",
    )
    parser.add_argument(
        "--output",
        metavar="DIR",
        help="Custom output directory (default: <evidence_dir>/censored)",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip images that already have a censored version",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be censored without writing files",
    )
    parser.add_argument(
        "--config",
        metavar="FILE",
        help="Path to config.yaml (default: auto-detect)",
    )
    args = parser.parse_args()

    if args.config:
        censor_cfg = load_censor_config(Path(args.config))

    config_path = Path(args.config) if args.config else None

    if pytesseract is None:
        print("Warning: pytesseract not installed. OCR-based censoring disabled.")
        print("Install with: pip install pytesseract")
        print("Also ensure Tesseract is installed: brew install tesseract\n")

    # ── Folder mode ──
    if args.folder:
        folder = Path(args.folder)
        if not folder.is_dir():
            print(f"Error: directory not found: {folder}")
            sys.exit(1)
        output_dir = Path(args.output) if args.output else folder / "censored"
        entries = process_folder(folder, output_dir, censor_cfg, args.skip_existing, args.dry_run)
        if entries:
            write_censor_log(output_dir, entries, args.dry_run)
        return

    # ── Evidence mode ──
    if not args.evidence_dir:
        parser.error("Either evidence_dir or --folder is required")

    evidence_dir = Path(args.evidence_dir)
    if not evidence_dir.is_dir():
        print(f"Error: directory not found: {evidence_dir}")
        sys.exit(1)

    systems_cfg = load_systems_config(config_path)
    output_dir = Path(args.output) if args.output else None

    entries = process_evidence(
        evidence_dir,
        censor_cfg,
        systems_cfg,
        source=args.source,
        output_dir=output_dir,
        skip_existing=args.skip_existing,
        dry_run=args.dry_run,
    )
    if entries:
        write_censor_log(output_dir or evidence_dir / "censored", entries, args.dry_run)


if __name__ == "__main__":
    main()
