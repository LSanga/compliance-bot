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
from fnmatch import fnmatchcase
from pathlib import Path
from string import Formatter

import re

import yaml

from censor import load_censor_config
from resolve import is_ticket_list, resolve_dynamic_urls, resolve_jql_items, resolve_ticket_lists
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

# Max time to wait for SPA loading indicators and DOM layout to settle.
RENDER_STABLE_TIMEOUT_MS = 20_000

# Shared settle time (seconds) after all pages in a batch reach 'load'.
# Gives SPAs a moment for async rendering before screenshots.  Pages that
# need longer should set a per-evidence or per-system 'delay'.
SETTLE_DELAY_S = 1

# Default number of retries when an evidence capture fails.
DEFAULT_RETRIES = 2

# Exit code when the run completed but some evidence failed (1 = setup error / no run).
EXIT_PARTIAL_FAILURE = 2

# Tallest full-page viewport (px). Chromium's GPU process crashes on much taller surfaces.
MAX_FULLPAGE_HEIGHT = 16_000
# ─────────────────────────────────────────────────────────────────────────────

# Resolve the app directory (where config.yaml lives).
if getattr(sys, 'frozen', False):
    _APP_DIR = Path(sys.executable).resolve().parent
else:
    _APP_DIR = Path(__file__).resolve().parent


def _template_fields(template: str, label: str) -> list[str]:
    """Return simple named placeholders from a format template."""
    try:
        parsed = list(Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f"invalid {label}: {exc}") from exc
    fields = []
    for _, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if not field_name or format_spec or conversion:
            raise ValueError(f"{label} must use simple named placeholders")
        fields.append(field_name)
    return fields


def _static_variable_config(item: dict) -> tuple[str, list[str]]:
    """Return the configured placeholder and values, including legacy dates."""
    variable = item.get("url_variable")
    values = item.get("url_values")
    if variable is None and values is None and "url_date" in item:
        variable = "date"
        values = [item.get("url_date")]
        date_value = values[0]
        if date_value is None or date_value == "":
            raise ValueError("url_date is required and must use YYYY-MM-DD")
        if not isinstance(date_value, str):
            raise ValueError("url_date must be a string using YYYY-MM-DD")
        try:
            datetime.strptime(date_value, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(
                f"url_date '{date_value}' is not a valid YYYY-MM-DD date"
            ) from exc

    if not isinstance(variable, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
        raise ValueError(
            "url_variable is required and must contain only letters, numbers, and underscores"
        )
    if not isinstance(values, list) or not values:
        raise ValueError("url_values is required and must be a non-empty list")

    normalized = []
    for value in values:
        if value is None or isinstance(value, (dict, list)):
            raise ValueError("url_values must contain only scalar values")
        text = str(value).strip()
        if not text:
            raise ValueError("url_values cannot contain empty values")
        normalized.append(text)
    return variable, normalized


# Evidence text fields where the URL variable placeholder is also substituted.
STATIC_VARIABLE_TEXT_FIELDS = (
    "description", "click_selector", "click_wait_for_selector", "wait_for_selector",
    "type_text", "type_selector", "click_all", "expand_selector",
)


def _file_name_value(value: str) -> str:
    """Make a variable value safe and consistent for use in a file name."""
    safe = re.sub(r"[^a-z0-9._-]+", "-", value.lower()).strip("-.")
    if not safe:
        raise ValueError(f"url_values entry '{value}' has no characters usable in a file name")
    return safe


def expand_static_url_item(item: dict) -> list[dict]:
    """Expand one static URL template into capture-ready evidence items."""
    template = item.get("url_template")
    if not isinstance(template, str) or not template:
        raise ValueError("url_template is required")

    variable, values = _static_variable_config(item)
    placeholder = f"{{{variable}}}"
    url_fields = _template_fields(template, "url_template")
    unsupported = sorted(set(url_fields) - {variable})
    if unsupported:
        raise ValueError(
            f"unsupported URL placeholder {{{unsupported[0]}}}; only {placeholder} is configured"
        )

    file_template = str(item.get("file_name", ""))
    file_fields = _template_fields(file_template, "file_name")
    unsupported = sorted(set(file_fields) - {variable})
    if unsupported:
        raise ValueError(
            f"unsupported file_name placeholder {{{unsupported[0]}}}; only {placeholder} is configured"
        )
    if len(values) > 1 and variable not in file_fields:
        raise ValueError(
            f"file_name must contain {placeholder} when url_values has multiple values"
        )
    text_fields = [
        key for key in STATIC_VARIABLE_TEXT_FIELDS
        if isinstance(item.get(key), str) and placeholder in item[key]
    ]
    if variable not in url_fields and variable not in file_fields and not text_fields:
        raise ValueError(
            f"{placeholder} is not used in url_template, file_name, description, or selectors"
        )

    expanded = []
    for value in values:
        resolved = dict(item)
        resolved["url"] = template.format_map({variable: value})
        resolved["file_name"] = file_template.format_map({variable: _file_name_value(value)})
        for key in text_fields:
            resolved[key] = item[key].replace(placeholder, value)
        for key in ("url_template", "url_variable", "url_values", "url_date"):
            resolved.pop(key, None)
        expanded.append(resolved)
    return expanded


def format_static_url(item: dict) -> str:
    """Validate and format a single-value static URL template."""
    expanded = expand_static_url_item(item)
    if len(expanded) != 1:
        raise ValueError("url_values contains multiple values; expand the evidence item first")
    return expanded[0]["url"]


def evidence_urls(system_config: dict) -> list[str]:
    """Return a system's concrete evidence URLs, expanding URL templates."""
    urls = []
    for item in system_config.get("evidence", []):
        if item.get("url"):
            urls.append(item["url"])
        elif item.get("url_template"):
            try:
                urls.extend(expanded["url"] for expanded in expand_static_url_item(item))
            except ValueError:
                continue
    return urls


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

    normalize_session_hints(config)

    # Validate each system and its evidence entries
    for system_name, system in config["systems"].items():
        # Skip validation for disabled systems
        if system.get("disabled"):
            continue
        if "evidence" not in system or not isinstance(system["evidence"], list):
            print(f"Error: system '{system_name}' must have an evidence list.")
            sys.exit(1)
        evidence_filenames = set()
        for i, item in enumerate(system["evidence"]):
            for field in ("url", "file_name", "description"):
                if field == "url" and (
                    item.get("dynamic_url")
                    or item.get("dynamic_jql")
                    or item.get("url_template")
                ):
                    continue  # URL will be resolved at runtime
                if field not in item:
                    print(
                        f"Error: evidence #{i + 1} in '{system_name}' is missing '{field}'."
                    )
                    sys.exit(1)
            expanded_items = [item]
            for step_no, step in enumerate(item.get("click_steps") or [], 1):
                valid = (
                    isinstance(step, dict)
                    and isinstance(step.get("selector"), str) and step["selector"].strip()
                    and all(isinstance(step.get(k, 0), (int, float)) for k in ("timeout", "pause"))
                )
                if not valid:
                    print(
                        f"Error: click_steps #{step_no} of evidence #{i + 1} in '{system_name}' "
                        "needs a 'selector' and numeric 'timeout'/'pause' (if set)."
                    )
                    sys.exit(1)
            if item.get("url_template"):
                try:
                    expanded_items = expand_static_url_item(item)
                except ValueError as exc:
                    print(
                        f"Error: invalid static URL variable in evidence "
                        f"#{i + 1} in '{system_name}': {exc}."
                    )
                    sys.exit(1)
            for expanded_item in expanded_items:
                file_name = str(expanded_item["file_name"]).strip().casefold()
                if file_name in evidence_filenames:
                    print(
                        f"Error: duplicate evidence file_name '{expanded_item['file_name']}' "
                        f"in system '{system_name}'."
                    )
                    sys.exit(1)
                evidence_filenames.add(file_name)

    return config


def resolve_profile(config: dict, profile_name: str) -> list[str]:
    """Resolve a profile name to a list of system names."""
    profiles = config.get("profiles", {})
    if profile_name not in profiles:
        available = ", ".join(profiles.keys()) if profiles else "(none defined)"
        print(f"Error: unknown profile '{profile_name}'. Available: {available}")
        sys.exit(1)
    return profiles[profile_name]["systems"]


def _parse_har_lenient(raw: str) -> dict | None:
    """Parse a HAR JSON string, tolerating truncated files.

    Chrome HAR exports can be truncated when response bodies are very large.
    If strict parsing fails, preserve every complete entry before the truncated
    object. As a final fallback, extract URLs and cookies from the raw text.
    """
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    recovered_entries = []
    entries_match = re.search(r'"entries"\s*:\s*\[', raw)
    if entries_match:
        decoder = json.JSONDecoder()
        position = entries_match.end()
        while position < len(raw):
            while position < len(raw) and raw[position] in " \t\r\n,":
                position += 1
            if position >= len(raw) or raw[position] == "]":
                break
            try:
                entry, position = decoder.raw_decode(raw, position)
            except json.JSONDecodeError:
                break
            if isinstance(entry, dict):
                recovered_entries.append(entry)

    # A HAR interrupted at both ends may not retain its top-level entries array.
    # Recover complete request/response objects wherever they survive.
    decoder = json.JSONDecoder()
    request_matches = list(re.finditer(r'"request"\s*:\s*', raw))
    request_entries = []
    for index, request_match in enumerate(request_matches):
        try:
            request, request_end = decoder.raw_decode(raw, request_match.end())
        except json.JSONDecodeError:
            continue
        if not isinstance(request, dict) or not request.get("url"):
            continue
        boundary = (
            request_matches[index + 1].start()
            if index + 1 < len(request_matches)
            else len(raw)
        )
        response = {}
        response_match = re.search(r'"response"\s*:\s*', raw[request_end:boundary])
        if response_match:
            try:
                response, _ = decoder.raw_decode(
                    raw, request_end + response_match.end()
                )
            except json.JSONDecodeError:
                response = {}
        request_entries.append({"request": request, "response": response})

    entries = max((recovered_entries, request_entries), key=len)
    if entries:
        return {"log": {"entries": entries}}

    # ── Fallback: regex-extract URLs and cookies from raw text ───────
    from urllib.parse import urlparse

    url_pattern = re.compile(r'"url"\s*:\s*"(https?://[^"]+)"')
    urls = url_pattern.findall(raw)
    if not urls:
        return None

    # Extract cookie objects: find "cookies": [...] blocks and parse
    # individual cookie {name, value, ...} objects inside them.
    cookie_pattern = re.compile(
        r'"name"\s*:\s*"([^"]+)"\s*,\s*"value"\s*:\s*"([^"]*)"'
    )
    # We only want cookies from request blocks (not response Set-Cookie).
    # Find "request" sections and extract cookies from within them.
    request_sections = list(re.finditer(r'"request"\s*:\s*\{', raw))

    entries = []
    for i, req_match in enumerate(request_sections):
        start = req_match.start()
        # Boundary: next request section or end of file
        end = request_sections[i + 1].start() if i + 1 < len(request_sections) else len(raw)
        section = raw[start:end]

        # Extract the URL from this request
        url_m = url_pattern.search(section)
        req_url = url_m.group(1) if url_m else ""

        # Extract cookies from the request section
        cookies_start = section.find('"cookies"')
        req_cookies = []
        if cookies_start != -1:
            # Find the array boundaries
            arr_start = section.find('[', cookies_start)
            arr_end = section.find(']', arr_start) if arr_start != -1 else -1
            if arr_start != -1 and arr_end != -1:
                cookies_text = section[arr_start:arr_end + 1]
                for cm in cookie_pattern.finditer(cookies_text):
                    req_cookies.append({"name": cm.group(1), "value": cm.group(2)})

        entries.append({
            "request": {
                "url": req_url,
                "cookies": req_cookies,
            }
        })

    return {"log": {"entries": entries}}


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
        har = _parse_har_lenient(raw)
    except OSError:
        return None
    if not har:
        return None

    entries = har.get("log", {}).get("entries", [])

    # Count direct request hosts separately from Referer/Origin fallbacks so an
    # incidental link to another system cannot outweigh the recorded traffic.
    from collections import Counter
    direct_hosts = Counter()
    referenced_hosts = Counter()
    for entry in entries:
        url = entry.get("request", {}).get("url", "")
        try:
            host = urlparse(url).hostname
            if host:
                direct_hosts[host.lower()] += 1
        except Exception:
            continue
        # Also check Referer and Origin headers (catches cases where the main
        # page navigation wasn't recorded but sub-resources reference it)
        for header in entry.get("request", {}).get("headers", []):
            hname = header.get("name", "").lower()
            if hname in ("referer", "origin"):
                try:
                    h = urlparse(header.get("value", "")).hostname
                    if h:
                        referenced_hosts[h.lower()] += 1
                except Exception:
                    pass

    if not direct_hosts and not referenced_hosts:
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

    # Direct requests are authoritative. Referer/Origin hosts are only a
    # fallback for exports that omitted the main page request.
    direct_scores: dict[str, int] = {}
    referenced_scores: dict[str, int] = {}
    for sys_name, sys_cfg in systems.items():
        if sys_cfg.get("disabled"):
            continue
        # Skip public systems (no login)
        if not sys_cfg.get("login_url"):
            continue
        sys_domains = set()
        configured_host = sys_cfg.get("host")
        if configured_host:
            sys_domains.add(str(configured_host).lower())
        login_host = urlparse(sys_cfg.get("login_url", "")).hostname
        if login_host:
            sys_domains.add(login_host.lower())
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
        direct_score = sum(direct_hosts[domain] for domain in sys_domains)
        referenced_score = sum(referenced_hosts[domain] for domain in sys_domains)
        if direct_score:
            direct_scores[sys_name] = direct_score
        elif referenced_score:
            referenced_scores[sys_name] = referenced_score

    scores = direct_scores or referenced_scores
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


def _parse_cookie_expiry(value) -> int | None:
    """Parse a HAR cookie expiry (ISO 8601 or HTTP date) to epoch seconds."""
    if not value or not isinstance(value, str):
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        return int(parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError):
        return None


def import_cookies_to_session(cookies_file: str, system_name: str, output_dir: str,
                              evidence_urls: list[str] | None = None) -> str:
    """Import cookies from a HAR file (Firefox DevTools export) into a Playwright session JSON.

    To export: open Firefox DevTools → Network tab → record page load → gear icon → Save All As HAR.
    Also supports Firefox cookie txt files as fallback.

    If *evidence_urls* is provided, AWS console cookies are promoted to the
    correct parent domain and duplicated across all region subdomains.

    Also extracts bearer tokens from Authorization headers in the HAR for
    systems that require API-level auth (e.g. JAMF Pro SPAs).

    Returns the path to the generated session JSON file.
    """
    cookies_path = Path(cookies_file)
    if not cookies_path.exists():
        print(f"Error: cookie file not found: {cookies_file}")
        sys.exit(1)

    pw_cookies = []
    raw = cookies_path.read_text(encoding="utf-8", errors="replace")
    is_har = cookies_path.suffix.lower() == ".har" or raw.lstrip("\ufeff \t\r\n").startswith("{")

    # Detect format: HAR (JSON) vs Firefox txt
    bearer_token = None
    auth_bearer_token = None
    bearer_hosts: dict[str, set[str]] = {}
    if is_har:
        # HAR format
        har = _parse_har_lenient(raw)
        if not har:
            print(f"Error: could not parse HAR file: {cookies_file}")
            sys.exit(1)
        seen = {}  # key -> pw_cookie (last occurrence wins for freshness)
        # Request cookies carry no expiry; take it from the response that set the same value.
        set_cookie_expiry: dict[tuple[str, str], int] = {}
        for entry in har.get("log", {}).get("entries", []):
            for cookie in entry.get("response", {}).get("cookies", []) or []:
                expires_at = _parse_cookie_expiry(cookie.get("expires"))
                if cookie.get("name") and expires_at:
                    set_cookie_expiry[(cookie["name"], cookie.get("value", ""))] = expires_at
        for entry in har.get("log", {}).get("entries", []):
            # Extract domain from request URL for cookies missing domain
            request_url = entry.get("request", {}).get("url", "")
            try:
                from urllib.parse import urlparse
                parsed = urlparse(request_url)
                request_domain = parsed.hostname or ""
            except Exception:
                request_domain = ""

            # Prefer a token that the HAR records as accepted by JAMF's auth API.
            for header in entry.get("request", {}).get("headers", []):
                hname = header.get("name", "").lower()
                hval = header.get("value", "")
                if hname == "authorization" and hval.startswith("Bearer "):
                    bearer_token = hval.split(" ", 1)[1]
                    if request_domain:
                        bearer_hosts.setdefault(bearer_token, set()).add(request_domain)
                    response_status = entry.get("response", {}).get("status", 0)
                    if parsed.path == "/api/v1/auth" and 200 <= response_status < 300:
                        auth_bearer_token = bearer_token

            for cookie in entry.get("request", {}).get("cookies", []):
                domain = cookie.get("domain", "") or request_domain
                path = cookie.get("path", "/") or "/"
                key = (cookie["name"], domain, path)
                pw_cookie = {
                    "name": cookie["name"],
                    "value": cookie.get("value", ""),
                    "domain": domain,
                    "path": path,
                    "httpOnly": cookie.get("httpOnly", False),
                    "secure": cookie.get("secure", False),
                    "sameSite": cookie.get("sameSite", "Lax"),
                }
                expires_at = _parse_cookie_expiry(cookie.get("expires"))
                if expires_at:
                    pw_cookie["expires"] = expires_at
                set_expiry = set_cookie_expiry.get((pw_cookie["name"], pw_cookie["value"]))
                if set_expiry and "expires" not in pw_cookie:
                    pw_cookie["expires"] = set_expiry
                seen[key] = pw_cookie  # last occurrence wins (freshest value)
        pw_cookies = list(seen.values())
        bearer_token = auth_bearer_token or bearer_token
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
    if is_har:
        session["source_har_mtime"] = cookies_path.stat().st_mtime
        session["source_har_path"] = str(cookies_path.resolve())
    if bearer_token:
        session["bearer_token"] = bearer_token
        session["bearer_hosts"] = sorted(bearer_hosts.get(bearer_token, set()))
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    session_path = out_dir / f"{system_name}.har.json"
    with open(session_path, "w") as f:
        json.dump(session, f, indent=2)

    scope_note = f" ({scope_fixed} scope-fixed)" if scope_fixed else ""
    bearer_note = " + bearer token" if bearer_token else ""
    print(f"  [{system_name.upper()}] Imported {len(pw_cookies)} cookies{scope_note}{bearer_note} -> {session_path}")
    return str(session_path)


def build_output_dir(base: str) -> Path:
    """Build the output directory path, optionally including today's date."""
    output = Path(base)
    if USE_DATE_FOLDER:
        output = output / datetime.now().strftime("%Y-%m-%d")
    return output


def resolve_static_url_variables(systems: dict) -> int:
    """Expand static URL templates into capture-ready evidence items."""
    resolved_count = 0
    for system_name, system_config in systems.items():
        expanded_items = []
        for item in system_config.get("evidence", []):
            template = item.get("url_template")
            if not template:
                expanded_items.append(item)
                continue
            try:
                resolved = expand_static_url_item(item)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid static URL variable in {system_name}/"
                    f"{item.get('file_name', '?')}: {exc}"
                ) from exc
            expanded_items.extend(resolved)
            resolved_count += len(resolved)
        system_config["evidence"] = expanded_items
    return resolved_count


# CSS rules to hide cookie/consent banners, keyed by system name.
BANNER_CSS = {
    "aws": '[id^="awsccc"] { display: none !important; } #console-nav-footer-inner { display: none !important; }',
}

# JavaScript to run after page load, before screenshot.
SYSTEM_JS = {
    "jira": """() => {
        // Jira's ticket view has a scrollable main content area inside a fixed
        // sidebar layout.  For fullpage screenshots we need to:
        // 1) Make the sidebars stay in-flow (not fixed/sticky) so they don't
        //    overlap when the viewport expands.
        // 2) Expand the main content scroll container so nothing is clipped.
        // 3) Remove height constraints on the content wrappers.

        // Convert fixed/sticky nav elements to relative so they stay in-flow
        const navEls = document.querySelectorAll(
            'nav, [data-testid*="sidebar"], [data-testid*="navigation"]'
        );
        for (const el of navEls) {
            const pos = getComputedStyle(el).position;
            if (pos === 'fixed' || pos === 'sticky') {
                el.style.setProperty('position', 'relative', 'important');
            }
        }

        // Find the main scrollable content area and expand it
        const scrollables = document.querySelectorAll(
            '[data-testid="issue.views.issue-details.issue-layout.container"],'
            + '[role="main"],'
            + '[data-testid="Content"]'
        );
        for (const el of scrollables) {
            el.style.setProperty('overflow', 'visible', 'important');
            el.style.setProperty('height', 'auto', 'important');
            el.style.setProperty('max-height', 'none', 'important');
        }

        // Remove height: 100vh / 100% constraints on wrapper elements
        for (const el of document.querySelectorAll('*')) {
            const s = getComputedStyle(el);
            if (s.height && (s.height.includes('vh') || s.height === '100%')) {
                const tag = el.tagName.toLowerCase();
                if (tag !== 'html' && tag !== 'body') {
                    el.style.setProperty('height', 'auto', 'important');
                }
            }
        }
    }""",
}


def hide_banners(page, system_name: str):
    """Inject CSS and run JS to fix page layout before screenshot."""
    name = system_name
    prefix = system_name.split("-")[0]

    # Run JS first (e.g. collapse sidebar) so the page re-layouts
    js = SYSTEM_JS.get(name) or SYSTEM_JS.get(prefix)
    if js:
        try:
            page.evaluate(js)
            time.sleep(1)  # Let the page re-layout after JS interaction
        except Exception:
            pass

    # Then inject CSS overrides
    css = BANNER_CSS.get(name) or BANNER_CSS.get(prefix)
    if css:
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
    page = urlparse(page_url)
    target = urlparse(target_url)
    page_host = page.hostname or ""
    target_host = target.hostname or ""
    page_path = page.path.lower()
    if page_host == target_host:
        return any(part in page_path for part in ("/login", "/signin", "/sso/"))
    return any(pat in page_url for pat in _LOGIN_URL_PATTERNS)


def _page_looks_like_login(page, target_url: str) -> bool:
    """Detect URL-based and rendered login pages, including same-host forms."""
    if _looks_like_login_redirect(page.url, target_url):
        return True
    try:
        title = page.title().lower()
        if "login" in title or "sign in" in title or "signin" in title:
            return True
        return page.locator(
            'input[type="password"], input[type="email"]'
        ).filter(visible=True).count() > 0
    except Exception:
        return False


def _page_has_visible_loader(page) -> bool:
    """Return whether the rendered page still has a visible loading indicator."""
    try:
        return page.locator(
            '[aria-busy="true"], [role="progressbar"], .loading, .loader, '
            '.spinner, [class*="spinner" i], [class*="loading-overlay" i]'
        ).evaluate_all("""elements => elements.some((element) => {
            const style = getComputedStyle(element);
            const rect = element.getBoundingClientRect();
            return style.display !== 'none' &&
                style.visibility !== 'hidden' &&
                Number(style.opacity) !== 0 &&
                rect.width > 0 && rect.height > 0;
        })""")
    except Exception:
        return False


def _wait_for_page_ready(page, timeout_ms=PAGE_TIMEOUT_MS) -> bool:
    """Wait for loading and rendering to settle; return False for a stuck loader.

    First waits for the 'load' event (DOM + all subresources), then waits
    up to NETWORK_IDLE_TIMEOUT_MS for the network to go idle.  Pages with
    constant polling (analytics, WebSockets) will proceed after the idle
    timeout. Finally, visible loading indicators must clear and the rendered
    DOM must remain stable across three polls.
    """
    try:
        page.wait_for_load_state("load", timeout=timeout_ms)
    except PlaywrightTimeout:
        pass
    try:
        page.wait_for_load_state(
            "networkidle", timeout=min(timeout_ms, NETWORK_IDLE_TIMEOUT_MS)
        )
    except PlaywrightTimeout:
        pass  # page loaded but still has active connections; proceed anyway

    try:
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
    except Exception:
        pass

    # Network-idle alone is insufficient for SPAs: framework rendering may
    # continue after the final API response. Require visible loaders to clear
    # and the rendered content dimensions to remain stable across three polls.
    try:
        page.wait_for_function(
            """() => {
                const selectors = [
                    '[aria-busy="true"]',
                    '[role="progressbar"]',
                    '.loading',
                    '.loader',
                    '.spinner',
                    '[class*="spinner" i]',
                    '[class*="loading-overlay" i]'
                ];
                const visible = (element) => {
                    const style = getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' &&
                        style.visibility !== 'hidden' &&
                        Number(style.opacity) !== 0 &&
                        rect.width > 0 && rect.height > 0;
                };
                if (selectors.some((selector) =>
                    Array.from(document.querySelectorAll(selector)).some(visible))) {
                    window.__captureRenderState = null;
                    return false;
                }
                const body = document.body;
                if (!body || document.readyState !== 'complete') return false;
                const signature = [
                    body.innerText.length,
                    body.scrollWidth,
                    body.scrollHeight,
                    body.getElementsByTagName('*').length
                ].join(':');
                const state = window.__captureRenderState;
                window.__captureRenderState = state && state.signature === signature
                    ? {signature, stable: state.stable + 1}
                    : {signature, stable: 1};
                return window.__captureRenderState.stable >= 3;
            }""",
            timeout=min(timeout_ms, RENDER_STABLE_TIMEOUT_MS),
            polling=500,
        )
    except PlaywrightTimeout:
        return not _page_has_visible_loader(page)
    return True


# ── DOM-level censoring ─────────────────────────────────────────────────────


def build_censor_args(censor_cfg: dict, system_name: str) -> tuple[list[dict], list[str]]:
    """Build JS-ready pattern and string lists for a given system.

    Returns (patterns, strings) where:
      patterns = [{"regex": "<JS regex source>", "flags": "gi", "label": "..."}, ...]
      strings  = ["literal1", "literal2", ...]
    """
    patterns = []
    for p in censor_cfg.get("global_patterns", []):
        src = p["pattern"]
        label = p.get("label", "")
        patterns.append({"regex": src, "flags": "gi", "label": label})

    for p in censor_cfg.get("system_patterns", {}).get(system_name, []):
        src = p["pattern"]
        label = p.get("label", "")
        patterns.append({"regex": src, "flags": "gi", "label": label})

    strings = list(censor_cfg.get("global_strings", []))
    strings.extend(censor_cfg.get("system_strings", {}).get(system_name, []))

    return patterns, strings


def censor_page_text(page, censor_cfg: dict, system_name: str) -> int:
    """Replace visible text matching censor patterns/strings with styled spans.

    Uses a TreeWalker over all text nodes + input/textarea values.
    Matched text is wrapped in a <span> with configurable inline CSS
    (default: black background + black text).
    Returns the number of replacements made.
    """
    patterns, strings = build_censor_args(censor_cfg, system_name)
    if not patterns and not strings:
        return 0

    dom_cfg = censor_cfg.get("dom", {})
    replacement_style = dom_cfg.get("replacement_style", "background:#000; color:#000")

    count = page.evaluate("""
        ([patterns, strings, style]) => {
            let count = 0;

            // Build compiled regexes
            const regexes = [];
            for (const p of patterns) {
                try {
                    regexes.push(new RegExp(p.regex, p.flags));
                } catch (e) {
                    // Skip invalid regex
                }
            }

            // Test if text has any match (without modifying it)
            function hasMatch(text) {
                for (const re of regexes) {
                    re.lastIndex = 0;
                    if (re.test(text)) return true;
                }
                for (const s of strings) {
                    if (s && text.includes(s)) return true;
                }
                return false;
            }

            // Replace matches in text, returning HTML with styled spans
            function censorToHtml(text) {
                let result = text;
                for (const re of regexes) {
                    re.lastIndex = 0;
                    const after = result.replace(re, (m) => {
                        count++;
                        return '<span style="' + style + '">' + m + '</span>';
                    });
                    result = after;
                }
                for (const s of strings) {
                    if (s && result.includes(s)) {
                        count++;
                        result = result.replaceAll(s,
                            '<span style="' + style + '">' + s + '</span>');
                    }
                }
                return result;
            }

            // Replace in a single text value (for inputs — plain text only)
            function censorText(text) {
                let result = text;
                for (const re of regexes) {
                    re.lastIndex = 0;
                    const after = result.replace(re, '\\u2588\\u2588\\u2588\\u2588');
                    if (after !== result) count++;
                    result = after;
                }
                for (const s of strings) {
                    if (s && result.includes(s)) {
                        result = result.replaceAll(s, '\\u2588\\u2588\\u2588\\u2588');
                        count++;
                    }
                }
                return result;
            }

            // Walk all text nodes — collect first, then modify
            const walker = document.createTreeWalker(
                document.documentElement,
                NodeFilter.SHOW_TEXT,
                null
            );
            const textNodes = [];
            let node;
            while ((node = walker.nextNode())) {
                const text = node.nodeValue;
                if (text && text.trim() && hasMatch(text)) {
                    textNodes.push(node);
                }
            }

            for (const tn of textNodes) {
                const parent = tn.parentNode;
                if (!parent) continue;
                // Skip script/style elements
                const tag = parent.tagName;
                if (tag === 'SCRIPT' || tag === 'STYLE') continue;
                const span = document.createElement('span');
                span.innerHTML = censorToHtml(tn.nodeValue);
                parent.replaceChild(span, tn);
            }

            // Censor input and textarea values (plain text replacement)
            for (const el of document.querySelectorAll('input, textarea')) {
                const orig = el.value;
                if (!orig) continue;
                const censored = censorText(orig);
                if (censored !== orig) {
                    el.value = censored;
                }
            }

            return count;
        }
    """, [patterns, strings, replacement_style])

    return count or 0


def hide_sticky_elements(page, system_name: str = ""):
    """Convert position:fixed/sticky elements so they don't float over full-page screenshots.

    For systems with SYSTEM_JS that already handles layout (e.g. Jira),
    we convert to 'relative' to keep elements in document flow.
    For other systems, 'absolute' works fine (banners, navbars).
    """
    has_system_js = bool(
        SYSTEM_JS.get(system_name) or SYSTEM_JS.get(system_name.split("-")[0])
    )
    target_pos = "relative" if has_system_js else "absolute"
    try:
        page.evaluate(f"""
            (() => {{
                for (const el of document.querySelectorAll('*')) {{
                    const style = getComputedStyle(el);
                    if (style.position === 'fixed') {{
                        const before = el.getBoundingClientRect();
                        el.style.setProperty('position', '{target_pos}', 'important');
                        if ('{target_pos}' !== 'absolute') continue;
                        // Absolute is relative to another box: keep the panel where it was on screen
                        const dx = before.left - el.getBoundingClientRect().left;
                        if (Math.abs(dx) > 1) {{
                            const left = parseFloat(getComputedStyle(el).left) || 0;
                            el.style.setProperty('left', (left + dx) + 'px', 'important');
                            el.style.setProperty('right', 'auto', 'important');
                        }}
                        el.style.setProperty('width', before.width + 'px', 'important');
                    }} else if (style.position === 'sticky') {{
                        // Sticky elements (e.g. side menus) still take up space in the layout.
                        el.style.setProperty('position', 'relative', 'important');
                    }}
                }}
            }})()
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

                // Find actually-scrollable containers (have hidden overflow content).
                // Skip collapsed sections, off-screen drawers and narrow side menus:
                // expanding those stretches the page without showing evidence.
                const scrollables = [];
                const sideColumns = [];
                for (const el of document.querySelectorAll('*')) {
                    const s = getComputedStyle(el);
                    const ovY = s.overflowY || s.overflow;
                    if ((ovY === 'auto' || ovY === 'scroll' || ovY === 'hidden') &&
                        el.scrollHeight > el.clientHeight + 10) {
                        const r = el.getBoundingClientRect();
                        if (el.clientHeight < 5) continue;
                        if (r.right <= 0 || r.left >= window.innerWidth) continue;
                        if (r.width < window.innerWidth * 0.4 &&
                            (r.left <= 20 || r.right >= window.innerWidth - 20)) {
                            sideColumns.push(el);
                            continue;
                        }
                        scrollables.push(el);
                    }
                }

                // Keep side menus at their on-screen height so they don't grow with the page
                for (const el of sideColumns) {
                    const h = el.clientHeight + 'px';
                    el.style.setProperty('height', h, 'important');
                    el.style.setProperty('max-height', h, 'important');
                    el.style.setProperty('overflow-y', 'hidden', 'important');
                }

                // Expand each scrollable container and unconstrain ancestors
                for (const el of scrollables) {
                    const fullH = el.scrollHeight;
                    el.scrollTop = 0;
                    el.style.setProperty('overflow-y', 'visible', 'important');
                    el.style.setProperty('height', fullH + 'px', 'important');
                    el.style.setProperty('max-height', 'none', 'important');

                    // Walk up ancestors and remove vertical height constraints
                    let parent = el.parentElement;
                    while (parent && parent !== document.documentElement) {
                        const ps = getComputedStyle(parent);
                        const pov = ps.overflowY;
                        if (pov === 'hidden' || pov === 'auto' || pov === 'scroll' ||
                            ps.maxHeight !== 'none' ||
                            (ps.height && ps.height !== 'auto' &&
                             (ps.height.includes('vh') || ps.height.includes('px')))) {
                            parent.style.setProperty('overflow-y', 'visible', 'important');
                            parent.style.setProperty('height', 'auto', 'important');
                            parent.style.setProperty('max-height', 'none', 'important');
                        }
                        parent = parent.parentElement;
                    }
                }

                // Also fix html and body (vertical only)
                document.documentElement.style.setProperty('overflow-y', 'visible', 'important');
                document.documentElement.style.setProperty('height', 'auto', 'important');
                document.body.style.setProperty('overflow-y', 'visible', 'important');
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


# Login cookies whose expiry equals the session lifetime (AWS console, FleetDM,
# Atlassian, Cloudflare Access, Datadog, Splunk, SharePoint). Shell-style wildcards allowed.
SESSION_EXPIRY_COOKIES = (
    "aws-creds", "__Host-token", "tenant.session.token",
    "CF_Authorization", "dogweb", "splunkd_*", "FedAuth",
)
CONFIGURED_EXPIRY_SOURCE = "configured expiry"


def _jwt_expiry(token) -> float | None:
    """Return the ``exp`` claim of a JWT, or None if the value is not a JWT."""
    if not isinstance(token, str) or token.count(".") != 2:
        return None
    try:
        import base64
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        expires_at = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return float(expires_at) if expires_at else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def session_created_at(session_path: Path) -> float:
    """Return when a session was obtained (source HAR time for imports, else file time)."""
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
        return float(data.get("source_har_mtime", session_path.stat().st_mtime))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return session_path.stat().st_mtime


def session_expiry(
    session_path: Path,
    expiry_minutes: int | None = None,
    expiry_cookie: str | None = None,
) -> tuple[float | None, str]:
    """Return (expires_at, source) for a session, or (None, "unknown").

    Detects the Bearer token expiry and the expiry of the login cookie
    (*expiry_cookie*, or the known SESSION_EXPIRY_COOKIES). *expiry_minutes*
    after creation caps it, for servers that end sessions earlier than the
    cookie says (e.g. Entra sign-in policies). The earliest time wins.
    """
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}

    candidates: list[tuple[float, str]] = []
    bearer_expiry = _jwt_expiry(data.get("bearer_token"))
    if bearer_expiry:
        candidates.append((bearer_expiry, "Bearer token"))

    cookie_names = (expiry_cookie,) if expiry_cookie else SESSION_EXPIRY_COOKIES
    for cookie in data.get("cookies", []):
        name = cookie.get("name", "")
        if not any(fnmatchcase(name, pattern) for pattern in cookie_names):
            continue
        expires_at = _jwt_expiry(cookie.get("value"))
        if not expires_at:
            raw = cookie.get("expires") or -1
            if raw > 0:
                expires_at = raw / 1000 if raw > 10_000_000_000 else raw
        if expires_at:
            candidates.append((float(expires_at), f"cookie {cookie['name']}"))

    if expiry_minutes:
        candidates.append((
            session_created_at(session_path) + expiry_minutes * 60,
            CONFIGURED_EXPIRY_SOURCE,
        ))
    return min(candidates) if candidates else (None, "unknown")


def session_expired(
    session_path: Path,
    expiry_minutes: int | None = None,
    expiry_cookie: str | None = None,
    skew_seconds: int = 30,
) -> bool:
    """Return whether a session's detected or configured expiry has passed."""
    expires_at, _ = session_expiry(session_path, expiry_minutes, expiry_cookie)
    return expires_at is not None and time.time() >= expires_at - skew_seconds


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
                 force_login: bool = False, force_headed: bool = False,
                 proxy: str | None = None):
    """Launch a browser and navigate to the login page.

    Returns (page, browser, context, needs_login).
    If a session_file is configured and exists, loads it into the context
    and skips manual login.  When *force_login* is True the existing session
    is ignored so the user can re-authenticate (used by Login & Save).
    When *force_headed* is True, always use a visible browser window.
    When *proxy* is set (e.g. '127.0.0.1:8080'), routes traffic through it.
    """
    launch_args = {"headless": False, "args": ["--start-maximized", "--no-focus-on-navigate"]}
    session_file = system_config.get("session_file")
    session_disabled = system_config.get("session_disabled", False)
    session_path = Path(session_file) if session_file and not session_disabled else None
    session_is_expired = bool(
        session_path
        and session_path.exists()
        and session_expired(
            session_path, system_config.get("session_expiry_minutes"),
            system_config.get("session_expiry_cookie"),
        )
    )
    has_session = (
        session_path and session_path.exists() and not force_login and not session_is_expired
    )
    login_url = system_config.get("login_url")

    if session_is_expired:
        print(f"  [{system_name.upper()}] Session expired — login required")

    # Use headless mode when we won't need user interaction (session loaded
    # or public site).  This keeps browsers entirely in the background.
    needs_headed = (not has_session and bool(login_url)) or force_headed
    if not needs_headed:
        launch_args = {"headless": True}

    if has_session:
        _sanitize_session_file(session_path)

    # In headless mode, set a wide viewport since there's no window to maximize.
    # In headed mode, no_viewport=True lets --start-maximized control the size.
    sys_viewport = system_config.get("viewport", {"width": 1920, "height": 1080})
    viewport_opts = (
        {"viewport": sys_viewport}
        if not needs_headed
        else {"no_viewport": True}
    )

    proxy_opts = {"proxy": {"server": f"http://{proxy}"}, "ignore_https_errors": True} if proxy else {}

    if profile_dir:
        profile_path = Path(profile_dir) / system_name
        profile_path.mkdir(parents=True, exist_ok=True)
        context = pw.chromium.launch_persistent_context(
            str(profile_path), **launch_args, **viewport_opts, **proxy_opts,
            **(dict(storage_state=str(session_path)) if has_session else {}),
        )
        page = context.pages[0] if context.pages else context.new_page()
        browser = None
    else:
        browser = pw.chromium.launch(**launch_args)
        context = browser.new_context(
            **viewport_opts, **proxy_opts,
            **(dict(storage_state=str(session_path)) if has_session else {}),
        )
        page = context.new_page()

    needs_login = False

    # ── Bearer token injection for SPA systems (e.g. JAMF Pro) ───────
    # If the session file contains a bearer_token, set up request
    # interception to inject it on API calls and fake the token endpoint.
    if has_session and session_path:
        try:
            session_data = json.loads(session_path.read_text(encoding="utf-8"))
            bearer_token = session_data.get("bearer_token")
            bearer_hosts = set(session_data.get("bearer_hosts", []))
        except Exception:
            bearer_token = None
            bearer_hosts = set()
        if bearer_token:
            import base64 as _b64
            # Decode JWT expiry for the fake token response
            exp_ts = 0
            try:
                parts = bearer_token.split(".")
                payload_b64 = parts[1] + "=" * (4 - len(parts[1]) % 4)
                jwt_data = json.loads(_b64.b64decode(payload_b64))
                exp_ts = jwt_data.get("exp", 0)
                from datetime import timezone
                exp_iso = datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                )
            except Exception:
                exp_iso = "2099-01-01T00:00:00.000Z"

            def _bearer_route_handler(route, request, _token=bearer_token, _exp=exp_iso):
                """Intercept API requests: fake token endpoint + inject bearer."""
                if "/api/v1/auth/token" in request.url:
                    body = json.dumps({"token": _token, "expires": _exp})
                    route.fulfill(status=200, content_type="application/json", body=body)
                else:
                    from urllib.parse import urlparse
                    request_host = urlparse(request.url).hostname or ""
                    if not bearer_hosts or request_host in bearer_hosts:
                        headers = {**request.headers, "authorization": f"Bearer {_token}"}
                        route.continue_(headers=headers)
                    else:
                        route.continue_()

            # Route on the context so ALL pages (including new tabs) get interception
            context.route("**/*" if bearer_hosts else "**/api/**", _bearer_route_handler)

            storage_config = system_config.get("bearer_local_storage", {})
            storage_origin = storage_config.get("origin")
            storage_token_key = storage_config.get("token_key")
            if storage_origin and storage_token_key:
                storage_values = {storage_token_key: bearer_token}
                storage_expiry_key = storage_config.get("expiry_key")
                if storage_expiry_key and exp_ts:
                    storage_values[storage_expiry_key] = str(exp_ts * 1000)
                context.add_init_script(
                    """(() => {
                        if (location.origin !== %s) return;
                        const values = %s;
                        for (const [key, value] of Object.entries(values)) {
                            localStorage.setItem(key, value);
                        }
                    })();""" % (json.dumps(storage_origin), json.dumps(storage_values))
                )
            system_config["_has_bearer"] = True
            print(f"  [{system_name.upper()}] Bearer token active (expires {exp_iso})")

    if has_session:
        print(f"  [{system_name.upper()}] Session loaded from {session_path}")
        _warm_up(page, system_name, system_config)
    elif login_url:
        print(f"  [{system_name.upper()}] Opening login: {login_url}")
        # Register init script BEFORE navigation — runs on every page load automatically
        context.add_init_script(_login_badge_script(system_name, system_config))
        page.goto(login_url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        needs_login = True
    else:
        print(f"  [{system_name.upper()}] Public site — no login needed")

    return page, browser, context, needs_login


def _warm_up(page, system_name: str, system_config: dict):
    """Open the first evidence URL once so SSO redirects finish before parallel tabs race on them."""
    warmup_url = next(iter(evidence_urls(system_config)), None)
    warmup_url = warmup_url or system_config.get("_test_url") or system_config.get("login_url")
    if not warmup_url:
        return
    print(f"  [{system_name.upper()}] Warming up session...", end="", flush=True)
    try:
        page.goto(warmup_url, timeout=PAGE_TIMEOUT_MS, wait_until="load")
        # Silent SSO can keep redirecting after "load" (e.g. Jamf's ?oidcToken= hop);
        # parallel tabs racing on an unfinished sign-in end on the login page.
        last_url, stable_since, deadline = page.url, time.monotonic(), time.monotonic() + 30
        while time.monotonic() - stable_since < 3 and time.monotonic() < deadline:
            page.wait_for_timeout(500)
            if page.url != last_url:
                last_url, stable_since = page.url, time.monotonic()
    except PlaywrightTimeout:
        pass  # proceed with best effort
    print(f"\r  [{system_name.upper()}] Session ready" + " " * 30)


def _login_badge_script(system_name: str, system_config: dict) -> str:
    """Init script showing the system name (and login hint) on the login page."""
    tag = system_name.upper()
    hint = system_config.get("login_hint", "")
    return """(() => {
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
        })()"""


# ── Interactive: one shared real-Chrome profile ──────────────────────────────────
# Real Google Chrome with the company-managed Microsoft SSO extension passes
# Microsoft's device-compliance check, which the bundled Chromium cannot.
INTERACTIVE_METHOD = "interactive"
# Older configs used "entra" (now "interactive") and "login" (now "isolated").
SESSION_METHOD_ALIASES = {"entra": "interactive", "login": "isolated"}


def normalize_session_hints(config: dict) -> dict:
    for system in (config.get("systems") or {}).values():
        if isinstance(system, dict) and system.get("session_hint") in SESSION_METHOD_ALIASES:
            system["session_hint"] = SESSION_METHOD_ALIASES[system["session_hint"]]
    return config
CHROME_PROFILE_DIR = _APP_DIR / "sessions" / "chrome-profile"
# Playwright's defaults block the policy-installed extensions and their downloads.
CHROME_IGNORED_DEFAULT_ARGS = [
    "--disable-extensions", "--disable-background-networking",
    "--disable-component-update", "--disable-default-apps",
    "--disable-component-extensions-with-background-pages",
]


def is_interactive(system_config: dict) -> bool:
    return system_config.get("session_hint") == INTERACTIVE_METHOD


def launch_chrome_profile(pw, headless: bool, proxy: str | None = None,
                          viewport: dict | None = None):
    """Open the shared Chrome profile (only one browser can use it at a time)."""
    CHROME_PROFILE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    return pw.chromium.launch_persistent_context(
        str(CHROME_PROFILE_DIR), channel="chrome", headless=headless,
        ignore_default_args=CHROME_IGNORED_DEFAULT_ARGS,
        **({"viewport": viewport or {"width": 1920, "height": 1080}} if headless
           else {"no_viewport": True, "args": ["--start-maximized"]}),
        **({"proxy": {"server": f"http://{proxy}"}, "ignore_https_errors": True} if proxy else {}),
    )


def interactive_session_path(system_name: str, system_config: dict) -> Path:
    return Path(system_config.get("session_file") or f"sessions/{system_name}.login.json")


def system_storage_state(context, system_config: dict) -> dict:
    """The shared profile holds every system's cookies; keep only this system's."""
    from urllib.parse import urlparse
    urls = evidence_urls(system_config) + [system_config.get("login_url") or ""]
    hosts = {urlparse(u).hostname for u in urls if u} - {None}

    def matches(domain: str) -> bool:
        domain = domain.lstrip(".")
        return any(h == domain or h.endswith("." + domain) for h in hosts)

    return {"cookies": [c for c in context.cookies() if matches(c["domain"])], "origins": []}


def open_interactive_browser(pw, systems: dict[str, dict], force_login: bool = False,
                       force_headed: bool = False, proxy: str | None = None):
    """Open one Chrome window/context for all Interactive systems, one tab each.

    Returns (context, pages_by_system, systems_needing_login), or None if Chrome can't start.
    """
    ready, needs_login = {}, []
    for name, cfg in systems.items():
        path = interactive_session_path(name, cfg)
        usable = (
            not force_login and not cfg.get("session_disabled") and path.exists()
            and not session_expired(path, cfg.get("session_expiry_minutes"),
                                    cfg.get("session_expiry_cookie"))
        )
        if usable:
            ready[name] = path
        else:
            if path.exists() and not force_login:
                print(f"  [{name.upper()}] Session expired — login required")
            needs_login.append(name)

    headless = not needs_login and not force_headed
    try:
        context = launch_chrome_profile(pw, headless=headless, proxy=proxy)
    except Exception as exc:
        print(f"  ✗ Google Chrome could not open the Interactive profile: {exc}")
        print("    Check that Google Chrome is installed and that no other bot run is using it.")
        return None

    # Only fill in cookies the profile lost (browser-session ones): the profile's
    # own copies may be newer, and sites like Jamf reject the older ones.
    present = {(c["name"], c["domain"], c["path"]) for c in context.cookies()}
    for path in ready.values():
        _sanitize_session_file(path)
        saved = json.loads(path.read_text(encoding="utf-8")).get("cookies", [])
        missing = [c for c in saved if (c["name"], c["domain"], c["path"]) not in present]
        if missing:
            context.add_cookies(missing)

    pages = {}
    blank = context.pages[0] if context.pages else None
    for name, cfg in systems.items():
        if name in ready and needs_login:
            # Keep the login window to the systems that need it; warmed up before capture
            print(f"  [{name.upper()}] Session loaded from {ready[name]} (Chrome profile)")
            pages[name] = None
            continue
        page, blank = (blank, None) if blank else (context.new_page(), None)
        pages[name] = page
        if name in ready:
            print(f"  [{name.upper()}] Session loaded from {ready[name]} (Chrome profile)")
            _warm_up(page, name, cfg)
        else:
            # The app's own page triggers the Microsoft sign-in and lands back on the app.
            target = next(iter(evidence_urls(cfg)), None) or cfg.get("_test_url") or cfg.get("login_url")
            print(f"  [{name.upper()}] Opening login in Chrome: {target}")
            page.add_init_script(_login_badge_script(name, cfg))
            page.goto(target, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
    return context, pages, needs_login


def _failed_system_entries(system_name: str, system_config: dict, error: str) -> list[dict]:
    """Run-log entries marking a system's evidence (or its login, if none) as failed."""
    print(f"  [{system_name.upper()}] \u2717 {error}")
    items = system_config.get("evidence") or [
        {"file_name": "(session)", "description": "Interactive login"}]
    return [{
        "system": system_name,
        "file_name": item.get("file_name", "?"),
        "description": item.get("description", ""),
        "category": item.get("category"),
        "url": item.get("url"),
        "status": "failed",
        "error": error,
        "file_path": None,
        "captured_at": None,
        "elapsed_s": None,
    } for item in items]


def close_browsers(browsers: list[tuple]):
    """Close every browser once (Interactive systems share one context)."""
    closed = set()
    for _name, _cfg, _page, browser, context in browsers:
        target = browser or context
        if id(target) not in closed:
            closed.add(id(target))
            target.close()


def _expand_clipped_iframes(page):
    """Expand iframes whose content is taller than the iframe element.

    AWS Console (and similar micro-frontend apps) render service content
    inside iframes that are sized to the viewport.  The actual document
    inside the iframe can be much taller.  This function detects such
    iframes, resizes them (and their parent containers) to the content
    height so that ``full_page=True`` captures everything.
    """
    try:
        for frame_el in page.query_selector_all("iframe"):
            frame = frame_el.content_frame()
            if not frame:
                continue
            try:
                content_h = frame.evaluate(
                    "() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
                )
                iframe_h = frame_el.evaluate(
                    "el => el.getBoundingClientRect().height"
                )
                if content_h > iframe_h + 20:
                    # Resize the iframe and unconstrain its ancestors vertically.
                    # Keep overflow-x constrained to avoid horizontal blowout.
                    frame_el.evaluate(
                        """(el, h) => {
                            el.style.setProperty('height', h + 'px', 'important');
                            el.style.setProperty('min-height', h + 'px', 'important');
                            el.style.setProperty('max-height', 'none', 'important');
                            let p = el.parentElement;
                            while (p && p !== document.documentElement) {
                                p.style.setProperty('overflow-y', 'visible', 'important');
                                p.style.setProperty('height', 'auto', 'important');
                                p.style.setProperty('max-height', 'none', 'important');
                                const pos = getComputedStyle(p).position;
                                if (pos === 'absolute' || pos === 'fixed') {
                                    p.style.setProperty('position', 'relative', 'important');
                                }
                                p = p.parentElement;
                            }
                        }""",
                        content_h,
                    )
            except Exception:
                continue
    except Exception:
        pass


def _find_visible_locator(page, selector: str, timeout_ms: int = 10000):
    """Find a visible selector in the main document or any child frame."""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        for frame in page.frames:
            locator = frame.locator(selector).first
            try:
                if locator.is_visible(timeout=250):
                    return locator
            except Exception:
                continue
        page.wait_for_timeout(100)
    return None


def _screenshot_page(page, item, file_path, system_name):
    """Apply capture_mode logic and take the screenshot."""
    tag = system_name.upper()
    if "viewport" in item:
        page.set_viewport_size(item["viewport"])

    # Pre-screenshot interaction: ordered clicks (e.g. dismiss a dialog, then press Run)
    for step in item.get("click_steps", []):
        selector = step["selector"]
        timeout_ms = int(step.get("timeout", 10)) * 1000
        el = _find_visible_locator(page, selector, timeout_ms)
        if el is None:
            if step.get("optional"):
                print(f"    [{tag}] [step] optional, not present: {selector}")
                continue
            raise RuntimeError(f"Required click step not visible: {selector}")
        el.scroll_into_view_if_needed(timeout=3000)
        el.click()
        print(f"    [{tag}] [step] clicked: {selector}")
        wait_for = step.get("wait_for")
        if wait_for and _find_visible_locator(page, wait_for, timeout_ms) is None:
            raise RuntimeError(f"Post-click selector not visible: {wait_for}")
        time.sleep(step.get("pause", 2))

    # Pre-screenshot interaction: click a single element (e.g. table row to open panel)
    if "click_selector" in item:
        click_sel = item["click_selector"]
        pause = item.get("click_pause", 2)
        click_timeout_ms = int(item.get("click_timeout", 10)) * 1000
        el = _find_visible_locator(page, click_sel, click_timeout_ms)
        if el is None:
            if item.get("click_wait_for_selector"):
                raise RuntimeError(f"Required click selector not visible: {click_sel}")
            print(f"    [{tag}] [click] selector not found: {click_sel}")
        else:
            el.scroll_into_view_if_needed(timeout=3000)
            el.click()
            print(f"    [{tag}] [click] clicked: {click_sel}")
            wait_selector = item.get("click_wait_for_selector")
            if wait_selector:
                if _find_visible_locator(page, wait_selector, click_timeout_ms) is None:
                    raise RuntimeError(
                        f"Post-click selector not visible: {wait_selector}"
                    )
            time.sleep(pause)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PlaywrightTimeout:
                pass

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
        hide_sticky_elements(page, system_name)
        expand_scrollable_containers(page)
        # Expand iframes whose content is taller than the iframe itself
        # (common in AWS Console micro-frontend pages).
        _expand_clipped_iframes(page)
        # Targeted expansion of a specific container (e.g. Okta data-list)
        if "expand_selector" in item:
            sel = item["expand_selector"]
            page.evaluate("""
                (selector) => {
                    const el = document.querySelector(selector);
                    if (!el) return;
                    // Expand the element itself
                    el.scrollTop = 0;
                    el.style.setProperty('overflow-y', 'visible', 'important');
                    el.style.setProperty('height', el.scrollHeight + 'px', 'important');
                    el.style.setProperty('max-height', 'none', 'important');
                    // Walk up and unconstrain every ancestor vertically
                    let p = el.parentElement;
                    while (p && p !== document.documentElement) {
                        p.style.setProperty('overflow-y', 'visible', 'important');
                        p.style.setProperty('height', 'auto', 'important');
                        p.style.setProperty('max-height', 'none', 'important');
                        p = p.parentElement;
                    }
                    document.documentElement.style.setProperty('overflow-y', 'visible', 'important');
                    document.documentElement.style.setProperty('height', 'auto', 'important');
                    document.body.style.setProperty('overflow-y', 'visible', 'important');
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
        # Measure visible content height: content still clipped by a container (side
        # menus kept at screen height, code editors' huge virtual layers) is ignored.
        heights = page.evaluate("""
            () => {
                const limits = new Map();
                const clipLimit = (el) => {
                    if (!el || el === document.documentElement || el === document.body) return Infinity;
                    if (limits.has(el)) return limits.get(el);
                    let limit = clipLimit(el.parentElement);
                    if (getComputedStyle(el).overflowY !== 'visible') {
                        limit = Math.min(limit, el.getBoundingClientRect().bottom + window.scrollY);
                    }
                    limits.set(el, limit);
                    return limit;
                };
                let raw = Math.max(
                    document.body.scrollHeight, document.body.offsetHeight,
                    document.documentElement.scrollHeight, document.documentElement.offsetHeight,
                );
                let visible = raw;
                for (const el of document.querySelectorAll('*')) {
                    const rect = el.getBoundingClientRect();
                    const bottom = rect.top + window.scrollY + rect.height;
                    if (bottom > raw) raw = bottom;
                    if (rect.height && bottom > visible) {
                        visible = Math.max(visible, Math.min(bottom, clipLimit(el.parentElement)));
                    }
                }
                return {raw, visible};
            }
        """)
        content_height = heights["visible"]
        if content_height > MAX_FULLPAGE_HEIGHT:
            content_height = MAX_FULLPAGE_HEIGHT - 50
            print(f"    [{tag}] [fullpage] page is {int(heights['visible'])}px tall; "
                  f"capturing the first {int(content_height)}px")
        vp = page.viewport_size or {"width": 1280}
        if content_height > vp.get("height", 720):
            page.set_viewport_size({"width": vp["width"], "height": int(content_height) + 50})
            page.wait_for_timeout(300)
        # The viewport now holds the whole page height. A viewport screenshot keeps the
        # width fixed; full_page=True would re-lay out the page at its overflow width.
        page.screenshot(path=str(file_path), full_page=False)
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
    censor_cfg: dict | None = None,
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
                # Skip items with unresolved dynamic URLs
                if "url" not in item:
                    dyn_key = item.get("dynamic_url", "unknown")
                    print(f"  [{tag}] [SKIP]  {item['file_name']} — dynamic URL '{dyn_key}' unresolved")
                    entry = {
                        "system": system_name,
                        "file_name": item["file_name"],
                        "description": item["description"],
                        "category": item.get("category"),
                        "url": None,
                        "status": "failed",
                        "error": f"Dynamic URL '{dyn_key}' could not be resolved",
                        "file_path": None,
                        "captured_at": None,
                        "elapsed_s": None,
                    }
                    entries.append(entry)
                    continue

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
                    _wait_for_page_ready(page, timeout_ms)

                    # If redirected to login/SSO, wait and retry once.
                    if _page_looks_like_login(page, item["url"]):
                        print(f"\r  [{tag}] [SSO]   {item['file_name']} — redirected to login, retrying...", flush=True)
                        page.wait_for_timeout(3000)
                        page.goto(item["url"], timeout=timeout_ms, wait_until="commit")
                        _wait_for_page_ready(page, timeout_ms)
                        if _page_looks_like_login(page, item["url"]):
                            raise RuntimeError(
                                "Session invalid or expired; re-import the HAR"
                            )

                    if "wait_for_selector" in item:
                        page.wait_for_selector(item["wait_for_selector"], timeout=timeout_ms)

                    # Pre-capture interaction: type text into a field and press Enter
                    if "type_text" in item:
                        selector = item.get("type_selector", "input")
                        page.wait_for_selector(selector, timeout=timeout_ms)
                        page.fill(selector, item["type_text"])
                        page.press(selector, "Enter")
                        _wait_for_page_ready(page, timeout_ms)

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
                    if _page_has_visible_loader(page):
                        print(
                            f"  [{tag}] [WARN]  {item['file_name']}"
                            " — loading indicator still visible; capturing anyway"
                        )
                    _screenshot_page(page, item, file_path, system_name)

                    # DOM-level censoring: take a second censored screenshot
                    # Page is already prepared (sticky hidden, containers expanded,
                    # viewport resized) — just censor text and re-screenshot.
                    if censor_cfg:
                        censored_dir = output_dir / "dom-censored" / system_name
                        censored_dir.mkdir(parents=True, exist_ok=True)
                        censored_path = censored_dir / f"{item['file_name']}.png"
                        n = censor_page_text(page, censor_cfg, system_name)
                        capture_mode = item.get("capture_mode", "viewport")
                        page.screenshot(path=str(censored_path),
                                        full_page=(capture_mode == "fullpage"))
                        entry["censored_path"] = str(censored_path.relative_to(output_dir))
                        if n:
                            print(f"  [{tag}] [CENS]  {item['file_name']}  ({n} replacements)")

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
    censor_cfg: dict | None = None,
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
                # Skip items with unresolved dynamic URLs
                if "url" not in item:
                    dyn_key = item.get("dynamic_url", "unknown")
                    print(f"  [{s.tag}] [SKIP]  {item['file_name']} — dynamic URL '{dyn_key}' unresolved")
                    entry = {
                        "system": s.name,
                        "file_name": item["file_name"],
                        "description": item["description"],
                        "category": item.get("category"),
                        "url": None,
                        "status": "failed",
                        "error": f"Dynamic URL '{dyn_key}' could not be resolved",
                        "file_path": None,
                        "captured_at": None,
                        "elapsed_s": None,
                    }
                    s.entries.append(entry)
                    continue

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
                _wait_for_page_ready(page, tms)

                if _page_looks_like_login(page, item["url"]):
                    print(
                        f"\r  [{s.tag}] [SSO]   {item['file_name']}"
                        " — redirected to login, retrying...",
                        flush=True,
                    )
                    page.wait_for_timeout(3000)
                    page.goto(item["url"], timeout=tms, wait_until="commit")
                    _wait_for_page_ready(page, tms)
                    if _page_looks_like_login(page, item["url"]):
                        raise RuntimeError(
                            "Session invalid or expired; re-import the HAR"
                        )

                if "wait_for_selector" in item:
                    page.wait_for_selector(
                        item["wait_for_selector"], timeout=tms
                    )

                if "type_text" in item:
                    sel = item.get("type_selector", "input")
                    page.wait_for_selector(sel, timeout=tms)
                    page.fill(sel, item["type_text"])
                    page.press(sel, "Enter")
                    _wait_for_page_ready(page, tms)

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
                if _page_has_visible_loader(page):
                    print(
                        f"  [{s.tag}] [WARN]  {item['file_name']}"
                        " — loading indicator still visible; capturing anyway"
                    )
                _screenshot_page(page, item, file_path, s.name)

                # DOM-level censoring: take a second censored screenshot
                # Page is already prepared (sticky hidden, containers expanded,
                # viewport resized) — just censor text and re-screenshot.
                if censor_cfg:
                    censored_dir = output_dir / "dom-censored" / s.name
                    censored_dir.mkdir(parents=True, exist_ok=True)
                    censored_path = censored_dir / f"{item['file_name']}.png"
                    n = censor_page_text(page, censor_cfg, s.name)
                    capture_mode = item.get("capture_mode", "viewport")
                    page.screenshot(path=str(censored_path),
                                    full_page=(capture_mode == "fullpage"))
                    entry["censored_path"] = str(censored_path.relative_to(output_dir))
                    if n:
                        print(f"  [{s.tag}] [CENS]  {item['file_name']}  ({n} replacements)")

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
        filtered_system = {"evidence": items}
        resolve_static_url_variables({system_name: filtered_system})
        items = filtered_system["evidence"]
        if not items:
            continue
        login_label = system.get('login_url') or 'public site'
        print(f"  {system_name.upper()} (login: {login_label})")
        for item in items:
            file_path = output_dir / system_name / f"{item['file_name']}.png"
            print(f"    - {item['file_name']}")
            url_display = item.get('url') or f"<dynamic: {item.get('dynamic_url', '?')}>"
            print(f"      URL: {url_display}")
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
        "--headed",
        action="store_true",
        help="Force visible browser window even when sessions are loaded (useful for debugging)",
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
    parser.add_argument(
        "--censor",
        action="store_true",
        help="Apply DOM-level text censoring during capture (produces a second censored screenshot per item)",
    )
    parser.add_argument(
        "--proxy",
        metavar="HOST:PORT",
        help="Route browser traffic through an HTTP proxy (e.g. 127.0.0.1:8080)",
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

    # ── Load censor config if --censor is enabled ────────────────────
    censor_cfg = None
    if args.censor:
        censor_cfg = load_censor_config(Path(args.config))
        print("  DOM censoring enabled — will produce original + censored screenshots")

    # ── Import cookies if requested ──────────────────────────────────
    if args.import_cookies:
        session_dir = Path("sessions")
        for system_name, cookie_file in args.import_cookies:
            if system_name not in config["systems"]:
                print(f"Warning: system '{system_name}' not in config, importing anyway.")
            ev_urls = evidence_urls(config["systems"].get(system_name, {}))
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
            first_url = next(iter(evidence_urls(cfg)), None)
            systems_to_run[name] = {**cfg, "evidence": [], "_test_url": first_url}
    if not systems_to_run:
        print("No matching systems found in config. Check --systems filter.")
        sys.exit(1)

    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Resolve dynamic URLs (per-evidence API chains) ─────────────
    has_dynamic = any(
        (ev.get("dynamic_url") and not is_ticket_list(ev))
        or ev.get("dynamic_jql") or ev.get("url_template")
        for cfg in systems_to_run.values()
        for ev in cfg.get("evidence", [])
    )
    if has_dynamic:
        print(f"\n{'=' * 60}")
        print(f"  Resolving dynamic URLs…")
        print(f"{'=' * 60}")
        base = Path(args.config).resolve().parent
        n_static = resolve_static_url_variables(systems_to_run)
        n_jql = resolve_jql_items(systems_to_run, base_dir=base)
        n_dyn = resolve_dynamic_urls(systems_to_run, base_dir=base)
        n = n_static + n_jql + n_dyn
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
        interactive_systems = {n: c for n, c in systems_to_run.items() if is_interactive(c)}
        for system_name, system_config in systems_to_run.items():
            if system_name in interactive_systems:
                continue
            page, browser, context, needs_login = open_browser(
                pw, system_name, system_config, args.profile_dir,
                force_login=force_login, force_headed=args.headed,
                proxy=args.proxy,
            )
            browsers.append((system_name, system_config, page, browser, context))
            if needs_login:
                systems_needing_login.append(system_name)
        if interactive_systems:
            opened = open_interactive_browser(pw, interactive_systems, force_login=force_login,
                                        force_headed=args.headed, proxy=args.proxy)
            if opened:
                interactive_context, interactive_pages, interactive_login = opened
                for name, cfg in interactive_systems.items():
                    browsers.append((name, cfg, interactive_pages[name], None, interactive_context))
                systems_needing_login.extend(interactive_login)
            else:
                for name, cfg in interactive_systems.items():
                    all_log_entries.extend(_failed_system_entries(
                        name, cfg, "Google Chrome could not open the Interactive profile"))

        # ── Prompt once for all logins ───────────────────────────────
        if systems_needing_login:
            print(f"\n{'=' * 60}")
            print(f"  Complete login in each browser window.")
            print(f"  Each window's badge shows the system name.")
            if any(name in interactive_systems for name in systems_needing_login):
                print("  Interactive systems are tabs of one Chrome window;")
                print("  most sign in by themselves.")
            print()
            for name in systems_needing_login:
                print(f"    - [{name.upper()}]")
            print(f"{'=' * 60}")
            # The GUI pipes stdin and answers via its Continue button.
            action = "Press ENTER" if sys.stdin.isatty() else "Click Continue ↵"
            input(f"\n  >> {action} when all logins are complete...\n")

            # Save session state if requested
            if args.save_session:
                session_dir = Path(args.save_session)
                session_dir.mkdir(parents=True, exist_ok=True)
                for sname, scfg, spage, sbrowser, sctx in browsers:
                    if sname in systems_needing_login:
                        session_path = session_dir / f"{sname}.login.json"
                        if is_interactive(scfg):
                            # Full config: a login-only run has no evidence to derive hosts from
                            state = system_storage_state(sctx, config["systems"][sname])
                            session_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                        else:
                            sctx.storage_state(path=str(session_path))
                        print(f"  [{sname.upper()}] Session saved to {session_path}")

            # Interactive login requires a visible browser, but capture should
            # honor the default headless mode once authentication is complete.
            has_evidence_to_capture = any(
                cfg.get("evidence") for _, cfg, *_ in browsers
            )
            if not args.headed and has_evidence_to_capture:
                interactive_names = {n for n, c, *_ in browsers if is_interactive(c)}
                interactive_context = None
                if interactive_names & set(systems_needing_login):
                    old_context = next(ctx for n, _c, _p, _b, ctx in browsers if n in interactive_names)
                    # Chrome drops browser-session cookies on restart; carry them over
                    cookies = old_context.cookies()
                    old_context.close()
                    try:
                        interactive_context = launch_chrome_profile(pw, headless=True, proxy=args.proxy)
                        interactive_context.add_cookies(cookies)
                        print("  [CHROME] Continuing Interactive capture in headless mode")
                    except Exception as exc:
                        print(f"  ✗ Google Chrome could not reopen the Interactive profile: {exc}")
                        for n, c, *_ in browsers:
                            if n in interactive_names:
                                all_log_entries.extend(_failed_system_entries(
                                    n, c, "Google Chrome could not reopen the Interactive profile"))
                        browsers = [b for b in browsers if b[0] not in interactive_names]
                        interactive_names = set()
                relaunched = []
                for sname, scfg, spage, sbrowser, sctx in browsers:
                    if sname in interactive_names and interactive_context:
                        relaunched.append((sname, scfg, None, None, interactive_context))
                        continue
                    if sname not in systems_needing_login or sname in interactive_names:
                        relaunched.append((sname, scfg, spage, sbrowser, sctx))
                        continue
                    storage_state = sctx.storage_state()
                    if sbrowser:
                        sbrowser.close()
                    else:
                        sctx.close()
                    launch_options = {}
                    if args.proxy:
                        launch_options = {
                            "proxy": {"server": f"http://{args.proxy}"},
                        }
                    capture_browser = pw.chromium.launch(headless=True)
                    capture_context = capture_browser.new_context(
                        viewport=scfg.get("viewport", {"width": 1920, "height": 1080}),
                        storage_state=storage_state,
                        ignore_https_errors=bool(args.proxy),
                        **launch_options,
                    )
                    capture_page = capture_context.new_page()
                    relaunched.append(
                        (sname, scfg, capture_page, capture_browser, capture_context)
                    )
                    print(f"  [{sname.upper()}] Continuing capture in headless mode")
                browsers = relaunched

            # Interactive systems without a tab (relaunched, or skipped during login) get warmed up now
            for i, (sname, scfg, spage, sbrowser, sctx) in enumerate(browsers):
                if is_interactive(scfg) and spage is None and scfg.get("evidence"):
                    spage = sctx.new_page()
                    _warm_up(spage, sname, scfg)
                    browsers[i] = (sname, scfg, spage, sbrowser, sctx)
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
        # Ticket lists are read through the logged-in browser.
        for sname, scfg, _pg, _br, sctx in browsers:
            if any(is_ticket_list(ev) for ev in scfg.get("evidence", [])):
                resolve_ticket_lists(sname, scfg, sctx)

        # Check if this is a session-test run (all evidence lists empty)
        total_evidence = sum(len(cfg["evidence"]) for _, cfg, *_ in browsers)
        if not browsers:
            print("\n  ✗ No browser could be opened — nothing was captured.")
        elif total_evidence == 0:
            if args.save_session:
                print("\n  Sessions saved — closing browsers.")
            else:
                action = "press ENTER" if sys.stdin.isatty() else "click Continue ↵"
                print(f"\n{'=' * 60}")
                print(f"  Session test mode — verify you are logged in.")
                print(f"  Check each browser window, then {action} to close.")
                print(f"{'=' * 60}")
                input(f"\n  >> {action.capitalize()} to close all browsers...\n")
            close_browsers(browsers)
        else:
            # Capture all systems with cross-system parallelism; short-session
            # systems (capture_first) run on their own before the rest.
            sys_list = [
                (sn, sc, ctx) for sn, sc, _pg, _br, ctx in browsers
            ]
            first = [s for s in sys_list if s[1].get("capture_first")]
            rest = [s for s in sys_list if not s[1].get("capture_first")]
            for group in (first, rest):
                if not group:
                    continue
                entries, timings = capture_evidence_parallel(
                    group, output_dir, args.delay, args.no_overwrite,
                    censor_cfg=censor_cfg,
                )
                all_log_entries.extend(entries)
                system_timings.update(timings)

            close_browsers(browsers)

    # ── Write manifest.json (successful captures only) ───────────────────
    manifest_path = output_dir / "manifest.json"
    # Merge with earlier runs into the same folder so other systems are kept.
    merged: dict[str, dict] = {}
    if manifest_path.exists():
        try:
            with open(manifest_path, "r") as f:
                previous = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"  [WARN] Could not read existing manifest, replacing it: {exc}")
            previous = []
        for entry in previous if isinstance(previous, list) else []:
            path = entry.get("file_path") if isinstance(entry, dict) else None
            if path and (output_dir / path).exists():
                merged[path] = entry
    for e in all_log_entries:
        if e["status"] != "success":
            continue
        entry = {
            "system": e["system"],
            "file_name": e["file_name"],
            "description": e["description"],
            "category": e.get("category"),
            "url": e["url"],
            "file_path": e["file_path"],
            "captured_at": e["captured_at"],
        }
        if e.get("censored_path"):
            entry["censored_path"] = e["censored_path"]
        merged[entry["file_path"]] = entry
    manifest = list(merged.values())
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
    # Login/session-only runs capture nothing, so they keep the last real run log
    if all_log_entries:
        if run_log_path.exists():
            # Keep earlier runs of the same day as run_log-HHMMSS.json
            stamp = datetime.fromtimestamp(run_log_path.stat().st_mtime).strftime("%H%M%S")
            run_log_path.replace(output_dir / f"run_log-{stamp}.json")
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
    if all_log_entries:
        summary += f"  Run log:  {run_log_path}\n"
    summary += f"{'=' * 60}\n"
    print(summary, flush=True)

    if failed:
        print("Some evidence captures failed. See run_log.json for details.")
        sys.exit(EXIT_PARTIAL_FAILURE)


if __name__ == "__main__":
    main()
