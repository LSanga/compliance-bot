# AI Maintenance Guide

Give this file to an AI assistant, along with the code and evidence listed below, when a capture breaks because a website changed. It lists what the bot assumes about each external site, where that assumption lives in the code, and how a breakage shows up.

The README explains how to *use* the bot. This file explains how to *fix* it.

---

## 1. How to ask for a fix

Send the AI:

1. **This file.**
2. **The code files listed for the broken integration** (section 5). If you aren't sure which ones, send `capture.py` and `resolve.py`.
3. **The system's section of `config.yaml`**, with `session_file` paths left as they are.
4. **The failing entries from `run_log.json`** (in `evidence/<date>/`), or the log text from the GUI's Log tab.
5. **What the site does now.** Send one of these, in order of preference:
   - The failing request and response only: in DevTools → Network, right-click the request → *Copy as cURL* and *Copy response*. **Delete the `Cookie:` and `Authorization:` headers before sending.**
   - A screenshot of the page, plus the HTML of the relevant part (right-click → Inspect → right-click the element → *Copy outerHTML*).
   - A full HAR only if needed. **A HAR contains live session cookies and tokens.** Never send one to an external AI without removing them, and never send the files in `sessions/`.

Prompt template:

> This is a Python + Playwright tool that takes compliance-evidence screenshots of internal web apps. The **<integration>** integration stopped working, probably because the website changed. Attached: AI-MAINTENANCE.md (the assumptions this tool makes), the relevant source files, the config section, the run log, and what the site does now. Find which assumption no longer holds and change only the code listed for this integration. Follow the rules in section 2 of AI-MAINTENANCE.md. Tell me how to verify the fix.

---

## 2. Rules for the AI making the fix

- **Change as little as possible.** Touch only the code listed for the broken integration. Other integrations share helpers in `capture.py`, so a change there can break other systems.
- **Prefer config over code.** Many URLs, IDs and selectors live in `config.yaml` (section 6). If only those changed, fix the config and leave the code alone.
- **Prefer stable selectors**: `id`, `data-testid`, ARIA roles (`role=tab[name="…"]`) and visible text. Avoid generated class names such as `css-1x2y3z`.
- **The bot is read-only.** It must never submit forms, change data or click anything with a side effect on the target site. The only allowed "action" clicks are ones that show data: tabs, *Run* on a saved query, *View* buttons.
- **Never print or log cookie values, tokens or session file contents.**
- **In YAML, single-quote selectors** (`'button:has-text("Run")'`). Double quotes inside need single quotes outside.
- **Keep the docs current.** If behaviour or config keys change, update `README.md` and this file.
- Python 3.14, Playwright (sync API), Tkinter GUI. Runs on macOS from `.venv`.

---

## 3. How the bot works (pipeline)

```
config.yaml ─▶ capture.py main()
   1. load_config()              validate evidence items
   2. resolve_static_url_variables, resolve_jql_items, resolve_dynamic_urls
                                 (resolve.py; API calls happen before any browser opens)
   3. open_browser() per system  load session (sessions/*.json); headed login if missing or expired
      open_interactive_browser()       Interactive systems: one shared Google Chrome profile, one tab each
   4. resolve_ticket_lists()     (resolve.py; Freshservice, inside the logged-in browser)
   5. capture_evidence_parallel  open tabs → _wait_for_page_ready → click steps → _screenshot_page
   6. manifest.json + run_log.json in evidence/<YYYY-MM-DD>/
gui.py runs capture.py as a subprocess, then timestamp.py (and optionally censor.py).
```

**Sessions** (`sessions/<system>.login.json` or `.har.json`) are Playwright `storage_state` files: `{"cookies": [...], "origins": [...]}`. HAR imports also add `source_har_path` and `source_har_mtime`, and sometimes `bearer_token` / `bearer_hosts`.

---

## 4. Debugging toolkit

| Goal | Command (from the project folder) |
| --- | --- |
| Show the capture plan, no browser | `.venv/bin/python capture.py --dry-run --systems <name>` |
| Run one system and watch it | `.venv/bin/python capture.py --systems <name> --headed --output /tmp/evtest` |
| Run selected evidence items (0-based) | `… --evidence-filter <name>:0,2` |
| Show the API templates' resolve plan | `.venv/bin/python resolve.py --system <name> --dry-run` |
| Re-import a session from a HAR | `… --import-cookies <name> file.har` |

- Use `--output /tmp/...` when testing so the real `evidence/` folder isn't touched.
- Exit code `0` means everything was captured, `2` means some items failed, and `1` means a config or startup error.
- `run_log.json` has every item with its `status` and `error`. `manifest.json` lists successful captures only.

### Common log messages

| Message | Meaning |
| --- | --- |
| `Session expired — login required` | The session's expiry has passed (section 5.1). |
| `[SSO] … redirected to login, retrying...` then `Session invalid or expired; re-import the HAR` | The page went to a login screen. The session is dead, or login detection misfired. |
| `— loading indicator still visible; capturing anyway` | A spinner never disappeared. Usually harmless; the screenshot may be incomplete. |
| `[FAIL] … — timed out` / `connection timed out` | The page or network was too slow, or the host changed. |
| `Required click step not visible: <selector>` | A `click_steps` selector no longer matches the page. |
| `Post-click selector not visible: <selector>` | The click worked, but the expected result (`wait_for`) didn't appear. |
| `[SKIP] … dynamic URL '<template>' unresolved` | A `dynamic_url` / ticket-list item couldn't be resolved. See the `✗` line just above it. |
| `✗ Resolve <var>: …` / `✗ JQL search: …` | An API call made from Python failed (GitLab / Jira). |
| `CERTIFICATE_VERIFY_FAILED` | Python's certificate store is missing on this machine; it isn't a site change. Run `/Applications/Python 3.14/Install Certificates.command`. |

---

## 5. Integration catalogue

Each entry covers what the integration relies on, where the code is, what a failure looks like, and what to collect.

### 5.1 Shared: session expiry detection
- **Relies on:** the cookie names in `SESSION_EXPIRY_COOKIES`: `aws-creds`, `__Host-token`, `tenant.session.token`, `CF_Authorization`, `dogweb`, `splunkd_*`, `FedAuth`. Also the JWT `exp` claim in a bearer token. A system's `session_expiry_cookie` overrides the list, and `session_expiry_minutes` caps the result. The earliest expiry wins.
- **Code:** `capture.py`: `SESSION_EXPIRY_COOKIES`, `session_expiry`, `session_expired`, `_jwt_expiry`, `_parse_cookie_expiry`. `gui.py`: `_session_age`.
- **Breaks as:** the GUI shows "expiry unknown", or a session counts as valid but captures land on login pages. Usually the site renamed its session cookie.
- **Collect:** the cookie *names* and expiry dates from DevTools → Application → Cookies (no values).

### 5.2 Shared: login and SSO detection
- **Relies on:** URL fragments `login.microsoftonline.com`, `login.live.com`, `accounts.google.com/signin`, `accounts.google.com/ServiceLogin`, `auth0.com/login`, `okta.com/login`, `sso.`. Also paths containing `/login`, `/signin` or `/sso/`, page titles containing "login" or "sign in", and visible password or email inputs.
- **Code:** `capture.py`: `_looks_like_login_redirect`, `_page_looks_like_login`.
- **Breaks as:** either valid pages counted as login pages (a false `Session invalid…`), or login pages captured as evidence.
- **Collect:** the final URL and title of the wrongly classified page, and a screenshot.

### 5.3 Shared: page-ready detection
- **Relies on:** the Playwright `load` event, then `networkidle` (5 s max) and stable body text and size. Spinner selectors: `[aria-busy="true"]`, `[role="progressbar"]`, `.loading`, `.loader`, `.spinner`, `[class*="spinner" i]`, `[class*="loading-overlay" i]`.
- **Code:** `capture.py`: `_wait_for_page_ready`, `_page_has_visible_loader`.
- **Breaks as:** half-loaded screenshots, or a constant "loading indicator still visible". A site-specific fix usually belongs in the evidence config (`wait_for_selector`, `delay`), not here.

### 5.4 Shared: full-page screenshots and layout fixes
- **Relies on:** the generic DOM rules: fixed elements become absolute, sticky elements become relative, scrollable containers are expanded, narrow side menus are frozen at viewport height, and clipped iframes are expanded. The height cap is 16,000 px (`MAX_FULLPAGE_HEIGHT`). Jira gets extra rules in `SYSTEM_JS` (`[data-testid="issue.views.issue-details.issue-layout.container"]`, `[role="main"]`, `[data-testid="Content"]`). `BANNER_CSS` hides AWS's `[id^="awsccc"]` and `#console-nav-footer-inner`.
- **Fixed panels** (e.g. Freshservice's Properties sidebar) are converted to `absolute` but kept at their on-screen left position and width; without that they jump over the main content.
- **Code:** `capture.py`: `hide_banners`, `hide_sticky_elements`, `expand_scrollable_containers`, `_expand_clipped_iframes`, `_screenshot_page`, `SYSTEM_JS`, `BANNER_CSS`.
- **Breaks as:** clipped, blank or overlapping full-page screenshots. Errors are swallowed, so nothing appears in the log.
- **Collect:** the bad screenshot plus the outerHTML of the main scrolling container. A fixed pixel height (`capture_mode: 1600`) is a valid workaround.

### 5.5 Shared: HAR and Firefox session import
- **Relies on:** HAR fields `log.entries[].request.{url,cookies,headers}` and `response.{cookies,headers,status}`, plus response `Set-Cookie` expiry. Bearer tokens come from `Authorization: Bearer …`. Firefox: `profiles.ini`, `cookies.sqlite` table `moz_cookies`, and `sessionstore-backups/recovery.jsonlz4` (mozLz4) for session cookies.
- **Code:** `capture.py`: `_parse_har_lenient`, `import_cookies_to_session`, `_sanitize_session_file`. `gui.py`: `_detect_firefox_profiles`, `_import_firefox_cookies`.
- **Breaks as:** `Error: could not parse HAR file`, `Imported 0 cookies`, or an import that "works" but captures land on login pages. Browser export formats change rarely; a session dying immediately is more often a cookie-scope or expiry problem.

### 5.6 AWS console (aws-prod, aws-sec-prod, aws-master)
- **Relies on:** `*.console.aws.amazon.com` with `region=` and hash routes, the `aws-userInfo` cookie (JSON with `alias` and `arn`) to tell accounts apart in a HAR, and console cookies scoped to `.aws.amazon.com`.
- **Code:** `capture.py`: the AWS cookie-scope repair in the HAR import (around `import_cookies_to_session`), `BANNER_CSS`. Most URLs and IDs are in `config.yaml`.
- **Breaks as:** login redirects right after a HAR import (scope problem), or wrong or empty pages (moved resource or route).

### 5.7 AWS Athena saved query (aws-logs)
- **Relies on:** `https://eu-west-1.console.aws.amazon.com/athena/home?region=eu-west-1#/query-editor`, the `primary` workgroup, and these UI steps in order:
  1. Optional `button:has-text("Acknowledge")`.
  2. `role=tab[name="Saved queries"]`.
  3. A link with the query UUID, after which an enabled *Run* button must appear: `button:not([disabled]):has(span:text-is("Run"))`.
  4. `role=button[name="Run" s]`, then a 30 s wait.

  A fixed 1600 px height is forced, because full-page mode blanks the editor. Direct saved-query links don't work: Athena redirects them to an empty editor.
- **Code:** `resolve.py`: `DYNAMIC_TEMPLATES["aws_athena_saved_query"]`, `_apply_fixed_template`. `capture.py`: click-steps runner in `_screenshot_page`.
- **Breaks as:** `Required click step not visible: …` or `Post-click selector not visible: …`.
- **Collect:** a screenshot and the outerHTML of the Saved queries tab and the Run button area.

### 5.8 Freshservice ticket lists (New Hire, Termination, Ticket Filter)
- **Relies on:**
  - The ticket list page `https://<host>/a/tickets/view/new?…&query_hash=<JSON>` makes a `GET /api/_/tickets` request.
  - That request returns JSON `{"tickets": [{"id", "human_display_id", "subject", …}], "meta": {…}}`, sorted the way the page sorts.
  - Ticket pages live at `/a/tickets/<id>`.
  - The New Hire and Termination flows build `query_hash` themselves:
    - optional workspace and requester conditions from the system's `ticket_filter` in `config.yaml` (`ticket_filter_conditions`; the requester `name` must match Freshservice exactly, including spaces);
    - `created_at` with `operator: is_greater_than` and value `{"from","to"}` as ISO UTC (local midnight of the start day, and of the day after the end day);
    - `tags` `is_in` `["new_hire","new_joiner"]` or `["termination"]`.
  - The Ticket Filter forces `page=1&per_page=100` on the pasted URL.
- **Freddy AI panel:** each ticket capture first clicks the panel's close button, found as the `aria-label="Close"` element after `[data-testid="copilot-chat-clear-conversation"]` (`FRESHSERVICE_TICKET_STEPS`, optional). If Freddy's markup changes, the panel reappears on the right of the screenshots.
- **Why it works this way:** the ticket list is read from the response the page itself receives, inside the logged-in browser. This avoids scraping the table and avoids Python HTTP calls, which would need the cookies and certificates.
- **Code:** `resolve.py`: `DYNAMIC_TEMPLATES["freshservice_*"]`, `ticket_filter_conditions`, `freshservice_filter_url`, `ticket_date_range`, `_first_page`, `_fetch_ticket_list`, `resolve_ticket_lists`. `capture.py`: the call to `resolve_ticket_lists` before Phase 2. `gui.py`: `_template_field_widget`, `_template_field_error`.
- **Breaks as:**
  - `✗ <file>: Timeout … waiting for event "response"`: the page no longer calls `/api/_/tickets`, or the session is dead.
  - `ticket list returned HTTP <n>`.
  - `the filter returned no tickets`: the filter format, requester or tags changed.
  - A `KeyError: 'id'`: the response shape changed.
  - `config error: ticket_filter…`: the system's `ticket_filter` in `config.yaml` is malformed (e.g. a requester without `id`). Fix the config, not the code.
- **Collect:** with DevTools open, load a working filter in the browser. Copy the URL from the address bar. Copy the request URL and the response of the call that loads the ticket list (*Copy as cURL* without cookies, then *Copy response*).
- **When requester or workspace change**, fix the system's `ticket_filter` in `config.yaml`; when tags change, fix the template's `ticket_tags`. Not the code logic.

### 5.9 GitLab templates (latest MR, latest pipeline)
- **Relies on:** API v4: `GET /api/v4/projects/<id>/merge_requests?state=merged&order_by=updated_at&sort=desc&per_page=1` → `[0].iid`; the MR's `merge_commit_sha`; `GET …/pipelines?sha=<sha>` → `[0].id`. Calls use Python `urllib` with the session cookies, so they need the system's `host` and a valid cookie session.
- **Code:** `resolve.py`: `DYNAMIC_TEMPLATES["gitlab_*"]`, `resolve_dynamic_urls`, `_api_fetch`, `_pick`.
- **Breaks as:** `✗ Resolve mr_iid|commit_sha|pipeline_id: <HTTP error / KeyError / IndexError>`.
- **Collect:** the API response from the browser (open the API URL while logged in).

### 5.10 Jira (JQL search, firewall review templates, page layout)
- **Relies on:** `GET /rest/api/3/search/jql?jql=…&maxResults=N&fields=key,summary` → `issues[].key` and `issues[].fields.summary`; issue pages at `/browse/<key>`. Firewall-review templates use labels `firewall-review` plus `external` or `internal`. The layout rules use the test IDs from 5.4.
- **Code:** `resolve.py`: `resolve_jql_items`, `DYNAMIC_TEMPLATES["jira_*"]`. `capture.py`: `SYSTEM_JS`.
- **Breaks as:** `✗ JQL search: …`, `✗ JQL returned 0 results`, or clipped issue screenshots.

### 5.11 Jamf Pro
- **Now uses Interactive** (5.13), which needs none of the below. The bearer-token replay only applies if Jamf is switched back to a HAR session.
- **Relies on:** the bearer token from the HAR. The token accepted by `/api/v1/auth` is preferred. During replay, the bot answers `/api/v1/auth/token` with `{"token", "expires"}` and adds `Authorization` to the hosts seen in the HAR. The token lasts about 1 h; config caps the session at 15 min. The advanced search's **View** results open in the new UI; config waits for the heading `text=/\d+ Computers in/` (`click_wait_for_selector`). The classic UI pages use selectors from config: `button#view-button`, `#Scope > a` → `#Scope.active`, `#TAB_CRITERIA > a` → `#TAB_CRITERIA.active`.
- **Code:** `capture.py`: the bearer token injection in `open_browser` and the bearer extraction in the HAR import.
- **Breaks as:** the Jamf UI shows its login page or empty data even with a fresh HAR (an auth API change), or click-step errors (UI change).

### 5.12 YesWeHack
- **Now uses Interactive** (5.13). YesWeHack keeps its login as an `access_token` (with `logout_timestamp`) in the site's localStorage, not in cookies. The shared Chrome profile stores that localStorage itself, so it survives restarts; the per-system session file only holds cookies. If the profile is deleted, log in again.
- **On a HAR session instead**, the token comes from the HAR and is written into localStorage on the exact origin `https://yeswehack.com` by a `bearer_local_storage` block in `config.yaml` (`origin`, `token_key: access_token`, `expiry_key: logout_timestamp`). The block is ignored for Interactive systems.
- **Code:** `capture.py`: the `bearer_local_storage` init script in `open_browser` (HAR/Isolated only).
- **Breaks as:** pages render logged out. Usually renamed localStorage keys: check DevTools → Application → Local Storage while logged in (key names only).

### 5.13 Microsoft SSO / SharePoint, and Interactive (Chrome profile)
- **Relies on:** the `FedAuth` cookie for expiry and `login.microsoftonline.com` for login detection. Microsoft can end sessions before `FedAuth` expires.
- **Names:** the GUI method **Interactive** is `session_hint: interactive` (shared real-Chrome profile, any identity provider); **Interactive – Isolated** is `session_hint: isolated` (one built-in Chromium context per system, needed for several accounts on one site such as AWS). The old values `entra` and `login` are mapped to these by `normalize_session_hints` in `capture.py`. Labels live in `SESSION_METHOD_LABELS` in `gui.py`.
- **Interactive** (`session_hint: interactive`; e.g. SharePoint, Jamf, Freshservice) relies on:
  - Google Chrome installed (`channel="chrome"`) and the company policy force-installing the Microsoft SSO extension `ppnbnpeolgkicgegkbkbjmhlideopiji`, which talks to Company Portal through `/Library/Google/Chrome/NativeMessagingHosts/com.microsoft.browsercore.json`. The bundled Chromium can't do this (its signature is rejected), which is why HARs were needed before.
  - Playwright's default flags that block extensions being removed (`CHROME_IGNORED_DEFAULT_ARGS`).
  - Chrome allowing automation of a non-default profile (`--user-data-dir`); Chrome 136+ blocks it only for the default profile.
  - Each system's cookies (filtered to its evidence and login hosts) being saved to `sessions/<system>.login.json`. Before capture, only the cookies the profile is missing are re-added (Chrome drops browser-session cookies on restart); the profile's own, newer cookies are never overwritten.
  - Silent SSO finishing during warm-up: `_warm_up` waits until the page URL has been stable for 3 s (max 30 s), because Jamf re-signs in after `load` via `?oidcToken=`; parallel tabs racing on an unfinished sign-in end on "Jamf Pro Login".
- **Code:** `capture.py`: `launch_chrome_profile`, `open_interactive_browser`, `system_storage_state`, `close_browsers`, and the Interactive branches in `main()` (session save, headless relaunch). `gui.py`: `SESSION_METHOD_LABELS`.
- **Breaks as:** `✗ Google Chrome could not open the Interactive profile` (Chrome missing, or the profile in use by another run); Microsoft `AADSTS530xx` errors on the login tab (device not accepted, e.g. the extension isn't running); captures on a login page after Continue (cookies not saved for the right hosts).
- **Collect:** the Microsoft error code and "More details" from the login tab, `chrome://policy` and `chrome://extensions` from the bot's Chrome window.
- **Breaks as:** captures land on the Microsoft sign-in page. Usually just re-import the HAR; it's a code problem only if the cookie name changed.

### 5.14 Sites that only need config changes
Okta admin, Cloudflare, Datadog, Splunk, incident.io, FleetDM, the status page and GitLab UI pages use only the generic capture code. When they break, the fix is almost always in `config.yaml`: a URL route, a resource ID, a query parameter or a `click_selector`. Their session cookies are covered in 5.1.

---

## 6. What's in `config.yaml` (fix here first)

- Per evidence item: `url` / `url_template`, `click_selector`, `click_steps`, `wait_for_selector`, `expand_selector`, `type_selector`, `delay`, `capture_mode`, and IDs inside URLs (AWS resources, Okta groups, Datadog monitors, Jamf computer IDs, Cloudflare account and devices, incident.io filters).
- Per system: `login_url`, `host` (needed for GitLab and Jira API templates), `session_expiry_minutes`, `session_expiry_cookie`, `bearer_local_storage`, `viewport`.
- Censoring patterns (OCR regexes, literals) are in the `censor` / `ocr` / `dom` sections. They depend on what the screenshots contain, not on site behaviour.

---

## 7. Keeping this file current

When adding or changing a site-specific feature, add or update its entry in section 5. Include what the site must do, which functions are involved, the exact error text, and what to collect. Remove entries for features that are deleted.
