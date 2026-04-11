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
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from resolve import resolve_dynamic_urls
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

# ── Configuration ────────────────────────────────────────────────────────────
# Set to False to save screenshots directly under the output dir without a date subfolder.
USE_DATE_FOLDER = True

# Default extra seconds to wait after page load before taking a screenshot.
# Set to 0 because smart page-load detection handles the wait automatically.
# Override per-system or per-evidence with 'delay' when pages need extra time.
DEFAULT_DELAY = 0

# Default maximum concurrent browser tabs per system.
DEFAULT_MAX_TABS = 5

# Page load timeout in milliseconds.
PAGE_TIMEOUT_MS = 60_000

# Max time (ms) to wait for network to go idle after the page's 'load' event.
# Pages with constant polling (analytics, WebSockets) will proceed after this
# timeout without blocking the capture.
NETWORK_IDLE_TIMEOUT_MS = 5_000

# Shared settle time (seconds) after all pages in a batch reach 'load'.
# Gives SPAs a moment for async rendering before screenshots.  Pages that
# need longer should set a per-evidence or per-system 'delay'.
SETTLE_DELAY_S = 1

# Default number of retries when an evidence capture fails.
DEFAULT_RETRIES = 2
# ─────────────────────────────────────────────────────────────────────────────

# Resolve the app directory (where config.yaml lives).
if getattr(sys, 'frozen', False):
    _APP_DIR = Path(sys.executable).resolve().parent
else:
    _APP_DIR = Path(__file__).resolve().parent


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
                if field == "url" and item.get("dynamic_url"):
                    continue  # URL will be resolved at runtime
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


def detect_system_from_har(har_path: str, systems: dict) -> str | list[str] | None:
    """Detect which configured system a HAR file belongs to by matching domains.

    Extracts domains from HAR request URLs and matches them against the
    evidence URLs configured for each system.  For AWS HAR files with an
    ``aws-userInfo`` cookie, the account alias/ID is used to disambiguate
    multiple systems that share the same domain.

    Returns:
      - A single system name if there's a clear best match
      - A list of system names if multiple systems tie (ambiguous)
      - None if no match is found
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

    entries = har.get("log", {}).get("entries", [])

    # Collect unique hostnames from HAR entries
    har_domains = set()
    for entry in entries:
        url = entry.get("request", {}).get("url", "")
        try:
            host = urlparse(url).hostname
            if host:
                har_domains.add(host.lower())
        except Exception:
            continue

    if not har_domains:
        return None

    # Extract AWS account info from aws-userInfo cookie (if present)
    aws_alias = None
    aws_account_id = None
    for entry in entries:
        for cookie in entry.get("request", {}).get("cookies", []):
            if cookie.get("name") == "aws-userInfo":
                try:
                    from urllib.parse import unquote
                    info = json.loads(unquote(cookie["value"]))
                    aws_alias = info.get("alias", "").lower()
                    # Extract account ID from ARN: arn:aws:sts::123456789012:...
                    arn = info.get("arn", "")
                    parts = arn.split(":")
                    if len(parts) >= 5 and parts[4]:
                        aws_account_id = parts[4]
                except Exception:
                    pass
                break
        if aws_alias:
            break

    # Score each system by how many of its evidence domains appear in the HAR
    scores: dict[str, int] = {}
    for sys_name, sys_cfg in systems.items():
        if sys_cfg.get("disabled"):
            continue
        # Skip public systems (no login)
        if not sys_cfg.get("login_url"):
            continue
        sys_domains = set()
        for item in sys_cfg.get("evidence", []):
            url = item.get("url", "")
            if not url:
                continue
            try:
                host = urlparse(url).hostname
                if host:
                    sys_domains.add(host.lower())
            except Exception:
                continue
        overlap = len(har_domains & sys_domains)
        if overlap > 0:
            scores[sys_name] = overlap

    if not scores:
        return None

    best_score = max(scores.values())
    tied = [name for name, score in scores.items() if score == best_score]

    # If we have AWS account info and multiple systems tie, disambiguate
    if len(tied) > 1 and (aws_alias or aws_account_id):
        for sys_name in tied:
            sys_cfg = systems[sys_name]
            cfg_alias = str(sys_cfg.get("aws_account_alias", "")).lower()
            cfg_id = str(sys_cfg.get("aws_account_id", ""))
            if cfg_id and cfg_id == aws_account_id:
                return sys_name
            if cfg_alias and cfg_alias == aws_alias:
                return sys_name

    if len(tied) == 1:
        return tied[0]
    return tied  # Ambiguous — caller must disambiguate


AWS_CONSOLE_SUFFIX = ".console.aws.amazon.com"
AWS_PARENT_DOMAIN = ".aws.amazon.com"


def _fix_aws_cookie_scopes(pw_cookies: list[dict], evidence_urls: list[str]) -> int:
    """Fix cookie domain scopes for AWS console HAR imports.

    HAR exports only record the request URL hostname, not the original cookie
    `Domain` attribute. This causes two problems:

    1. **Broad-scope cookies mis-scoped**: Cookies originally set on
       ``.aws.amazon.com`` (shared by console AND signin) appear in the HAR
       under a specific subdomain like ``eu-west-1.console.aws.amazon.com``.
       The OAuth sign-in redirect to ``signin.aws.amazon.com`` can't see them
       → login page.  Fix: promote cookies that appear on multiple console
       subdomains to ``.aws.amazon.com``.

    2. **Region-scoped cookies missing**: Cookies from one region don't cover
       other regions' subdomains.  Fix: duplicate remaining console-only
       cookies to all region subdomains referenced by evidence URLs.

    Returns the number of cookies added/modified.
    """
    from urllib.parse import urlparse

    # ── Step 1: promote shared cookies to .aws.amazon.com ────────────
    # Cookies that appear on multiple AWS console subdomains were originally
    # set on a broad parent domain.
    console_domains = {
        c["domain"] for c in pw_cookies if c["domain"].endswith(AWS_CONSOLE_SUFFIX)
    }
    changed = 0
    if len(console_domains) >= 2:
        # Count cookie names per AWS console subdomain
        name_domains: dict[str, set[str]] = {}
        for c in pw_cookies:
            if c["domain"] in console_domains:
                name_domains.setdefault(c["name"], set()).add(c["domain"])

        shared_names = {name for name, doms in name_domains.items() if len(doms) >= 2}

        if shared_names:
            # Remove duplicates across subdomains; keep one copy on .aws.amazon.com
            promoted: dict[str, dict] = {}  # name -> cookie
            to_remove = []
            for i, c in enumerate(pw_cookies):
                if c["domain"] in console_domains and c["name"] in shared_names:
                    if c["name"] not in promoted:
                        promoted[c["name"]] = dict(c, domain=AWS_PARENT_DOMAIN)
                    to_remove.append(i)

            # Remove old entries in reverse order to maintain indices
            for i in reversed(to_remove):
                pw_cookies.pop(i)
            pw_cookies.extend(promoted.values())
            changed += len(promoted)

    # ── Step 2: duplicate region-scoped cookies to needed regions ─────
    needed_domains = set()
    for url in evidence_urls:
        try:
            host = urlparse(url).hostname or ""
        except Exception:
            continue
        if host.endswith(AWS_CONSOLE_SUFFIX):
            needed_domains.add(host)

    if needed_domains:
        cookie_domains = {c["domain"] for c in pw_cookies}
        region_domains = {d for d in cookie_domains if d.endswith(AWS_CONSOLE_SUFFIX)}
        missing_domains = needed_domains - cookie_domains
        if missing_domains and region_domains:
            source_domain = max(
                region_domains,
                key=lambda d: sum(1 for c in pw_cookies if c["domain"] == d),
            )
            source_cookies = [c for c in pw_cookies if c["domain"] == source_domain]
            for target_domain in sorted(missing_domains):
                for cookie in source_cookies:
                    pw_cookies.append(dict(cookie, domain=target_domain))
                    changed += 1

    return changed


def import_cookies_to_session(cookies_file: str, system_name: str, output_dir: str,
                              evidence_urls: list[str] | None = None) -> str:
    """Import cookies from a HAR file (Firefox DevTools export) into a Playwright session JSON.

    To export: open Firefox DevTools → Network tab → record page load → gear icon → Save All As HAR.
    Also supports Firefox cookie txt files as fallback.

    If *evidence_urls* is provided, AWS console cookies are promoted to the
    correct parent domain and duplicated across all region subdomains.
    region subdomains referenced by the evidence URLs.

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

    # Fix AWS console cookie scopes (promote broad cookies, duplicate across regions)
    scope_fixed = 0
    if evidence_urls:
        scope_fixed = _fix_aws_cookie_scopes(pw_cookies, evidence_urls)

    session = {"cookies": pw_cookies, "origins": []}
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    session_path = out_dir / f"{system_name}.har.json"
    with open(session_path, "w") as f:
        json.dump(session, f, indent=2)

    scope_note = f" ({scope_fixed} scope-fixed)" if scope_fixed else ""
    print(f"  [{system_name.upper()}] Imported {len(pw_cookies)} cookies{scope_note} -> {session_path}")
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


def _wait_for_page_ready(page, timeout_ms=PAGE_TIMEOUT_MS):
    """Wait for the page to finish loading with intelligent fallbacks.

    First waits for the 'load' event (DOM + all subresources), then waits
    up to NETWORK_IDLE_TIMEOUT_MS for the network to go idle.  Pages with
    constant polling (analytics, WebSockets) will proceed after the idle
    timeout without blocking the capture.
    """
    try:
        page.wait_for_load_state("load", timeout=timeout_ms)
    except PlaywrightTimeout:
        return  # page didn't finish loading; proceed with best effort
    try:
        page.wait_for_load_state(
            "networkidle", timeout=min(timeout_ms, NETWORK_IDLE_TIMEOUT_MS)
        )
    except PlaywrightTimeout:
        pass  # page loaded but still has active connections; proceed anyway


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


def _sanitize_session_file(session_path: Path):
    """Fix common issues in session JSON files before Playwright loads them.

    - Converts millisecond expires values (>10 billion) to seconds.
    - Converts expires=0 to expires=-1 (session cookie).
    - Forces secure=True on __Secure- and __Host- prefixed cookies
      (required by Chrome's cookie prefix rules).
    """
    try:
        data = json.loads(session_path.read_text())
        changed = False
        for cookie in data.get("cookies", []):
            exp = cookie.get("expires")
            if exp is not None:
                if exp == 0:
                    cookie["expires"] = -1
                    changed = True
                elif exp > 10_000_000_000:
                    cookie["expires"] = exp // 1000
                    changed = True
            # __Secure- and __Host- prefixed cookies must have secure=true
            name = cookie.get("name", "")
            if (name.startswith("__Secure-") or name.startswith("__Host-")) and not cookie.get("secure"):
                cookie["secure"] = True
                changed = True
        if changed:
            session_path.write_text(json.dumps(data, indent=2))
    except Exception:
        pass


def _safe_inject_title(page, tag: str):
    """Inject a persistent system-name badge into the page corner."""
    try:
        page.evaluate("""(tag) => {
            if (document.getElementById('__compliance_badge')) return;
            const el = document.createElement('div');
            el.id = '__compliance_badge';
            el.textContent = tag;
            el.style.cssText = 'position:fixed;top:12px;right:12px;z-index:2147483647;' +
                'background:#1a1a2e;color:#fff;font:bold 16px/1 system-ui,sans-serif;' +
                'padding:8px 16px;border:2px solid #e94560;border-radius:6px;' +
                'pointer-events:none;user-select:none;opacity:0.95;';
            (document.body || document.documentElement).appendChild(el);
        }""", tag)
    except Exception:
        pass


def open_browser(pw, system_name: str, system_config: dict, profile_dir: str | None,
                 force_login: bool = False):
    """Launch a browser and navigate to the login page.

    Returns (page, browser, context, needs_login).
    If a session_file is configured and exists, loads it into the context
    and skips manual login.  When *force_login* is True the existing session
    is ignored so the user can re-authenticate (used by Login & Save).
    """
    launch_args = {"headless": False, "args": ["--start-maximized", "--no-focus-on-navigate"]}
    session_file = system_config.get("session_file")
    session_disabled = system_config.get("session_disabled", False)
    session_path = Path(session_file) if session_file and not session_disabled else None
    has_session = session_path and session_path.exists() and not force_login
    login_url = system_config.get("login_url")

    # Use headless mode when we won't need user interaction (session loaded
    # or public site).  This keeps browsers entirely in the background.
    needs_headed = not has_session and bool(login_url)
    if not needs_headed:
        launch_args = {"headless": True}

    if has_session:
        _sanitize_session_file(session_path)

    # In headless mode, set a wide viewport since there's no window to maximize.
    # In headed mode, no_viewport=True lets --start-maximized control the size.
    viewport_opts = (
        {"viewport": {"width": 1920, "height": 1080}}
        if not needs_headed
        else {"no_viewport": True}
    )

    if profile_dir:
        profile_path = Path(profile_dir) / system_name
        profile_path.mkdir(parents=True, exist_ok=True)
        context = pw.chromium.launch_persistent_context(
            str(profile_path), **launch_args, **viewport_opts,
            **(dict(storage_state=str(session_path)) if has_session else {}),
        )
        page = context.pages[0] if context.pages else context.new_page()
        browser = None
    else:
        browser = pw.chromium.launch(**launch_args)
        context = browser.new_context(
            **viewport_opts,
            **(dict(storage_state=str(session_path)) if has_session else {}),
        )
        page = context.new_page()

    needs_login = False

    if has_session:
        print(f"  [{system_name.upper()}] Session loaded from {session_path}")
        # Warm up the session by navigating to the first evidence URL.
        # This lets SSO redirects (e.g. Microsoft login) complete once,
        # so subsequent concurrent tabs won't race on the SSO flow.
        evidence = system_config.get("evidence", [])
        warmup_url = (evidence[0]["url"] if evidence
                      else system_config.get("_test_url") or login_url)
        if warmup_url:
            print(f"  [{system_name.upper()}] Warming up session...", end="", flush=True)
            try:
                page.goto(warmup_url, timeout=PAGE_TIMEOUT_MS, wait_until="load")
            except PlaywrightTimeout:
                pass  # proceed with best effort
            print(f"\r  [{system_name.upper()}] Session ready" + " " * 30)
    elif login_url:
        print(f"  [{system_name.upper()}] Opening login: {login_url}")
        # Register init script BEFORE navigation — runs on every page load automatically
        tag = system_name.upper()
        hint = system_config.get("login_hint", "")
        context.add_init_script("""(() => {
            const tag = """ + json.dumps(tag) + """;
            const hint = """ + json.dumps(hint) + """;
            const inject = () => {
                if (document.getElementById('__compliance_badge')) return;
                const wrap = document.createElement('div');
                wrap.id = '__compliance_badge';
                wrap.style.cssText = 'position:fixed;top:12px;right:12px;z-index:2147483647;' +
                    'display:flex;flex-direction:column;align-items:flex-end;gap:6px;' +
                    'pointer-events:none;user-select:none;';
                const el = document.createElement('div');
                el.textContent = tag;
                el.style.cssText = 'background:#1a1a2e;color:#fff;font:bold 16px/1 system-ui,sans-serif;' +
                    'padding:8px 16px;border:2px solid #e94560;border-radius:6px;opacity:0.95;';
                wrap.appendChild(el);
                if (hint) {
                    const h = document.createElement('div');
                    h.textContent = hint;
                    h.style.cssText = 'background:#e94560;color:#fff;font:bold 12px/1 system-ui,sans-serif;' +
                        'padding:5px 12px;border-radius:4px;opacity:0.95;';
                    wrap.appendChild(h);
                }
                (document.body || document.documentElement).appendChild(wrap);
            };
            if (document.body) inject();
            else document.addEventListener('DOMContentLoaded', inject);
        })()""")
        page.goto(login_url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        needs_login = True
    else:
        print(f"  [{system_name.upper()}] Public site — no login needed")

    return page, browser, context, needs_login


def _screenshot_page(page, item, file_path, system_name):
    """Apply capture_mode logic and take the screenshot."""
    tag = system_name.upper()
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
                print(f"    [{tag}] [click] clicked: {click_sel}")
                time.sleep(pause)
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except PlaywrightTimeout:
                    pass
        except PlaywrightTimeout:
            print(f"    [{tag}] [click] selector not found: {click_sel}")

    # Pre-screenshot interaction: click a selector repeatedly until it disappears
    if "click_all" in item:
        click_sel = item["click_all"]
        pause = item.get("click_all_pause", 2)
        try:
            page.wait_for_selector(click_sel, state="visible", timeout=10000)
        except PlaywrightTimeout:
            print(f"    [{tag}] [click_all] selector not found: {click_sel}")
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
            print(f"    [{tag}] [click_all] clicked {clicks} time(s)")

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
            print(f"    [{tag}] [expand] targeted: {sel}")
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

    system_start = time.monotonic()
    log_entries = []
    items = system_config["evidence"]
    tag = system_name.upper()

    def _capture_items(items_to_capture: list[dict]) -> list[dict]:
        """Run a single pass of batched capture for the given items.

        Batches are truly parallel: all tabs navigate at once (wait_until=commit),
        then each page is waited on individually with smart load detection,
        then screenshots are taken.
        """
        entries = []
        for batch_start in range(0, len(items_to_capture), max_tabs):
            batch = items_to_capture[batch_start:batch_start + max_tabs]
            # (page, item, entry, file_path, item_start, timeout_ms)
            navigated = []
            loaded_pages = []  # (page, item, entry, file_path, wait_elapsed)

            # ── Phase 1: Open all tabs and start navigation ──────────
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
                    "elapsed_s": None,
                }

                file_path = system_dir / f"{item['file_name']}.png"

                # Skip if --no-overwrite and file exists
                if no_overwrite and file_path.exists():
                    entry["status"] = "skipped"
                    entry["file_path"] = str(file_path.relative_to(output_dir))
                    print(f"  [{tag}] [SKIP]  {item['file_name']} — already exists")
                    entries.append(entry)
                    continue

                page = context.new_page()
                item_start = time.monotonic()
                try:
                    # Per-evidence timeout (seconds) -> system -> global default
                    timeout_ms = item.get("page_timeout", system_timeout_ms // 1000) * 1000

                    # Navigate with 'commit' — returns as soon as the server
                    # responds, allowing other tabs to start loading in parallel.
                    page.goto(item["url"], timeout=timeout_ms, wait_until="commit")
                    navigated.append((page, item, entry, file_path, item_start, timeout_ms))

                except PlaywrightTimeout:
                    entry["error"] = "Timed out connecting to page"
                    entry["elapsed_s"] = round(time.monotonic() - item_start, 1)
                    print(f"  [{tag}] [FAIL]  {item['file_name']} — connection timed out")
                    entries.append(entry)
                    page.close()
                except Exception as e:
                    entry["error"] = str(e)
                    entry["elapsed_s"] = round(time.monotonic() - item_start, 1)
                    print(f"  [{tag}] [FAIL]  {item['file_name']} — {e}")
                    entries.append(entry)
                    page.close()

            # ── Phase 2: Confirm load on each page (should be near-
            #    instant since pages started loading in Phase 1) ───────
            for page, item, entry, file_path, item_start, timeout_ms in navigated:
                try:
                    wait_start = time.monotonic()
                    print(f"  [{tag}] [....]  {item['file_name']}", end="", flush=True)
                    try:
                        page.wait_for_load_state("load", timeout=timeout_ms)
                    except PlaywrightTimeout:
                        pass  # proceed with best effort

                    # If redirected to login/SSO, wait and retry once.
                    if _looks_like_login_redirect(page.url, item["url"]):
                        print(f"\r  [{tag}] [SSO]   {item['file_name']} — redirected to login, retrying...", flush=True)
                        page.wait_for_timeout(3000)
                        page.goto(item["url"], timeout=timeout_ms, wait_until="commit")
                        _wait_for_page_ready(page, timeout_ms)

                    if "wait_for_selector" in item:
                        page.wait_for_selector(item["wait_for_selector"], timeout=timeout_ms)

                    # Pre-capture interaction: type text into a field and press Enter
                    if "type_text" in item:
                        selector = item.get("type_selector", "input")
                        page.wait_for_selector(selector, timeout=timeout_ms)
                        page.fill(selector, item["type_text"])
                        page.press(selector, "Enter")
                        try:
                            page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_TIMEOUT_MS)
                        except PlaywrightTimeout:
                            pass

                    wait_elapsed = time.monotonic() - wait_start
                    hide_banners(page, system_name)
                    loaded_pages.append((page, item, entry, file_path, wait_elapsed))
                    print(f"\r  [{tag}] [LOAD]  {item['file_name']:<50}")

                except PlaywrightTimeout:
                    entry["error"] = "Timed out loading page"
                    entry["elapsed_s"] = round(time.monotonic() - item_start, 1)
                    print(f"\r  [{tag}] [FAIL]  {item['file_name']} — timed out")
                    entries.append(entry)
                    page.close()
                except Exception as e:
                    entry["error"] = str(e)
                    entry["elapsed_s"] = round(time.monotonic() - item_start, 1)
                    print(f"\r  [{tag}] [FAIL]  {item['file_name']} — {e}")
                    entries.append(entry)
                    page.close()

            if not loaded_pages:
                continue

            # ── Phase 3: Shared settle + explicit delay ──────────────
            explicit_delay = max(
                item.get("delay", system_delay)
                for _, item, _, _, _ in loaded_pages
            )
            settle = max(SETTLE_DELAY_S, explicit_delay)
            time.sleep(settle)

            # ── Phase 4: Screenshot all loaded pages ─────────────────
            for page, item, entry, file_path, wait_elapsed in loaded_pages:
                try:
                    shot_start = time.monotonic()
                    _screenshot_page(page, item, file_path, system_name)

                    now = datetime.now(timezone.utc).isoformat()
                    entry["status"] = "success"
                    entry["file_path"] = str(file_path.relative_to(output_dir))
                    entry["captured_at"] = now
                    elapsed = wait_elapsed + (time.monotonic() - shot_start)
                    entry["elapsed_s"] = round(elapsed, 1)
                    print(f"  [{tag}] [OK]    {item['file_name']}  ({elapsed:.1f}s)", flush=True)

                except Exception as e:
                    entry["error"] = str(e)
                    elapsed = wait_elapsed + (time.monotonic() - shot_start)
                    entry["elapsed_s"] = round(elapsed, 1)
                    print(f"  [{tag}] [FAIL]  {item['file_name']} — {e}  ({elapsed:.1f}s)", flush=True)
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
        print(f"\n  [{tag}] ↻ Retry {attempt}/{max_retries} for {len(retry_items)} failed item(s)...", flush=True)
        retry_entries = _capture_items(retry_items)

        # Replace failed entries with retry results
        retry_results = {e["file_name"]: e for e in retry_entries}
        log_entries = [
            retry_results.pop(e["file_name"]) if e["file_name"] in retry_results else e
            for e in log_entries
        ]

    # ── Per-system recap ─────────────────────────────────────────
    system_elapsed = time.monotonic() - system_start
    succeeded = sum(1 for e in log_entries if e["status"] == "success")
    skipped = sum(1 for e in log_entries if e["status"] == "skipped")
    failed = sum(1 for e in log_entries if e["status"] == "failed")
    total = len(log_entries)
    recap = f"\n  {system_name.upper()} done: {succeeded}/{total} captured  ({system_elapsed:.1f}s)"
    if skipped:
        recap += f"  |  {skipped} skipped"
    if failed:
        recap += f"  |  {failed} failed"
    print(recap, flush=True)

    return log_entries


def capture_evidence_parallel(
    systems: list[tuple[str, dict, object]],
    output_dir: Path,
    delay: int,
    no_overwrite: bool,
) -> tuple[list[dict], dict[str, float]]:
    """Capture evidence from all systems with cross-system parallelism.

    Interleaves evidence from all systems into shared batches — tabs from
    different systems open and load concurrently in a single round.
    Stays on the main thread (Playwright's sync API greenlet requirement).

    Returns (all_log_entries, system_timings).
    """

    # ── Per-system state ─────────────────────────────────────────────
    class _Sys:
        __slots__ = (
            "name", "tag", "config", "context", "out_dir", "max_tabs",
            "max_retries", "sys_delay", "timeout_ms", "items", "cursor",
            "entries", "start",
        )

        def __init__(self, name, config, context):
            self.name = name
            self.tag = name.upper()
            self.config = config
            self.context = context
            self.out_dir = output_dir / name
            self.out_dir.mkdir(parents=True, exist_ok=True)
            self.max_tabs = config.get("max_tabs", DEFAULT_MAX_TABS)
            self.max_retries = config.get("retries", DEFAULT_RETRIES)
            self.sys_delay = config.get("delay", delay)
            self.timeout_ms = (
                config.get("page_timeout", PAGE_TIMEOUT_MS // 1000) * 1000
            )
            self.items = config["evidence"]
            self.cursor = 0
            self.entries: list[dict] = []
            self.start = time.monotonic()

    ss = [_Sys(n, c, ctx) for n, c, ctx in systems]

    total_items = sum(len(s.items) for s in ss)
    print(f"\n{'=' * 60}")
    print(f"  Capturing {total_items} evidence across {len(ss)} system(s)")
    for s in ss:
        print(f"    {s.tag}: {len(s.items)} items (max {s.max_tabs} tabs)")
    print(f"{'=' * 60}")

    # ── Batch processor (used for both initial pass + retries) ───────
    def _process_batch(work: list[tuple["_Sys", list[dict]]]):
        """Navigate → wait → delay → screenshot a cross-system batch."""
        navigated: list[tuple] = []
        loaded: list[tuple] = []

        # Phase 1 — open tabs and start navigation (fast, commit)
        for s, items_batch in work:
            for item in items_batch:
                entry = {
                    "system": s.name,
                    "file_name": item["file_name"],
                    "description": item["description"],
                    "category": item.get("category"),
                    "url": item["url"],
                    "status": "failed",
                    "error": None,
                    "file_path": None,
                    "captured_at": None,
                    "elapsed_s": None,
                }
                file_path = s.out_dir / f"{item['file_name']}.png"

                if no_overwrite and file_path.exists():
                    entry["status"] = "skipped"
                    entry["file_path"] = str(file_path.relative_to(output_dir))
                    print(f"  [{s.tag}] [SKIP]  {item['file_name']} — already exists")
                    s.entries.append(entry)
                    continue

                page = s.context.new_page()
                t0 = time.monotonic()
                try:
                    tms = item.get("page_timeout", s.timeout_ms // 1000) * 1000
                    page.goto(item["url"], timeout=tms, wait_until="commit")
                    navigated.append((s, page, item, entry, file_path, t0, tms))
                except PlaywrightTimeout:
                    entry["error"] = "Timed out connecting to page"
                    entry["elapsed_s"] = round(time.monotonic() - t0, 1)
                    print(f"  [{s.tag}] [FAIL]  {item['file_name']} — connection timed out")
                    s.entries.append(entry)
                    page.close()
                except Exception as e:
                    entry["error"] = str(e)
                    entry["elapsed_s"] = round(time.monotonic() - t0, 1)
                    print(f"  [{s.tag}] [FAIL]  {item['file_name']} — {e}")
                    s.entries.append(entry)
                    page.close()

        if not navigated:
            return

        # Phase 2 — confirm load on each page (should be near-instant
        #           since pages started loading in Phase 1)
        for s, page, item, entry, file_path, t0, tms in navigated:
            try:
                wait_start = time.monotonic()
                print(f"  [{s.tag}] [....]  {item['file_name']}", end="", flush=True)
                try:
                    page.wait_for_load_state("load", timeout=tms)
                except PlaywrightTimeout:
                    pass  # proceed with best effort

                if _looks_like_login_redirect(page.url, item["url"]):
                    print(
                        f"\r  [{s.tag}] [SSO]   {item['file_name']}"
                        " — redirected to login, retrying...",
                        flush=True,
                    )
                    page.wait_for_timeout(3000)
                    page.goto(item["url"], timeout=tms, wait_until="commit")
                    _wait_for_page_ready(page, tms)

                if "wait_for_selector" in item:
                    page.wait_for_selector(
                        item["wait_for_selector"], timeout=tms
                    )

                if "type_text" in item:
                    sel = item.get("type_selector", "input")
                    page.wait_for_selector(sel, timeout=tms)
                    page.fill(sel, item["type_text"])
                    page.press(sel, "Enter")
                    try:
                        page.wait_for_load_state(
                            "networkidle", timeout=NETWORK_IDLE_TIMEOUT_MS
                        )
                    except PlaywrightTimeout:
                        pass

                wait_elapsed = time.monotonic() - wait_start
                hide_banners(page, s.name)
                loaded.append((s, page, item, entry, file_path, wait_elapsed))
                print(f"\r  [{s.tag}] [LOAD]  {item['file_name']:<50}")

            except PlaywrightTimeout:
                entry["error"] = "Timed out loading page"
                entry["elapsed_s"] = round(time.monotonic() - t0, 1)
                print(f"\r  [{s.tag}] [FAIL]  {item['file_name']} — timed out")
                s.entries.append(entry)
                page.close()
            except Exception as e:
                entry["error"] = str(e)
                entry["elapsed_s"] = round(time.monotonic() - t0, 1)
                print(f"\r  [{s.tag}] [FAIL]  {item['file_name']} — {e}")
                s.entries.append(entry)
                page.close()

        if not loaded:
            return

        # Phase 3 — shared settle + explicit delay
        explicit_delay = max(
            it.get("delay", s.sys_delay) for s, _, it, _, _, _ in loaded
        )
        settle = max(SETTLE_DELAY_S, explicit_delay)
        time.sleep(settle)

        # Phase 4 — screenshot all loaded pages
        for s, page, item, entry, file_path, wait_elapsed in loaded:
            try:
                shot_start = time.monotonic()
                _screenshot_page(page, item, file_path, s.name)
                entry["status"] = "success"
                entry["file_path"] = str(file_path.relative_to(output_dir))
                entry["captured_at"] = datetime.now(timezone.utc).isoformat()
                elapsed = wait_elapsed + (time.monotonic() - shot_start)
                entry["elapsed_s"] = round(elapsed, 1)
                print(f"  [{s.tag}] [OK]    {item['file_name']}  ({elapsed:.1f}s)", flush=True)
            except Exception as e:
                entry["error"] = str(e)
                elapsed = wait_elapsed + (time.monotonic() - shot_start)
                entry["elapsed_s"] = round(elapsed, 1)
                print(
                    f"  [{s.tag}] [FAIL]  {item['file_name']} — {e}"
                    f"  ({elapsed:.1f}s)",
                    flush=True,
                )
            finally:
                s.entries.append(entry)
                page.close()

    # ── Main capture: interleaved rounds ─────────────────────────────
    while any(s.cursor < len(s.items) for s in ss):
        work = []
        for s in ss:
            remaining = len(s.items) - s.cursor
            if remaining <= 0:
                continue
            count = min(s.max_tabs, remaining)
            work.append((s, s.items[s.cursor : s.cursor + count]))
            s.cursor += count
        if work:
            _process_batch(work)

    # ── Per-system retries ───────────────────────────────────────────
    for s in ss:
        for attempt in range(1, s.max_retries + 1):
            failed_names = {
                e["file_name"] for e in s.entries if e["status"] == "failed"
            }
            if not failed_names:
                break
            retry_items = [
                it for it in s.items if it["file_name"] in failed_names
            ]
            print(
                f"\n  [{s.tag}] ↻ Retry {attempt}/{s.max_retries}"
                f" for {len(retry_items)} failed item(s)..."
            )
            pre = len(s.entries)
            _process_batch([(s, retry_items)])
            # Replace old failed entries with retry results
            retry_map = {e["file_name"]: e for e in s.entries[pre:]}
            s.entries = [
                retry_map.pop(e["file_name"]) if e["file_name"] in retry_map else e
                for e in s.entries[:pre]
            ]

    # ── Per-system recap ─────────────────────────────────────────────
    all_entries: list[dict] = []
    timings: dict[str, float] = {}
    for s in ss:
        elapsed = time.monotonic() - s.start
        timings[s.name] = round(elapsed, 1)
        succeeded = sum(1 for e in s.entries if e["status"] == "success")
        skipped_ct = sum(1 for e in s.entries if e["status"] == "skipped")
        failed_ct = sum(1 for e in s.entries if e["status"] == "failed")
        total = len(s.entries)
        recap = f"\n  {s.tag} done: {succeeded}/{total} captured  ({elapsed:.1f}s)"
        if skipped_ct:
            recap += f"  |  {skipped_ct} skipped"
        if failed_ct:
            recap += f"  |  {failed_ct} failed"
        print(recap, flush=True)
        all_entries.extend(s.entries)

    return all_entries, timings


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
        default=str(_APP_DIR / "config.yaml"),
        help="Path to YAML config file (default: config.yaml next to the executable)",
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
        "--force-login",
        action="store_true",
        help="Ignore existing sessions and force headed login (used by Login & Save)",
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
            if sys_part:
                evidence_index_filter[sys_part] = [int(i) for i in idx_part.split(",") if i.isdigit()]

    config = load_config(args.config)
    output_dir = build_output_dir(args.output)

    # ── Import cookies if requested ──────────────────────────────────
    if args.import_cookies:
        session_dir = Path("sessions")
        for system_name, cookie_file in args.import_cookies:
            if system_name not in config["systems"]:
                print(f"Warning: system '{system_name}' not in config, importing anyway.")
            ev_urls = [e["url"] for e in config["systems"].get(system_name, {}).get("evidence", []) if e.get("url")]
            session_path = import_cookies_to_session(cookie_file, system_name, str(session_dir),
                                                     evidence_urls=ev_urls)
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
        elif name in evidence_index_filter and idx_filter == []:
            # Explicitly included with empty indices (e.g. "gitlab:" for
            # login-only or session-test mode) — include with no evidence.
            # Stash the first real evidence URL so session test can navigate there.
            first_url = cfg["evidence"][0]["url"] if cfg.get("evidence") else None
            systems_to_run[name] = {**cfg, "evidence": [], "_test_url": first_url}
    if not systems_to_run:
        print("No matching systems found in config. Check --systems filter.")
        sys.exit(1)

    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Resolve dynamic URLs (per-evidence API chains) ─────────────
    has_dynamic = any(
        ev.get("dynamic_url")
        for cfg in systems_to_run.values()
        for ev in cfg.get("evidence", [])
    )
    if has_dynamic:
        print(f"\n{'=' * 60}")
        print(f"  Resolving dynamic URLs…")
        print(f"{'=' * 60}")
        n = resolve_dynamic_urls(
            systems_to_run,
            base_dir=Path(args.config).resolve().parent,
        )
        if n == 0:
            print("  ✗ No dynamic URLs resolved — some captures may fail")

    all_log_entries = []
    system_timings = {}
    run_start = time.monotonic()

    # Prevent macOS display/idle sleep during capture
    caffeinate_proc = None
    if sys.platform == "darwin":
        try:
            caffeinate_proc = subprocess.Popen(
                ["caffeinate", "-di", "-w", str(os.getpid())]
            )
        except Exception:
            pass

    with sync_playwright() as pw:
        # ── Phase 1: Open browsers and login pages ───────────────────
        browsers = []  # list of (system_name, system_config, page, browser, context)
        systems_needing_login = []

        print(f"\n{'=' * 60}")
        print(f"  Opening browsers...")
        print(f"{'=' * 60}")

        force_login = bool(args.force_login)
        for system_name, system_config in systems_to_run.items():
            page, browser, context, needs_login = open_browser(
                pw, system_name, system_config, args.profile_dir,
                force_login=force_login,
            )
            browsers.append((system_name, system_config, page, browser, context))
            if needs_login:
                systems_needing_login.append(system_name)

        # ── Prompt once for all logins ───────────────────────────────
        if systems_needing_login:
            print(f"\n{'=' * 60}")
            print(f"  Complete login in each browser window.")
            print(f"  Each window's badge shows the system name.")
            print()
            for name in systems_needing_login:
                print(f"    - [{name.upper()}]")
            print(f"{'=' * 60}")
            input(f"\n  >> Press ENTER when all logins are complete...\n")

            # Save session state if requested
            if args.save_session:
                session_dir = Path(args.save_session)
                session_dir.mkdir(parents=True, exist_ok=True)
                for sname, scfg, spage, sbrowser, sctx in browsers:
                    if sname in systems_needing_login:
                        session_path = session_dir / f"{sname}.login.json"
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
        # Check if this is a session-test run (all evidence lists empty)
        total_evidence = sum(len(cfg["evidence"]) for _, cfg, *_ in browsers)
        if total_evidence == 0:
            print(f"\n{'=' * 60}")
            print(f"  Session test mode — verify you are logged in.")
            print(f"  Check each browser window, then press ENTER to close.")
            print(f"{'=' * 60}")
            input(f"\n  >> Press ENTER to close all browsers...\n")
            for _, _, page, browser, context in browsers:
                if browser:
                    browser.close()
                else:
                    context.close()
        else:
            # Capture all systems with cross-system parallelism
            sys_list = [
                (sn, sc, ctx) for sn, sc, _pg, _br, ctx in browsers
            ]
            entries, timings = capture_evidence_parallel(
                sys_list, output_dir, args.delay, args.no_overwrite,
            )
            all_log_entries.extend(entries)
            system_timings.update(timings)

            # Close all browsers
            for _, _, _page, browser, context in browsers:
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
    total_elapsed = time.monotonic() - run_start
    run_log = {
        "run_started_at": datetime.now(timezone.utc).isoformat(),
        "output_dir": str(output_dir),
        "total_elapsed_s": round(total_elapsed, 1),
        "system_timings": system_timings,
        "entries": all_log_entries,
    }
    run_log_path = output_dir / "run_log.json"
    with open(run_log_path, "w") as f:
        json.dump(run_log, f, indent=2)

    # ── Stop caffeinate ──────────────────────────────────────────────────
    if caffeinate_proc:
        caffeinate_proc.terminate()

    # ── Print summary ────────────────────────────────────────────────────
    total = len(all_log_entries)
    succeeded = sum(1 for e in all_log_entries if e["status"] == "success")
    skipped = sum(1 for e in all_log_entries if e["status"] == "skipped")
    failed = sum(1 for e in all_log_entries if e["status"] == "failed")

    # Format as m:ss or h:mm:ss
    mins, secs = divmod(int(total_elapsed), 60)
    hours, mins = divmod(mins, 60)
    if hours:
        time_str = f"{hours}:{mins:02d}:{secs:02d}"
    else:
        time_str = f"{mins}:{secs:02d}"

    summary = f"\n{'=' * 60}\n"
    summary += f"  Run complete.  Total time: {time_str}\n"
    line = f"  Captured: {succeeded}/{total}"
    if skipped:
        line += f"  |  Skipped: {skipped}"
    if failed:
        line += f"  |  Failed: {failed}"
    summary += line + "\n"
    summary += f"  Output:   {output_dir}\n"
    summary += f"  Manifest: {manifest_path}\n"
    summary += f"  Run log:  {run_log_path}\n"
    summary += f"{'=' * 60}\n"
    print(summary, flush=True)

    if failed:
        print("Some evidence captures failed. See run_log.json for details.")
        sys.exit(1)


if __name__ == "__main__":
    main()
