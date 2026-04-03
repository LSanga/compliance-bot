#!/usr/bin/env python3
"""
Compliance Evidence Screenshot Bot

Automates capturing full-page screenshots of web consoles (AWS, GitLab, Jira, etc.)
for compliance audits (SOC2, ISO27001, etc.).

Launches a headed browser per system, waits for the user to complete SSO login,
then captures all configured evidence pages.
"""

import argparse
import http.cookiejar
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

# ── Configuration ────────────────────────────────────────────────────────────
# Set to False to save screenshots directly under the output dir without a date subfolder.
USE_DATE_FOLDER = True

# Default seconds to wait after page load before taking a screenshot.
DEFAULT_DELAY = 3

# Default maximum concurrent browser tabs per system.
DEFAULT_MAX_TABS = 3

# Page load timeout in milliseconds.
PAGE_TIMEOUT_MS = 60_000

# Default number of retries when an evidence capture fails.
DEFAULT_RETRIES = 2
# ─────────────────────────────────────────────────────────────────────────────


def load_config(config_path: str) -> dict:
    """Load and validate the YAML configuration file."""
    path = Path(config_path)
    if not path.exists():
        print(f"Error: config file not found: {config_path}")
        sys.exit(1)

    with open(path, "r") as f:
        config = yaml.safe_load(f)

    if not config or "systems" not in config:
        print("Error: config must contain a top-level 'systems' key.")
        sys.exit(1)

    # Validate each system and its evidence entries
    for system_name, system in config["systems"].items():
        # Skip validation for disabled systems
        if system.get("disabled"):
            continue
        if "evidence" not in system or not system["evidence"]:
            print(f"Error: system '{system_name}' has no evidence entries.")
            sys.exit(1)
        for i, item in enumerate(system["evidence"]):
            for field in ("url", "file_name", "description"):
                if field not in item:
                    print(
                        f"Error: evidence #{i + 1} in '{system_name}' is missing '{field}'."
                    )
                    sys.exit(1)

    return config


def resolve_profile(config: dict, profile_name: str) -> list[str]:
    """Resolve a profile name to a list of system names."""
    profiles = config.get("profiles", {})
    if profile_name not in profiles:
        available = ", ".join(profiles.keys()) if profiles else "(none defined)"
        print(f"Error: unknown profile '{profile_name}'. Available: {available}")
        sys.exit(1)
    return profiles[profile_name]["systems"]


def detect_system_from_har(har_path: str, systems: dict) -> str | None:
    """Detect which configured system a HAR file belongs to by matching domains.

    Extracts domains from HAR request URLs and matches them against the
    evidence URLs configured for each system. Returns the system name with
    the most domain overlap, or None if no match is found.
    """
    from urllib.parse import urlparse

    har_file = Path(har_path)
    if not har_file.exists():
        return None
    try:
        raw = har_file.read_text(encoding="utf-8", errors="replace")
        har = json.loads(raw)
    except (json.JSONDecodeError, OSError):
        return None

    # Collect unique hostnames from HAR entries
    har_domains = set()
    for entry in har.get("log", {}).get("entries", []):
        url = entry.get("request", {}).get("url", "")
        try:
            host = urlparse(url).hostname
            if host:
                har_domains.add(host.lower())
        except Exception:
            continue

    if not har_domains:
        return None

    # Score each system by how many of its evidence domains appear in the HAR
    best_system = None
    best_score = 0
    for sys_name, sys_cfg in systems.items():
        if sys_cfg.get("disabled"):
            continue
        sys_domains = set()
        for item in sys_cfg.get("evidence", []):
            try:
                host = urlparse(item["url"]).hostname
                if host:
                    sys_domains.add(host.lower())
            except Exception:
                continue
        overlap = len(har_domains & sys_domains)
        if overlap > best_score:
            best_score = overlap
            best_system = sys_name

    return best_system


def import_cookies_to_session(cookies_file: str, system_name: str, output_dir: str) -> str:
    """Import cookies from a HAR file (Firefox DevTools export) into a Playwright session JSON.

    To export: open Firefox DevTools → Network tab → record page load → gear icon → Save All As HAR.
    Also supports Firefox cookie txt files as fallback.

    Returns the path to the generated session JSON file.
    """
    cookies_path = Path(cookies_file)
    if not cookies_path.exists():
        print(f"Error: cookie file not found: {cookies_file}")
        sys.exit(1)

    pw_cookies = []
    raw = cookies_path.read_text(encoding="utf-8", errors="replace")

    # Detect format: HAR (JSON) vs Firefox txt
    if raw.lstrip().startswith("{"):
        # HAR format
        har = json.loads(raw)
        seen = set()
        for entry in har.get("log", {}).get("entries", []):
            # Extract domain from request URL for cookies missing domain
            request_url = entry.get("request", {}).get("url", "")
            try:
                from urllib.parse import urlparse
                parsed = urlparse(request_url)
                request_domain = parsed.hostname or ""
            except Exception:
                request_domain = ""

            for cookie in entry.get("request", {}).get("cookies", []):
                domain = cookie.get("domain", "") or request_domain
                path = cookie.get("path", "/") or "/"
                key = (cookie["name"], domain, path)
                if key in seen:
                    continue
                seen.add(key)
                pw_cookie = {
                    "name": cookie["name"],
                    "value": cookie.get("value", ""),
                    "domain": domain,
                    "path": path,
                    "httpOnly": cookie.get("httpOnly", False),
                    "secure": cookie.get("secure", False),
                    "sameSite": cookie.get("sameSite", "Lax"),
                }
                if cookie.get("expires"):
                    try:
                        from email.utils import parsedate_to_datetime
                        pw_cookie["expires"] = int(parsedate_to_datetime(cookie["expires"]).timestamp())
                    except Exception:
                        pass
                pw_cookies.append(pw_cookie)
    else:
        # Firefox cookie txt fallback
        jar = http.cookiejar.MozillaCookieJar()
        jar.load(str(cookies_path), ignore_discard=True, ignore_expires=True)
        for cookie in jar:
            pw_cookie = {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain,
                "path": cookie.path or "/",
                "httpOnly": bool(cookie.has_nonstandard_attr("HttpOnly")),
                "secure": bool(cookie.secure),
                "sameSite": "Lax",
            }
            if cookie.expires:
                pw_cookie["expires"] = cookie.expires
            pw_cookies.append(pw_cookie)

    # Filter out cookies with no domain (Playwright requires domain or url)
    pw_cookies = [c for c in pw_cookies if c.get("domain")]

    session = {"cookies": pw_cookies, "origins": []}
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    session_path = out_dir / f"{system_name}.json"
    with open(session_path, "w") as f:
        json.dump(session, f, indent=2)

    print(f"  [{system_name.upper()}] Imported {len(pw_cookies)} cookies -> {session_path}")
    return str(session_path)


def build_output_dir(base: str) -> Path:
    """Build the output directory path, optionally including today's date."""
    output = Path(base)
    if USE_DATE_FOLDER:
        output = output / datetime.now().strftime("%Y-%m-%d")
    return output


# CSS rules to hide cookie/consent banners, keyed by system name.
BANNER_CSS = {
    "aws": '[id^="awsccc"] { display: none !important; } #console-nav-footer-inner { display: none !important; }',
}


def hide_banners(page, system_name: str):
    """Inject a <style> tag to hide cookie/consent banners on the current page."""
    # Match system names that start with a known prefix (e.g. aws-prod -> aws)
    css = BANNER_CSS.get(system_name)
    if not css:
        prefix = system_name.split("-")[0]
        css = BANNER_CSS.get(prefix)
    if not css:
        return
    try:
        page.add_style_tag(content=css)
    except Exception:
        pass


# Common SSO/login URL patterns — if a page lands here after navigation,
# the session cookies weren't enough and we should retry after a brief wait.
_LOGIN_URL_PATTERNS = [
    "login.microsoftonline.com",
    "login.live.com",
    "accounts.google.com/signin",
    "accounts.google.com/ServiceLogin",
    "auth0.com/login",
    "okta.com/login",
    "sso.",
]


def _looks_like_login_redirect(page_url: str, target_url: str) -> bool:
    """Return True if the browser ended up on a login/SSO page instead of the target."""
    from urllib.parse import urlparse
    page_host = urlparse(page_url).hostname or ""
    target_host = urlparse(target_url).hostname or ""
    if page_host == target_host:
        return False
    return any(pat in page_url for pat in _LOGIN_URL_PATTERNS)


def hide_sticky_elements(page):
    """Hide position:fixed/sticky elements that float over full-page screenshots."""
    try:
        page.evaluate("""
            (() => {
                for (const el of document.querySelectorAll('*')) {
                    const style = getComputedStyle(el);
                    if (style.position === 'fixed' || style.position === 'sticky') {
                        el.style.setProperty('position', 'absolute', 'important');
                    }
                }
            })()
        """)
    except Exception:
        pass


def expand_scrollable_containers(page):
    """Expand inner scrollable containers so full_page=True captures everything.

    Many admin UIs (e.g. Okta) use a scrollable inner div instead of body scroll.
    This finds such containers, sets their height to their scrollHeight,
    and walks up the ancestor chain removing height/overflow constraints.
    """
    try:
        page.evaluate("""
            (() => {
                // Hide all scrollbars
                const style = document.createElement('style');
                style.textContent = '*::-webkit-scrollbar { display: none !important; } * { scrollbar-width: none !important; }';
                document.head.appendChild(style);

                // Find actually-scrollable containers (have hidden overflow content)
                const scrollables = [];
                for (const el of document.querySelectorAll('*')) {
                    const s = getComputedStyle(el);
                    const ovY = s.overflowY || s.overflow;
                    if ((ovY === 'auto' || ovY === 'scroll' || ovY === 'hidden') &&
                        el.scrollHeight > el.clientHeight + 10) {
                        scrollables.push(el);
                    }
                }

                // Expand each scrollable container and unconstrain ancestors
                for (const el of scrollables) {
                    const fullH = el.scrollHeight;
                    el.scrollTop = 0;
                    el.style.setProperty('overflow', 'visible', 'important');
                    el.style.setProperty('overflow-y', 'visible', 'important');
                    el.style.setProperty('height', fullH + 'px', 'important');
                    el.style.setProperty('max-height', 'none', 'important');

                    // Walk up ancestors and remove height constraints
                    let parent = el.parentElement;
                    while (parent && parent !== document.documentElement) {
                        const ps = getComputedStyle(parent);
                        const pov = ps.overflowY || ps.overflow;
                        if (pov === 'hidden' || pov === 'auto' || pov === 'scroll' ||
                            ps.maxHeight !== 'none' ||
                            (ps.height && ps.height !== 'auto' &&
                             (ps.height.includes('vh') || ps.height.includes('px')))) {
                            parent.style.setProperty('overflow', 'visible', 'important');
                            parent.style.setProperty('overflow-y', 'visible', 'important');
                            parent.style.setProperty('height', 'auto', 'important');
                            parent.style.setProperty('max-height', 'none', 'important');
                        }
                        parent = parent.parentElement;
                    }
                }

                // Also fix html and body
                document.documentElement.style.setProperty('overflow', 'visible', 'important');
                document.documentElement.style.setProperty('height', 'auto', 'important');
                document.body.style.setProperty('overflow', 'visible', 'important');
                document.body.style.setProperty('height', 'auto', 'important');
            })()
        """)
    except Exception:
        pass


def open_browser(pw, system_name: str, system_config: dict, profile_dir: str | None):
    """Launch a browser and navigate to the login page.

    Returns (page, browser, context, needs_login).
    If a session_file is configured and exists, loads it into the context
    and skips manual login.
    """
    launch_args = {"headless": False, "args": ["--start-maximized", "--no-focus-on-navigate"]}
    session_file = system_config.get("session_file")
    session_path = Path(session_file) if session_file else None
    has_session = session_path and session_path.exists()

    if profile_dir:
        profile_path = Path(profile_dir) / system_name
        profile_path.mkdir(parents=True, exist_ok=True)
        context = pw.chromium.launch_persistent_context(
            str(profile_path), **launch_args, no_viewport=True,
            **(dict(storage_state=str(session_path)) if has_session else {}),
        )
        page = context.pages[0] if context.pages else context.new_page()
        browser = None
    else:
        browser = pw.chromium.launch(**launch_args)
        context = browser.new_context(
            no_viewport=True,
            **(dict(storage_state=str(session_path)) if has_session else {}),
        )
        page = context.new_page()

    login_url = system_config.get("login_url")
    needs_login = False

    if has_session:
        print(f"  [{system_name.upper()}] Session loaded from {session_path}")
        # Warm up the session by navigating to the first evidence URL.
        # This lets SSO redirects (e.g. Microsoft login) complete once,
        # so subsequent concurrent tabs won't race on the SSO flow.
        evidence = system_config.get("evidence", [])
        if evidence:
            warmup_url = evidence[0]["url"]
            print(f"  [{system_name.upper()}] Warming up session...", end="", flush=True)
            try:
                page.goto(warmup_url, timeout=PAGE_TIMEOUT_MS, wait_until="networkidle")
            except PlaywrightTimeout:
                try:
                    page.goto(warmup_url, timeout=PAGE_TIMEOUT_MS, wait_until="load")
                except Exception:
                    pass
            print(f"\r  [{system_name.upper()}] Session ready" + " " * 30)
    elif login_url:
        print(f"  [{system_name.upper()}] Opening login: {login_url}")
        page.goto(login_url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        needs_login = True
    else:
        print(f"  [{system_name.upper()}] Public site — no login needed")

    return page, browser, context, needs_login


def _screenshot_page(page, item, file_path, system_name):
    """Apply capture_mode logic and take the screenshot."""
    if "viewport" in item:
        page.set_viewport_size(item["viewport"])

    # Pre-screenshot interaction: click a single element (e.g. table row to open panel)
    if "click_selector" in item:
        click_sel = item["click_selector"]
        pause = item.get("click_pause", 2)
        try:
            page.wait_for_selector(click_sel, state="visible", timeout=10000)
            el = page.query_selector(click_sel)
            if el:
                el.scroll_into_view_if_needed(timeout=3000)
                el.click()
                print(f"    [click] clicked: {click_sel}")
                time.sleep(pause)
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except PlaywrightTimeout:
                    pass
        except PlaywrightTimeout:
            print(f"    [click] selector not found: {click_sel}")

    # Pre-screenshot interaction: click a selector repeatedly until it disappears
    if "click_all" in item:
        click_sel = item["click_all"]
        pause = item.get("click_all_pause", 2)
        try:
            page.wait_for_selector(click_sel, state="visible", timeout=10000)
        except PlaywrightTimeout:
            print(f"    [click_all] selector not found: {click_sel}")
        clicks = 0
        while True:
            el = page.query_selector(click_sel)
            if not el or not el.is_visible():
                break
            try:
                el.scroll_into_view_if_needed(timeout=3000)
            except Exception:
                pass
            el.click()
            clicks += 1
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PlaywrightTimeout:
                pass
            time.sleep(pause)
        if clicks:
            print(f"    [click_all] clicked {clicks} time(s)")

    capture_mode = item.get("capture_mode", "viewport")

    if capture_mode == "fullpage":
        hide_sticky_elements(page)
        expand_scrollable_containers(page)
        # Targeted expansion of a specific container (e.g. Okta data-list)
        if "expand_selector" in item:
            sel = item["expand_selector"]
            page.evaluate("""
                (selector) => {
                    const el = document.querySelector(selector);
                    if (!el) return;
                    // Expand the element itself
                    el.scrollTop = 0;
                    el.style.setProperty('overflow', 'visible', 'important');
                    el.style.setProperty('overflow-y', 'visible', 'important');
                    el.style.setProperty('height', el.scrollHeight + 'px', 'important');
                    el.style.setProperty('max-height', 'none', 'important');
                    // Walk up and unconstrain every ancestor
                    let p = el.parentElement;
                    while (p && p !== document.documentElement) {
                        p.style.setProperty('overflow', 'visible', 'important');
                        p.style.setProperty('overflow-y', 'visible', 'important');
                        p.style.setProperty('height', 'auto', 'important');
                        p.style.setProperty('max-height', 'none', 'important');
                        p = p.parentElement;
                    }
                    document.documentElement.style.setProperty('overflow', 'visible', 'important');
                    document.documentElement.style.setProperty('height', 'auto', 'important');
                    document.body.style.setProperty('overflow', 'visible', 'important');
                    document.body.style.setProperty('height', 'auto', 'important');
                }
            """, sel)
            print(f"    [expand] targeted: {sel}")
        # Neutralise vh-based heights that cause duplication when viewport grows
        page.evaluate("""
            (() => {
                for (const el of document.querySelectorAll('*')) {
                    const h = el.style.height || getComputedStyle(el).height;
                    if (h && h.includes('vh')) {
                        el.style.setProperty('height', 'auto', 'important');
                    }
                    const mh = el.style.minHeight || getComputedStyle(el).minHeight;
                    if (mh && mh.includes('vh')) {
                        el.style.setProperty('min-height', '0', 'important');
                    }
                }
            })()
        """)
        # Scroll everything to top
        page.evaluate("""
            (() => {
                window.scrollTo(0, 0);
                for (const el of document.querySelectorAll('*')) {
                    if (el.scrollTop > 0) el.scrollTop = 0;
                }
            })()
        """)
        page.wait_for_timeout(500)
        # Measure the true content height after expansion and resize viewport
        content_height = page.evaluate("""
            () => Math.max(
                document.body.scrollHeight,
                document.body.offsetHeight,
                document.documentElement.scrollHeight,
                document.documentElement.offsetHeight,
                ...Array.from(document.querySelectorAll('*')).map(el => {
                    const rect = el.getBoundingClientRect();
                    return rect.top + window.scrollY + rect.height;
                })
            )
        """)
        vp = page.viewport_size or {"width": 1280}
        if content_height > vp.get("height", 720):
            page.set_viewport_size({"width": vp["width"], "height": int(content_height) + 50})
            page.wait_for_timeout(300)
        page.screenshot(path=str(file_path), full_page=True)
    elif isinstance(capture_mode, int):
        vp = page.viewport_size or {"width": 1280}
        page.set_viewport_size({"width": vp["width"], "height": capture_mode})
        page.screenshot(path=str(file_path), full_page=False)
    else:
        page.screenshot(path=str(file_path), full_page=False)


def capture_evidence(
    system_name: str,
    system_config: dict,
    context,
    output_dir: Path,
    delay: int,
    no_overwrite: bool,
) -> list[dict]:
    """Capture evidence screenshots using batched concurrent tabs.

    Opens up to max_tabs pages at once, navigates them all, waits a shared
    delay, then screenshots them in sequence. This avoids paying the delay
    cost per-item and lets pages load while others are being navigated.

    Failed items are retried up to `retries` times (configurable per-system,
    default: DEFAULT_RETRIES).

    Returns a list of log entries (one per evidence item).
    """
    system_dir = output_dir / system_name
    system_dir.mkdir(parents=True, exist_ok=True)
    max_tabs = system_config.get("max_tabs", DEFAULT_MAX_TABS)
    max_retries = system_config.get("retries", DEFAULT_RETRIES)
    # System-level overrides (cascade: CLI default -> system -> evidence)
    system_delay = system_config.get("delay", delay)
    system_timeout_ms = system_config.get("page_timeout", PAGE_TIMEOUT_MS // 1000) * 1000

    print(f"\n{'=' * 60}")
    print(f"  Capturing: {system_name.upper()} (max {max_tabs} concurrent tabs)")
    print(f"{'=' * 60}")

    log_entries = []
    items = system_config["evidence"]

    def _capture_items(items_to_capture: list[dict]) -> list[dict]:
        """Run a single pass of batched capture for the given items."""
        entries = []
        for batch_start in range(0, len(items_to_capture), max_tabs):
            batch = items_to_capture[batch_start:batch_start + max_tabs]
            loaded_pages = []  # (page, item, entry, file_path)

            # ── Open tabs and navigate ───────────────────────────────────
            for item in batch:
                entry = {
                    "system": system_name,
                    "file_name": item["file_name"],
                    "description": item["description"],
                    "category": item.get("category"),
                    "url": item["url"],
                    "status": "failed",
                    "error": None,
                    "file_path": None,
                    "captured_at": None,
                }

                file_path = system_dir / f"{item['file_name']}.png"

                # Skip if --no-overwrite and file exists
                if no_overwrite and file_path.exists():
                    entry["status"] = "skipped"
                    entry["file_path"] = str(file_path.relative_to(output_dir))
                    print(f"  [SKIP]  {item['file_name']} — already exists")
                    entries.append(entry)
                    continue

                page = context.new_page()
                try:
                    # Per-evidence timeout (seconds) -> system -> global default
                    timeout_ms = item.get("page_timeout", system_timeout_ms // 1000) * 1000

                    print(f"  [....] Loading: {item['file_name']}", end="", flush=True)
                    try:
                        page.goto(item["url"], timeout=timeout_ms, wait_until="networkidle")
                    except PlaywrightTimeout:
                        page.goto(item["url"], timeout=timeout_ms, wait_until="load")

                    # If the page was redirected to a login/SSO page, wait for
                    # another tab's SSO flow to complete and retry once.
                    if _looks_like_login_redirect(page.url, item["url"]):
                        print(f"\r  [SSO]   {item['file_name']} — redirected to login, retrying...", flush=True)
                        page.wait_for_timeout(3000)
                        try:
                            page.goto(item["url"], timeout=timeout_ms, wait_until="networkidle")
                        except PlaywrightTimeout:
                            page.goto(item["url"], timeout=timeout_ms, wait_until="load")

                    if "wait_for_selector" in item:
                        page.wait_for_selector(item["wait_for_selector"], timeout=timeout_ms)

                    # Pre-capture interaction: type text into a field and press Enter
                    if "type_text" in item:
                        selector = item.get("type_selector", "input")
                        page.wait_for_selector(selector, timeout=timeout_ms)
                        page.fill(selector, item["type_text"])
                        page.press(selector, "Enter")
                        page.wait_for_load_state("networkidle")

                    hide_banners(page, system_name)
                    loaded_pages.append((page, item, entry, file_path))
                    print(f"\r  [LOAD]  {item['file_name']:<50}")

                except PlaywrightTimeout:
                    entry["error"] = "Timed out loading page"
                    print(f"\r  [FAIL]  {item['file_name']} — timed out")
                    entries.append(entry)
                    page.close()
                except Exception as e:
                    entry["error"] = str(e)
                    print(f"\r  [FAIL]  {item['file_name']} — {e}")
                    entries.append(entry)
                    page.close()

            if not loaded_pages:
                continue

            # ── Shared delay — all pages in the batch loaded in parallel ─
            max_batch_delay = max(item.get("delay", system_delay) for _, item, _, _ in loaded_pages)
            time.sleep(max_batch_delay)

            # ── Screenshot all loaded pages ──────────────────────────────
            for page, item, entry, file_path in loaded_pages:
                try:
                    _screenshot_page(page, item, file_path, system_name)

                    now = datetime.now(timezone.utc).isoformat()
                    entry["status"] = "success"
                    entry["file_path"] = str(file_path.relative_to(output_dir))
                    entry["captured_at"] = now
                    print(f"  [OK]    {item['file_name']}")

                except Exception as e:
                    entry["error"] = str(e)
                    print(f"  [FAIL]  {item['file_name']} — {e}")
                finally:
                    entries.append(entry)
                    page.close()

        return entries

    # ── Initial capture pass ─────────────────────────────────────────
    log_entries = _capture_items(items)

    # ── Retry failed items ───────────────────────────────────────────
    for attempt in range(1, max_retries + 1):
        failed_names = {e["file_name"] for e in log_entries if e["status"] == "failed"}
        if not failed_names:
            break
        retry_items = [item for item in items if item["file_name"] in failed_names]
        print(f"\n  ↻ Retry {attempt}/{max_retries} for {len(retry_items)} failed item(s)...")
        retry_entries = _capture_items(retry_items)

        # Replace failed entries with retry results
        retry_results = {e["file_name"]: e for e in retry_entries}
        log_entries = [
            retry_results.pop(e["file_name"]) if e["file_name"] in retry_results else e
            for e in log_entries
        ]

    # ── Per-system recap ─────────────────────────────────────────
    succeeded = sum(1 for e in log_entries if e["status"] == "success")
    skipped = sum(1 for e in log_entries if e["status"] == "skipped")
    failed = sum(1 for e in log_entries if e["status"] == "failed")
    total = len(log_entries)
    print(f"\n  {system_name.upper()} done: {succeeded}/{total} captured", end="")
    if skipped:
        print(f"  |  {skipped} skipped", end="")
    if failed:
        print(f"  |  {failed} failed", end="")
    print()

    return log_entries


def filter_evidence(system_config: dict, categories: list[str] | None,
                    indices: list[int] | None = None) -> list[dict]:
    """Return evidence items matching category and/or index filters."""
    items = system_config["evidence"]
    if indices is not None:
        items = [items[i] for i in indices if i < len(items)]
    if categories:
        categories_lower = [c.lower() for c in categories]
        items = [it for it in items if it.get("category", "").lower() in categories_lower]
    return items


def run_dry(config: dict, output_dir: Path, systems_filter: list[str] | None,
            categories_filter: list[str] | None,
            evidence_index_filter: dict[str, list[int]] | None = None):
    """Print what would be captured without launching a browser."""
    print(f"\n[DRY RUN] Output directory: {output_dir}")
    print(f"[DRY RUN] Date folder: {'ON' if USE_DATE_FOLDER else 'OFF'}\n")

    total = 0
    for system_name, system in config["systems"].items():
        if system.get("disabled"):
            continue
        if systems_filter and system_name not in systems_filter:
            continue
        idx_filter = (evidence_index_filter or {}).get(system_name)
        items = filter_evidence(system, categories_filter, idx_filter)
        if not items:
            continue
        login_label = system.get('login_url') or 'public site'
        print(f"  {system_name.upper()} (login: {login_label})")
        for item in items:
            file_path = output_dir / system_name / f"{item['file_name']}.png"
            print(f"    - {item['file_name']}")
            print(f"      URL: {item['url']}")
            print(f"      Description: {item['description']}")
            if item.get("category"):
                print(f"      Category: {item['category']}")
            print(f"      File: {file_path}")
            total += 1
        print()

    print(f"  Total evidence items: {total}")


def main():
    parser = argparse.ArgumentParser(
        description="Compliance Evidence Screenshot Bot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to YAML config file (default: config.yaml)",
    )
    parser.add_argument(
        "--output",
        default="evidence",
        help="Base output directory (default: evidence)",
    )
    parser.add_argument(
        "--systems",
        nargs="+",
        metavar="NAME",
        help="Only capture specific systems (e.g., --systems aws gitlab)",
    )
    parser.add_argument(
        "--categories",
        nargs="+",
        metavar="CAT",
        help="Only capture evidence matching these categories (e.g., --categories Encryption Monitoring)",
    )
    parser.add_argument(
        "--delay",
        type=int,
        default=DEFAULT_DELAY,
        help=f"Seconds to wait after page load before screenshot (default: {DEFAULT_DELAY})",
    )
    parser.add_argument(
        "--profile-dir",
        metavar="DIR",
        help="Directory to store persistent browser profiles (enables session reuse)",
    )
    parser.add_argument(
        "--no-overwrite",
        action="store_true",
        help="Skip evidence items whose screenshot file already exists",
    )
    parser.add_argument(
        "--save-session",
        metavar="DIR",
        help="Save browser session state (cookies) per system to this directory after login",
    )
    parser.add_argument(
        "--profile",
        metavar="NAME",
        help="Use a named profile from config to select systems (e.g., --profile security)",
    )
    parser.add_argument(
        "--import-cookies",
        nargs=2,
        metavar=("SYSTEM", "FILE"),
        action="append",
        help=(
            "Import cookies from a HAR file or Firefox cookie txt for a system.\n"
            "Can be repeated. Example: --import-cookies sharepoint site.har\n"
            "To export a HAR: open Firefox DevTools → Network tab →\n"
            "reload the page → gear icon (⚙) → Save All As HAR."
        ),
    )
    parser.add_argument(
        "--evidence-filter",
        nargs="+",
        metavar="SYS:IDX,IDX",
        help="Only capture specific evidence indices per system (e.g., --evidence-filter okta:0,2 aws-prod:1)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be captured without launching a browser",
    )
    args = parser.parse_args()

    # Parse --evidence-filter into {system_name: [indices]}
    evidence_index_filter: dict[str, list[int]] = {}
    if args.evidence_filter:
        for token in args.evidence_filter:
            sys_part, _, idx_part = token.partition(":")
            if sys_part and idx_part:
                evidence_index_filter[sys_part] = [int(i) for i in idx_part.split(",") if i.isdigit()]

    config = load_config(args.config)
    output_dir = build_output_dir(args.output)

    # ── Import cookies if requested ──────────────────────────────────
    if args.import_cookies:
        session_dir = Path("sessions")
        for system_name, cookie_file in args.import_cookies:
            if system_name not in config["systems"]:
                print(f"Warning: system '{system_name}' not in config, importing anyway.")
            session_path = import_cookies_to_session(cookie_file, system_name, str(session_dir))
            # Auto-set session_file on the system so login is skipped
            if system_name in config["systems"]:
                config["systems"][system_name]["session_file"] = session_path

    # ── Resolve profile to system list ───────────────────────────────
    systems_filter = args.systems
    if args.profile:
        profile_systems = resolve_profile(config, args.profile)
        if systems_filter:
            # --profile + --systems: intersect
            systems_filter = [s for s in systems_filter if s in profile_systems]
        else:
            systems_filter = profile_systems
        print(f"  Profile '{args.profile}': {', '.join(systems_filter)}")

    if args.dry_run:
        run_dry(config, output_dir, systems_filter, args.categories, evidence_index_filter)
        return

    # Determine which systems to process
    systems_to_run = {}
    for name, cfg in config["systems"].items():
        if cfg.get("disabled"):
            continue
        if systems_filter and name not in systems_filter:
            continue
        idx_filter = evidence_index_filter.get(name)
        items = filter_evidence(cfg, args.categories, idx_filter)
        if items:
            # Replace evidence list with filtered subset
            systems_to_run[name] = {**cfg, "evidence": items}
    if not systems_to_run:
        print("No matching systems found in config. Check --systems filter.")
        sys.exit(1)

    output_dir.mkdir(parents=True, exist_ok=True)

    all_log_entries = []

    with sync_playwright() as pw:
        # ── Phase 1: Open browsers and login pages ───────────────────
        browsers = []  # list of (system_name, system_config, page, browser, context)
        systems_needing_login = []

        print(f"\n{'=' * 60}")
        print(f"  Opening browsers...")
        print(f"{'=' * 60}")

        for system_name, system_config in systems_to_run.items():
            page, browser, context, needs_login = open_browser(
                pw, system_name, system_config, args.profile_dir
            )
            browsers.append((system_name, system_config, page, browser, context))
            if needs_login:
                systems_needing_login.append(system_name)

        # ── Prompt once for all logins ───────────────────────────────
        if systems_needing_login:
            print(f"\n{'=' * 60}")
            print(f"  Complete login in all browser windows:")
            for name in systems_needing_login:
                label = f"    - {name.upper()}"
                if name.startswith("aws"):
                    label += "  ⚠  Select the \"FullReadOnly\" role when prompted"
                print(label)
            # Extra AWS reminder block
            aws_systems = [n for n in systems_needing_login if n.startswith("aws")]
            if aws_systems:
                print(f"\n  ┌──────────────────────────────────────────────────────┐")
                print(f"  │  AWS LOGIN REMINDER                                 │")
                print(f"  │  After SSO, you will see a role selection screen.    │")
                print(f"  │  Choose: FullReadOnly                                │")
                print(f"  │  This ensures read-only access for evidence capture. │")
                print(f"  └──────────────────────────────────────────────────────┘")
            print(f"{'=' * 60}")
            input(f"\n  >> Press ENTER when all logins are complete...\n")

            # Save session state if requested
            if args.save_session:
                session_dir = Path(args.save_session)
                session_dir.mkdir(parents=True, exist_ok=True)
                for sname, scfg, spage, sbrowser, sctx in browsers:
                    if sname in systems_needing_login:
                        session_path = session_dir / f"{sname}.json"
                        sctx.storage_state(path=str(session_path))
                        print(f"  [{sname.upper()}] Session saved to {session_path}")
        else:
            print("\n  All systems have sessions or are public — no logins needed.")

        # ── Send browsers to background on macOS ─────────────────────
        if sys.platform == "darwin":
            try:
                subprocess.run(
                    ["osascript", "-e",
                     'tell application "System Events" to set visible '
                     'of (first process whose name contains "Chromium") to false'],
                    capture_output=True, timeout=5,
                )
            except Exception:
                pass  # non-critical

        # ── Phase 2: Capture all evidence ────────────────────────────
        for system_name, system_config, page, browser, context in browsers:
            try:
                entries = capture_evidence(
                    system_name,
                    system_config,
                    context,
                    output_dir,
                    args.delay,
                    args.no_overwrite,
                )
                all_log_entries.extend(entries)
            finally:
                if browser:
                    browser.close()
                else:
                    context.close()

    # ── Write manifest.json (successful captures only) ───────────────────
    manifest = [
        {
            "system": e["system"],
            "file_name": e["file_name"],
            "description": e["description"],
            "category": e.get("category"),
            "url": e["url"],
            "file_path": e["file_path"],
            "captured_at": e["captured_at"],
        }
        for e in all_log_entries
        if e["status"] == "success"
    ]
    manifest_path = output_dir / "manifest.json"
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=2)

    # ── Write run_log.json (all entries) ─────────────────────────────────
    run_log = {
        "run_started_at": datetime.now(timezone.utc).isoformat(),
        "output_dir": str(output_dir),
        "entries": all_log_entries,
    }
    run_log_path = output_dir / "run_log.json"
    with open(run_log_path, "w") as f:
        json.dump(run_log, f, indent=2)

    # ── Print summary ────────────────────────────────────────────────────
    total = len(all_log_entries)
    succeeded = sum(1 for e in all_log_entries if e["status"] == "success")
    skipped = sum(1 for e in all_log_entries if e["status"] == "skipped")
    failed = sum(1 for e in all_log_entries if e["status"] == "failed")

    print(f"\n{'=' * 60}")
    print(f"  Run complete.")
    print(f"  Captured: {succeeded}/{total}", end="")
    if skipped:
        print(f"  |  Skipped: {skipped}", end="")
    if failed:
        print(f"  |  Failed: {failed}", end="")
    print()
    print(f"  Output:   {output_dir}")
    print(f"  Manifest: {manifest_path}")
    print(f"  Run log:  {run_log_path}")
    print(f"{'=' * 60}\n")

    if failed:
        print("Some evidence captures failed. See run_log.json for details.")
        sys.exit(1)


if __name__ == "__main__":
    main()
