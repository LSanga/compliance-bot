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
          project_id: 482
          project_path: mygroup/myproject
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
import calendar
import json
import re
import string
import sys
import urllib.request
import urllib.parse
from datetime import date, datetime, time, timedelta, timezone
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

# Shared by the ticket-list templates (count + date range, see ticket_date_range).
_TICKET_LIST_FIELDS = {
    "fields": ["count", "date_range", "start_date", "end_date"],
    "optional_fields": ["start_date", "end_date"],
    "field_labels": {
        "date_range": "Date Range",
        "start_date": "Start (DD-MM-YYYY)",
        "end_date": "End (DD-MM-YYYY)",
    },
    "field_choices": {"date_range": ["last 6 months", "last 1 year", "custom"]},
    "field_patterns": {"count": r"[1-9][0-9]?|100"},
    "hint": "One capture per ticket, newest first. Start/End are used only with 'custom'.\n"
            "Placeholders for file name / description: {id}, {display_id}, {index}, {subject}",
}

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
    "jira_latest_external_fw_review": {
        "system": "jira",
        "label": "Latest External FW Review",
        "fields": [],
        "defaults": {
            "file_name": "external-fw-review",
            "description": "Latest external firewall review ticket",
            "category": "Firewall",
            "capture_mode": "fullpage",
        },
        "resolve": [
            {
                "url": "https://{host}/rest/api/3/search/jql"
                       "?jql={_jql}&maxResults=1&fields=key",
                "pick": "issues[0].key",
                "as": "issue_key",
                "_jql": 'labels = "firewall-review" AND labels = "external" ORDER BY created DESC',
            },
        ],
        "url": "https://{host}/browse/{issue_key}",
    },
    "jira_latest_internal_fw_review": {
        "system": "jira",
        "label": "Latest Internal FW Review",
        "fields": [],
        "defaults": {
            "file_name": "internal-fw-review",
            "description": "Latest internal firewall review ticket",
            "category": "Firewall",
            "capture_mode": "fullpage",
        },
        "resolve": [
            {
                "url": "https://{host}/rest/api/3/search/jql"
                       "?jql={_jql}&maxResults=1&fields=key",
                "pick": "issues[0].key",
                "as": "issue_key",
                "_jql": 'labels = "firewall-review" AND labels = "internal" ORDER BY created DESC',
            },
        ],
        "url": "https://{host}/browse/{issue_key}",
    },
    # No API resolve chain: the URL is fixed and built-in click steps open
    # the saved query (a direct saved-query link loads an empty editor).
    "aws_athena_saved_query": {
        "system": "aws-logs",
        "label": "Athena Saved Query",
        "fields": ["query_id"],
        "field_labels": {"query_id": "Query ID"},
        "field_patterns": {
            "query_id": r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        },
        "defaults": {
            "file_name": "aws-athena-query",
            "description": "Athena saved query results",
            "category": "Monitoring",
        },
        # Full-page mode strips the fixed heights Athena's editor and results grid need.
        "capture_mode": 1600,
        "url": "https://eu-west-1.console.aws.amazon.com/athena/home?region=eu-west-1#/query-editor",
        "click_steps": [
            {"selector": 'button:has-text("Acknowledge")', "optional": True,
             "timeout": 15, "pause": 2},
            {"selector": 'role=tab[name="Saved queries"]', "timeout": 30, "pause": 3},
            {"selector": 'a:has-text("{query_id}")', "timeout": 30, "pause": 3,
             "wait_for": 'button:not([disabled]):has(span:text-is("Run"))'},
            {"selector": 'role=button[name="Run" s]', "timeout": 30, "pause": 30},
        ],
    },
    # Ticket lists: expanded after login into one capture per ticket
    # (see resolve_ticket_lists).
    "freshservice_new_hires": {
        "system": "freshservice",
        "label": "New Hire Tickets",
        "ticket_list": True,
        "ticket_tags": ["new_hire", "new_joiner"],
        **_TICKET_LIST_FIELDS,
        "defaults": {
            "count": "3",
            "date_range": "last 6 months",
            "file_name": "freshservice-new-hire-{id}",
            "description": "New hire ticket {display_id}",
            "category": "User Provisioning",
        },
    },
    "freshservice_terminations": {
        "system": "freshservice",
        "label": "Termination Tickets",
        "ticket_list": True,
        "ticket_tags": ["termination"],
        **_TICKET_LIST_FIELDS,
        "defaults": {
            "count": "3",
            "date_range": "last 6 months",
            "file_name": "freshservice-termination-{id}",
            "description": "Termination ticket {display_id}",
            "category": "User Provisioning",
        },
    },
    "freshservice_filter": {
        "system": "freshservice",
        "label": "Ticket Filter",
        "ticket_list": True,
        "fields": ["filter_url", "count"],
        "field_labels": {"filter_url": "Filter URL"},
        "field_patterns": {
            "filter_url": r"https://[^/\s]+/a/tickets\S*",
            "count": r"[1-9][0-9]?|100",
        },
        "hint": "Paste the URL of a filtered ticket list. One capture per ticket, in the list's order.\n"
                "Placeholders for file name / description: {id}, {display_id}, {index}, {subject}",
        "defaults": {
            "count": "3",
            "file_name": "freshservice-ticket-{id}",
            "description": "Freshservice ticket {display_id}",
        },
    },
}

# The Freddy AI side panel opens by default and squeezes the ticket; close it if shown.
FRESHSERVICE_TICKET_STEPS = [
    {"selector": 'xpath=//*[@data-testid="copilot-chat-clear-conversation"]'
                  '/following::*[@aria-label="Close"][1]',
     "optional": True, "timeout": 5, "pause": 1},
]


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
    """Build a Cookie header from the system's session file.

    Note: session_disabled only affects browser login flow, not API resolution.
    We always try to load cookies for dynamic URL resolution.
    """
    session_file = sys_config.get("session_file")
    if session_file:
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


def _months_before(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    month += 1
    return day.replace(year=year, month=month,
                       day=min(day.day, calendar.monthrange(year, month)[1]))


def ticket_date_range(values: dict, today: date | None = None) -> tuple[date, date]:
    """Return the inclusive (start, end) dates of a ticket list item."""
    today = today or date.today()
    choice = str(values.get("date_range") or "last 6 months").strip().lower()
    if choice == "last 6 months":
        return _months_before(today, 6), today
    if choice == "last 1 year":
        return _months_before(today, 12), today
    if choice != "custom":
        raise ValueError("Date Range must be 'last 6 months', 'last 1 year' or 'custom'")
    try:
        start = datetime.strptime(str(values.get("start_date") or "").strip(), "%d-%m-%Y").date()
        end = datetime.strptime(str(values.get("end_date") or "").strip(), "%d-%m-%Y").date()
    except ValueError:
        raise ValueError("A custom Date Range needs Start and End as DD-MM-YYYY") from None
    if start > end:
        raise ValueError("Start must be on or before End")
    return start, end


def is_ticket_list(ev: dict) -> bool:
    return bool(DYNAMIC_TEMPLATES.get(ev.get("dynamic_url", ""), {}).get("ticket_list"))


def _first_page(url: str) -> str:
    """Pasted filter URL showing page 1 with 100 tickets, so count isn't capped by the URL."""
    parts = urllib.parse.urlsplit(url)
    query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    query.update(page="1", per_page="100")
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def ticket_filter_conditions(ticket_filter: dict | None) -> list[dict]:
    """Extra list conditions from a system's optional ``ticket_filter`` (workspace, requester)."""
    ticket_filter = ticket_filter or {}
    if not isinstance(ticket_filter, dict):
        raise ValueError("config error: ticket_filter must be a mapping "
                         "with workspace_id and/or requester")
    conditions = []
    if ticket_filter.get("workspace_id") is not None:
        conditions.append({"value": [{"id": str(ticket_filter["workspace_id"])}],
                           "condition": "workspace_id", "operator": "is_in", "type": "default"})
    requester = ticket_filter.get("requester")
    if requester is not None:
        if not isinstance(requester, dict) or requester.get("id") in (None, ""):
            raise ValueError("config error: ticket_filter.requester needs an id "
                             "(e.g. requester: {id: 12345678901, name: 'Onboarding Bot'})")
        conditions.append({"value": [{"id": requester["id"], "name": requester.get("name", "")}],
                           "condition": "requester_id", "operator": "is_in", "type": "default"})
    return conditions


def freshservice_filter_url(host: str, tags: list[str], start: date, end: date,
                            extra_conditions: list[dict] | None = None) -> str:
    """Ticket list URL for tickets created from *start* to *end* (local days, inclusive)."""
    def utc(day: date) -> str:
        moment = datetime.combine(day, time()).astimezone(timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    query = list(extra_conditions or []) + [
        {"value": {"from": utc(start), "to": utc(end + timedelta(days=1))},
         "condition": "created_at", "operator": "is_greater_than", "type": "default"},
        {"value": tags, "condition": "tags", "operator": "is_in", "type": "default"},
    ]
    query_hash = urllib.parse.quote(json.dumps(query, separators=(",", ":")), safe="")
    return (f"https://{host}/a/tickets/view/new?order_by=created_at&order_type=desc"
            f"&page=1&per_page=100&query_hash={query_hash}")


def _fetch_ticket_list(context, url: str) -> list[dict]:
    """Open the filtered list and return the tickets from the page's own API call."""
    def is_list_call(response) -> bool:
        return urllib.parse.urlparse(response.url).path == "/api/_/tickets"

    page = context.new_page()
    try:
        with page.expect_response(is_list_call, timeout=60_000) as info:
            page.goto(url, wait_until="commit", timeout=60_000)
        response = info.value
        if not response.ok:
            raise RuntimeError(f"ticket list returned HTTP {response.status}")
        return response.json().get("tickets", [])
    finally:
        page.close()


def resolve_ticket_lists(sys_name: str, sys_config: dict, context) -> int:
    """Replace ticket-list items with one evidence item per ticket.

    Runs after login with the system's browser context, because the list is
    read from the API call the ticket page itself makes. Unresolved items stay
    in place and are reported as failed captures.
    """
    tag = sys_name.upper()
    host = (sys_config.get("host")
            or urllib.parse.urlparse(sys_config.get("login_url", "")).netloc)
    expanded: list[dict] = []
    generated = 0
    for ev in sys_config.get("evidence", []):
        if not is_ticket_list(ev):
            expanded.append(ev)
            continue
        template = DYNAMIC_TEMPLATES[ev["dynamic_url"]]
        list_host = host
        try:
            count = int(ev.get("count") or 3)
            if not 1 <= count <= 100:
                raise ValueError("Count must be between 1 and 100")
            if template.get("ticket_tags"):
                start, end = ticket_date_range(ev)
                url = freshservice_filter_url(host, template["ticket_tags"], start, end,
                                              ticket_filter_conditions(sys_config.get("ticket_filter")))
                print(f"  [{tag}] {template['label']}: {start:%d-%m-%Y} to {end:%d-%m-%Y}", flush=True)
            else:
                url = str(ev.get("filter_url") or "").strip()
                if not re.fullmatch(template["field_patterns"]["filter_url"], url):
                    raise ValueError("Filter URL must be a https://…/a/tickets… link")
                url = _first_page(url)
                list_host = urllib.parse.urlsplit(url).netloc
                print(f"  [{tag}] {template['label']}: newest {count}", flush=True)
            tickets = _fetch_ticket_list(context, url)[:count]
            if not tickets:
                raise ValueError("the filter returned no tickets")
        except Exception as exc:
            print(f"  [{tag}] \u2717 {ev.get('file_name', '?')}: {exc}", flush=True)
            expanded.append(ev)
            continue

        file_pattern = str(ev.get("file_name") or template["defaults"]["file_name"])
        if "{id}" not in file_pattern and "{index}" not in file_pattern:
            file_pattern += "-{id}"
        desc_pattern = str(ev.get("description") or template["defaults"]["description"])
        base = {k: v for k, v in ev.items()
                if k != "dynamic_url" and k not in template["fields"]}
        base.setdefault("click_steps", FRESHSERVICE_TICKET_STEPS)
        for index, ticket in enumerate(tickets, 1):
            values = {"id": ticket["id"], "index": index, "subject": ticket.get("subject", ""),
                      "display_id": ticket.get("human_display_id") or ticket["id"]}
            # Ticket data is user-controlled: keep it out of paths
            file_values = {k: re.sub(r"[^a-z0-9._-]+", "-", str(v).lower()).strip("-.")[:80]
                           for k, v in values.items()}
            expanded.append({
                **base,
                "url": f"https://{list_host}/a/tickets/{ticket['id']}",
                "file_name": _partial_format(file_pattern, file_values),
                "description": _partial_format(desc_pattern, values),
            })
            print(f"  [{tag}] \u2192 {values['display_id']}", flush=True)
            generated += 1
    sys_config["evidence"] = expanded
    return generated


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _apply_fixed_template(sys_name: str, ev: dict, template: dict) -> bool:
    """Fill a template that needs no API calls (URL and click steps from fields)."""
    values = {f: str(ev.get(f, "")).strip() for f in template.get("fields", [])}
    for field, value in values.items():
        pattern = template.get("field_patterns", {}).get(field)
        if not value or (pattern and not re.fullmatch(pattern, value)):
            label = template.get("field_labels", {}).get(field, field)
            print(f"  [{sys_name.upper()}] \u2717 {ev.get('file_name', '?')}: "
                  f"invalid or missing {label} '{value}'", flush=True)
            return False
    ev["url"] = template["url"].format(**values)
    forced_mode = template.get("capture_mode")
    if forced_mode and ev.get("capture_mode") not in (None, forced_mode):
        print(f"  [{sys_name.upper()}] {ev.get('file_name', '?')}: capture mode set to "
              f"{forced_mode}px tall (required for {template['label']})", flush=True)
    if forced_mode:
        ev["capture_mode"] = forced_mode
    if template.get("click_steps"):
        ev["click_steps"] = [
            {k: v.format(**values) if isinstance(v, str) else v for k, v in step.items()}
            for step in template["click_steps"]
        ]
    print(f"    {ev.get('file_name', '?')}: {ev['url']}", flush=True)
    return True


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
        for ev in sys_config.get("evidence", []):
            template = DYNAMIC_TEMPLATES.get(ev.get("dynamic_url", ""))
            if template and not template.get("resolve") and not is_ticket_list(ev):
                resolved_count += _apply_fixed_template(sys_name, ev, template)

        host = sys_config.get("host", "")
        if not host:
            continue

        cookie_header = _cookie_header(sys_config, base_dir)

        for ev in sys_config.get("evidence", []):
            template_key = ev.get("dynamic_url")
            if not template_key or template_key not in DYNAMIC_TEMPLATES:
                continue

            template = DYNAMIC_TEMPLATES[template_key]
            if not template.get("resolve"):
                continue

            # Extract all declared fields from the evidence item
            ev_fields = {
                f: str(ev.get(f, "")) for f in template.get("fields", [])
            }

            # Cache key: use host + first field value (or just host if no fields)
            cache_id = ev_fields.get(template["fields"][0], "") if template["fields"] else template_key
            cache_key = (host, cache_id)
            if cache_key not in cache:
                cache[cache_key] = {}

            variables = {
                "host": host,
                **ev_fields,
                **cache[cache_key],
            }

            ok = True
            for step in template["resolve"]:
                var_name = step["as"]
                if var_name in variables:
                    continue  # Already resolved

                # Inline params (keys starting with _) in the step dict are
                # URL-encoded and made available for URL substitution.
                step_vars = dict(variables)
                for k, v in step.items():
                    if k.startswith("_"):
                        step_vars[k] = urllib.parse.quote(str(v), safe="")

                url = step["url"].format(**step_vars)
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


def resolve_jql_items(
    systems: dict,
    base_dir: Path = Path("."),
) -> int:
    """Expand evidence items with ``dynamic_jql`` into concrete evidence entries.

    A ``dynamic_jql`` evidence item looks like::

        - dynamic_jql: 'labels = "firewall-review" AND labels = "external" ORDER BY created DESC'
          count: 2
          file_name: "external-fw-review-{key}"
          description: "External firewall review {key}"
          category: Firewall
          capture_mode: fullpage

    This function queries the Jira API, picks the top ``count`` results,
    and **replaces** the dynamic_jql item with N concrete evidence items
    (each with a resolved ``url``).

    Available placeholders in file_name/description: {key}, {index} (1-based).

    Returns the number of evidence items generated.
    """
    generated = 0

    for sys_name, sys_config in systems.items():
        host = sys_config.get("host", "")
        if not host:
            continue

        evidence = sys_config.get("evidence", [])
        cookie_header = _cookie_header(sys_config, base_dir)

        # Process in reverse so removals/insertions don't shift indices
        i = len(evidence) - 1
        while i >= 0:
            ev = evidence[i]
            jql = ev.get("dynamic_jql")
            if not jql:
                i -= 1
                continue

            count = ev.get("count", 1)
            file_pattern = ev.get("file_name", "jql-result-{key}")
            desc_pattern = ev.get("description", "JQL result {key}")
            category = ev.get("category", "")
            capture_mode = ev.get("capture_mode", "fullpage")

            encoded_jql = urllib.parse.quote(jql, safe="")
            url = (
                f"https://{host}/rest/api/3/search/jql"
                f"?jql={encoded_jql}&maxResults={count}&fields=key,summary"
            )

            try:
                body = _api_fetch(url, cookie_header)
                issues = body.get("issues", [])
            except Exception as exc:
                print(
                    f"  [{sys_name.upper()}] \u2717 JQL search: {exc}",
                    flush=True,
                )
                i -= 1
                continue

            if not issues:
                print(
                    f"  [{sys_name.upper()}] \u2717 JQL returned 0 results: {jql[:60]}",
                    flush=True,
                )
                i -= 1
                continue

            # Remove the dynamic_jql placeholder
            evidence.pop(i)

            # Insert concrete items in order
            for idx, issue in enumerate(issues):
                key = issue["key"]
                summary = issue.get("fields", {}).get("summary", "")
                fmt_vars = {"key": key, "index": idx + 1, "summary": summary}
                new_item = {
                    "url": f"https://{host}/browse/{key}",
                    "file_name": file_pattern.format(**fmt_vars),
                    "description": desc_pattern.format(**fmt_vars),
                    "_dynamic_jql_generated": True,
                }
                if category:
                    new_item["category"] = category
                if capture_mode != "viewport":
                    new_item["capture_mode"] = capture_mode
                evidence.insert(i + idx, new_item)
                print(
                    f"  [{sys_name.upper()}] JQL → {key}: {summary[:50]}",
                    flush=True,
                )
                generated += 1

            i -= 1

    return generated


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
                if tpl.get("ticket_list"):
                    print(f"      {tpl.get('ticket_tags') or 'pasted filter'}, count={ev.get('count', 3)}, "
                          f"{ev.get('date_range', '')} (listed after login during capture)")
                elif tpl and not tpl.get("resolve"):
                    fields = ", ".join(f"{f}={ev.get(f, '?')}" for f in tpl.get("fields", []))
                    print(f"      {fields} → {tpl['url']} (+ built-in click steps)")
                elif tpl:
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
