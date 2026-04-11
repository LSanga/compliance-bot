#!/usr/bin/env python3
"""
URL resolver — resolves dynamic evidence URLs via API chains.

Evidence items can set ``dynamic_url`` to a template name (e.g.
``gitlab_latest_mr``) along with ``project_id`` and ``project_path``.
The resolver fetches GitLab APIs, extracts the needed IDs, and sets
the evidence ``url`` in-place before capture begins.

The system must have a ``host`` field so the resolver knows the base URL.

Config example::

    gitlab:
      host: gitlab.example.com
      evidence:
        - dynamic_url: gitlab_latest_mr
          project_id: 111
          project_path: your-org/repo
          file_name: latest-mr
          description: Latest merged merge request

Usage::

    python resolve.py                   # resolve all
    python resolve.py --system gitlab   # resolve one system
    python resolve.py --dry-run         # print plan only

Can also be imported::

    from resolve import resolve_dynamic_urls, DYNAMIC_TEMPLATES
"""

import argparse
import json
import re
import string
import sys
import urllib.request
from pathlib import Path

import yaml

# ---------------------------------------------------------------------------
# Dynamic URL templates
#
# To add a new template:
#   1. Add an entry to DYNAMIC_TEMPLATES below
#   2. Set "system" to the system prefix it applies to (e.g. "gitlab")
#   3. List required per-evidence "fields" (shown in the GUI)
#   4. Define the "resolve" chain (API calls with pick/as)
#   5. Set the final "url" template using resolved variables
#
# The system must have a "host" field in config.yaml.
# Results are cached per (host, project_id) so shared API calls aren't repeated.
# ---------------------------------------------------------------------------

DYNAMIC_TEMPLATES: dict[str, dict] = {
    "gitlab_latest_mr": {
        "system": "gitlab",
        "label": "Latest Merge Request",
        "fields": ["project_id", "project_path"],
        "defaults": {
            "file_name": "gitlab-latest-mr",
            "description": "Latest merged merge request",
            "category": "Code Review",
        },
        "resolve": [
            {
                "url": "https://{host}/api/v4/projects/{project_id}/merge_requests"
                       "?state=merged&order_by=updated_at&sort=desc&per_page=1",
                "pick": "[0].iid",
                "as": "mr_iid",
            },
        ],
        "url": "https://{host}/{project_path}/-/merge_requests/{mr_iid}",
    },
    "gitlab_latest_pipeline": {
        "system": "gitlab",
        "label": "Latest Pipeline",
        "fields": ["project_id", "project_path"],
        "defaults": {
            "file_name": "gitlab-latest-pipeline",
            "description": "CI/CD pipeline for latest merged MR",
            "category": "Code Review",
        },
        "resolve": [
            {
                "url": "https://{host}/api/v4/projects/{project_id}/merge_requests"
                       "?state=merged&order_by=updated_at&sort=desc&per_page=1",
                "pick": "[0].iid",
                "as": "mr_iid",
            },
            {
                "url": "https://{host}/api/v4/projects/{project_id}"
                       "/merge_requests/{mr_iid}",
                "pick": "merge_commit_sha",
                "as": "commit_sha",
            },
            {
                "url": "https://{host}/api/v4/projects/{project_id}"
                       "/pipelines?sha={commit_sha}",
                "pick": "[0].id",
                "as": "pipeline_id",
            },
        ],
        "url": "https://{host}/{project_path}/-/pipelines/{pipeline_id}",
    },
}


def templates_for_system(sys_name: str) -> dict[str, dict]:
    """Return dynamic templates applicable to a system name.

    Matches on the ``system`` field of each template against the system
    name or its prefix (e.g. ``gitlab-foo`` matches ``system: gitlab``).
    """
    prefix = sys_name.split("-")[0]  # "gitlab-foo" → "gitlab"
    return {
        k: v for k, v in DYNAMIC_TEMPLATES.items()
        if v.get("system") in (sys_name, prefix)
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_cookies(session_path: Path) -> str:
    """Read a Playwright storage-state file and return a Cookie header."""
    data = json.loads(session_path.read_text())
    cookies = data.get("cookies", [])
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies)


def _pick(data, path: str):
    """Extract a value from nested JSON using a simple path expression.

    Supports ``[0].field``, ``field.sub``, ``[0].a.b``, etc.
    """
    tokens = re.findall(r"\[(\d+)\]|([^.\[\]]+)", path)
    result = data
    for idx, key in tokens:
        if idx:
            result = result[int(idx)]
        else:
            result = result[key]
    return result


def _cookie_header(sys_config: dict, base_dir: Path) -> str:
    """Build a Cookie header from the system's session file."""
    session_file = sys_config.get("session_file")
    session_disabled = sys_config.get("session_disabled", False)
    if session_file and not session_disabled:
        session_path = base_dir / session_file
        if session_path.exists():
            return _load_cookies(session_path)
    return ""


def _api_fetch(url: str, cookie_header: str):
    """GET a JSON API endpoint and return parsed body."""
    req = urllib.request.Request(url)
    if cookie_header:
        req.add_header("Cookie", cookie_header)
    resp = urllib.request.urlopen(req)  # noqa: S310 — URLs from trusted config
    return json.loads(resp.read())


def _partial_format(template: str, variables: dict) -> str:
    """Substitute only known variables, leave unknowns as {name}."""
    fmt = string.Formatter()
    parts = []
    for literal, field, _spec, _conv in fmt.parse(template):
        parts.append(literal)
        if field is not None:
            if field in variables:
                parts.append(str(variables[field]))
            else:
                parts.append(f"{{{field}}}")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def resolve_dynamic_urls(
    systems: dict,
    base_dir: Path = Path("."),
) -> int:
    """Resolve all evidence items with a ``dynamic_url`` field.

    Modifies evidence dicts **in-place**, setting the ``url`` field.
    Caches API results per (host, project_id) so duplicate calls are
    avoided when multiple evidence items share the same project.

    Returns the number of evidence URLs resolved.
    """
    resolved_count = 0
    # Cache: (host, project_id) → {var_name: value}
    cache: dict[tuple, dict] = {}

    for sys_name, sys_config in systems.items():
        host = sys_config.get("host", "")
        if not host:
            continue

        cookie_header = _cookie_header(sys_config, base_dir)

        for ev in sys_config.get("evidence", []):
            template_key = ev.get("dynamic_url")
            if not template_key or template_key not in DYNAMIC_TEMPLATES:
                continue

            template = DYNAMIC_TEMPLATES[template_key]
            project_id = str(ev.get("project_id", ""))
            project_path = str(ev.get("project_path", ""))

            cache_key = (host, project_id)
            if cache_key not in cache:
                cache[cache_key] = {}

            variables = {
                "host": host,
                "project_id": project_id,
                "project_path": project_path,
                **cache[cache_key],
            }

            ok = True
            for step in template["resolve"]:
                var_name = step["as"]
                if var_name in variables:
                    continue  # Already resolved for this project

                url = step["url"].format(**variables)
                try:
                    body = _api_fetch(url, cookie_header)
                    value = _pick(body, step["pick"])
                except Exception as exc:
                    print(
                        f"  [{sys_name.upper()}] \u2717 Resolve {var_name}: {exc}",
                        flush=True,
                    )
                    ok = False
                    break

                variables[var_name] = value
                cache[cache_key][var_name] = value
                print(
                    f"  [{sys_name.upper()}] Resolved {var_name} = {value}",
                    flush=True,
                )

            if ok:
                ev["url"] = template["url"].format(**variables)
                print(
                    f"    {ev.get('file_name', '?')}: {ev['url']}",
                    flush=True,
                )
                resolved_count += 1

    return resolved_count


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Resolve dynamic evidence URLs")
    parser.add_argument("--config", default="config.yaml", help="Path to config file")
    parser.add_argument("--system", help="Resolve only this system")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show resolve steps without executing",
    )
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        print(f"Config not found: {config_path}")
        sys.exit(1)

    config = yaml.safe_load(config_path.read_text())
    base_dir = config_path.parent

    systems = config.get("systems", {})
    if args.system:
        if args.system not in systems:
            print(f"System '{args.system}' not found in config.")
            sys.exit(1)
        targets = {args.system: systems[args.system]}
    else:
        targets = systems

    found = False
    for sys_name, sys_config in targets.items():
        host = sys_config.get("host", "")
        dynamic_items = [e for e in sys_config.get("evidence", []) if e.get("dynamic_url")]
        if not dynamic_items:
            continue
        found = True

        if args.dry_run:
            print(f"\n  {sys_name} — {len(dynamic_items)} dynamic evidence item(s), host={host}")
            for ev in dynamic_items:
                tpl_key = ev["dynamic_url"]
                tpl = DYNAMIC_TEMPLATES.get(tpl_key, {})
                label = tpl.get("label", tpl_key)
                pid = ev.get("project_id", "?")
                ppath = ev.get("project_path", "?")
                print(f"    {ev.get('file_name', '?')}: {label}")
                print(f"      project: {ppath} (id={pid})")
                if tpl:
                    known = {"host": host, "project_id": str(pid), "project_path": str(ppath)}
                    for i, step in enumerate(tpl["resolve"], 1):
                        url = _partial_format(step["url"], known)
                        print(f"      {i}. GET {url}")
                        print(f"         pick: {step['pick']} → {step['as']}")
                        known[step["as"]] = f"{{{step['as']}}}"
                    url = _partial_format(tpl["url"], known)
                    print(f"      → {url}")
            continue

        print(f"\n  Resolving dynamic URLs for {sys_name}…", flush=True)

    if not args.dry_run:
        n = resolve_dynamic_urls(targets, base_dir)
        print(f"\n  Resolved {n} URL(s).")
    elif not found:
        print("  No dynamic URLs found in config.")

    print("Done.")


if __name__ == "__main__":
    main()
