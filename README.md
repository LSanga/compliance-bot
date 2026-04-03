# Compliance Evidence Screenshot Bot

<p align="center">
  <img src="icon.png" alt="Compliance Bot" width="128">
</p>

Automates capturing full-page screenshots of web consoles (AWS, GitLab, Jira, Okta, etc.) for compliance audits such as SOC2 and ISO27001.

## Table of Contents

- [Features](#features)
- [Setup](#setup)
- [Quick Start](#quick-start)
- [Profiles](#profiles)
- [Importing Browser Cookies](#importing-browser-cookies)
- [AWS Login — FullReadOnly Role](#aws-login--fullreadonly-role)
- [GUI](#gui)
  - [Capture tab](#capture-tab)
  - [Configuration tab](#configuration-tab)
  - [Timestamp tab](#timestamp-tab)
  - [Log tab](#log-tab)
- [Configuration](#configuration)
  - [Required fields per evidence item](#required-fields-per-evidence-item)
  - [Optional fields per evidence item](#optional-fields-per-evidence-item)
  - [Optional fields per system](#optional-fields-per-system)
- [Capture Options](#capture-options)
  - [Session Reuse](#session-reuse)
- [Timestamp Options](#timestamp-options)
- [Output Structure](#output-structure)
- [Workflow](#workflow)
- [Overwrite Behaviour](#overwrite-behaviour)
- [Date Folder Toggle](#date-folder-toggle)

## Features

- **YAML config** — define all evidence targets in one file, no code changes needed
- **Profiles / roles** — pre-defined system groups per team (security, devops, public) via `--profile`
- **GUI** — graphical interface with tabs for Capture, Configuration, Timestamp, and Log
- **SSO-friendly** — launches headed browsers, waits for you to log in via Okta/SSO, then captures unattended
- **Login-all-then-capture** — all browsers open at once for login; click "Continue ↵" in the GUI (or press Enter in CLI), then walk away
- **Browser cookie import** — import HAR files from Firefox to skip manual login, with auto-detection of which system each HAR belongs to
- **Public site support** — set `login_url: null` to skip login for public pages
- **Full-page screenshots** — captures entire scrollable pages, expanding inner scroll containers
- **Disabled systems** — mark systems as `disabled: true` to hide from capture while keeping config intact
- **Per-evidence selection** — in the GUI, select individual evidence items; only checked items are captured
- **Concurrent tabs** — configurable `max_tabs` per system to capture multiple pages in parallel batches
- **Category filtering** — tag evidence with categories and selectively capture via `--categories`
- **Multi-account support** — use separate system entries for different accounts (e.g. `aws-prod`, `aws-dev`)
- **Pre-capture interactions** — type text, click elements, expand containers before capturing
- **Date-stamped folders** — organises output by date (toggleable)
- **Run log & manifest** — JSON metadata for every capture (success/failure, timestamps, URLs)
- **Timestamping** — companion script overlays per-evidence capture timestamps (never modifies originals)
- **Persistent profiles** — optionally reuse browser sessions across runs
- **SSO session warm-up** — pre-navigates the first evidence URL when session cookies are loaded, so concurrent tabs don't race on SSO redirects
- **Graceful failure** — if one screenshot fails, the rest continue

## Setup

```bash
# Install Python dependencies
pip install -r requirements.txt

# Install Playwright browsers (Chromium)
playwright install chromium
```

## Quick Start

```bash
# 1. Edit config.yaml with your evidence targets
#    (see config.yaml for format and examples)

# 2. Validate your config without launching a browser
python capture.py --dry-run

# 3. Capture all systems
python capture.py

# 4. Capture specific systems only
python capture.py --systems aws gitlab

# 5. Use a profile (pre-defined system group)
python capture.py --profile security

# 6. Import cookies from a HAR file to skip manual login
python capture.py --import-cookies sharepoint site.har

# 7. Add timestamps
python timestamp.py evidence/2026-03-09

# 8. Launch the GUI
python gui.py
```

## Profiles

Profiles group systems by team/role. Define them in `config.yaml`:

```yaml
profiles:
  security:
    description: "Security team – full access"
    systems: [aws-prod, aws-sec-prod, okta, sharepoint, incident-io, status-page]
  devops:
    description: "DevOps – same minus aws-sec-prod"
    systems: [aws-prod, okta, sharepoint, incident-io, status-page]
  public:
    description: "Public systems only"
    systems: [status-page]
```

Use via CLI (`--profile security`) or select in the GUI dropdown.

## Importing Browser Cookies

If you are already logged in to a site (e.g. SharePoint, GitLab) in your
browser, you can export cookies and import them to skip manual login.
No browser extensions are needed — use the built-in Firefox DevTools HAR export.

### Export as HAR (recommended)

1. **Firefox** (recommended):
   - Open the site and log in.
   - Open DevTools (`F12`) → **Network** tab.
   - Reload the page to capture requests.
   - Click the gear icon (⚙) → **Save All As HAR**.
   - Save the `.har` file to the `har_imports/` folder.

> **Note on Chrome/Edge:** Chrome's HAR export strips all cookies and session data (both the download button and "Copy all as HAR"), making it unusable for cookie import. Use Firefox instead.

2. Import into the capture tool:
   ```bash
   # CLI: import a single HAR for a specific system
   python capture.py --import-cookies sharepoint site.har
   ```
   Or use the **Browser Sessions** panel in the GUI (recommended):
   - Drop all `.har` files into the HAR folder (default: `har_imports/`)
   - Click **Import All** — the tool auto-detects which system each HAR belongs to by matching domains against your configured evidence URLs
   - Import results are shown in the Log tab
   - The **Session status** list shows which systems have active sessions (✓) and which don't (✗)
   - Click **Select systems with session** to check only systems that have imported cookies

> **Note:** Firefox `cookies.txt` files are also supported as a fallback format.

## AWS Login — FullReadOnly Role

When logging into AWS accounts via SSO, you will be presented with a role
selection screen. **Always choose the `FullReadOnly` role** for evidence
captures. This ensures read-only access and matches audit expectations.
The terminal will show a reminder when AWS systems are being captured.

## GUI

Launch the graphical interface for easier operation:

```bash
python gui.py
# or with a custom config:
python gui.py --config my-config.yaml
```

### Capture tab
- Select a profile or manually check/uncheck systems and individual evidence
- Selecting/deselecting evidence auto-toggles the parent system checkbox
- Set output folder, date subfolder toggle, delay, category filters
- **Browser Sessions panel** (right side):
  - Set a HAR folder, click Import All to auto-detect and import cookies for all systems at once
  - Auto-imports new/updated HAR files on launch (configurable in Run Settings)
  - Session status list shows which systems have active sessions
  - "Select systems with session" button to quickly check only authenticated systems
- Timestamp images automatically after capture
- Dry-run or start capture
- Disabled systems are hidden from this tab

### Configuration tab
- Browse all systems and evidence in a tree view (sorted by category A-Z)
- Edit any field: URL, delay, capture mode, viewport, selectors, click/expand options
- Toggle systems as disabled/enabled
- Timestamp settings editor with live preview
- Run Settings: date subfolder, timestamp after capture, maximize window, auto-import HAR on launch
- Add new systems (optionally using an existing system as a template)
- Add new evidence items to any system
- Delete systems or individual evidence entries
- Unsaved changes warning when switching tabs
- Save Config writes changes to disk and refreshes the Capture tab

### Timestamp tab
- Select any evidence folder to apply timestamps (Browse or quick-pick from existing date folders)
- Useful when you didn't enable "Timestamp after capture" during the run
- Runs `timestamp.py` with output streamed to the Log tab

### Log tab
- Live output from captures and timestamp runs
- Logs persist across runs (separated by horizontal rules); Clear Log button to reset
- "Continue ↵" button sends Enter to the running subprocess (for confirming login prompts)
- Open run_log.json directly

## Configuration

Edit `config.yaml` to define your evidence targets. Each system has a `login_url` and a list of evidence items:

```yaml
systems:
  aws-prod:
    login_url: "https://your-org.okta.com/app/amazon_aws/.../sso/saml"
    max_tabs: 3
    evidence:
      - url: "https://us-east-1.console.aws.amazon.com/inspector/v2/home"
        file_name: "inspector-activated"
        description: "Show that AWS Inspector is activated"
        category: "Vulnerability Management"
        capture_mode: fullpage
```

### Required fields per evidence item

| Field         | Description                                           |
|---------------|-------------------------------------------------------|
| `url`         | Full URL of the page to screenshot                    |
| `file_name`   | Filename-safe identifier (becomes `<file_name>.png`)  |
| `description` | What this evidence demonstrates (for audit docs)      |

### Optional fields per evidence item

| Field               | Description                                                                 |
|---------------------|-----------------------------------------------------------------------------|
| `category`          | Evidence category (e.g. `"Encryption"`) — used with `--categories` filter   |
| `capture_mode`      | `"fullpage"`, `"viewport"` (default), or integer for custom height in px   |
| `delay`             | Seconds to wait after page load before screenshot (default: 3)             |
| `page_timeout`      | Page load timeout in seconds (default: 60)                                  |
| `wait_for_selector` | CSS selector to wait for before screenshot                                  |
| `viewport`          | Custom viewport as `{width: N, height: N}`                                  |
| `type_text`         | Text to type into a field before capturing (presses Enter, waits for load)  |
| `type_selector`     | CSS selector of the input field for `type_text` (default: `"input"`)       |
| `click_selector`    | CSS selector of a single element to click before capture (e.g. table row to open a side panel) |
| `click_pause`       | Seconds to wait after `click_selector` click (default: 2)                  |
| `click_all`         | CSS selector to click repeatedly until it disappears (e.g. "Show More" buttons) |
| `click_all_pause`   | Seconds to wait between `click_all` clicks (default: 2)                    |
| `expand_selector`   | CSS selector of a container to force-expand for fullpage capture (e.g. `"div.data-list-content"` for Okta tables). Unconstrains the element and all ancestors |

### Optional fields per system

| Field           | Description                                                              |
|-----------------|--------------------------------------------------------------------------|
| `login_url`     | SSO login URL. Set to `null` or omit for public sites (no login needed)  |
| `max_tabs`      | Max concurrent browser tabs for this system (default: 3)                 |
| `delay`         | Default delay for all evidence in this system (overridden per-evidence)  |
| `page_timeout`  | Default page timeout for this system (overridden per-evidence)           |
| `session_file`  | Path to saved session state JSON (skips manual login when present)       |
| `disabled`      | Set to `true` to exclude from captures (still visible in Configuration tab) |
| `retries`       | Number of retries for failed evidence captures (default: 2)              |

> **Priority:** evidence-level > system-level > CLI default

## Capture Options

```
python capture.py [OPTIONS]

Options:
  --config PATH            Path to YAML config (default: config.yaml)
  --output DIR             Base output directory (default: evidence)
  --systems NAME...        Only capture specific systems
  --categories CAT...      Only capture evidence matching these categories
  --evidence-filter SYS:IDX,IDX...
                           Only capture specific evidence indices per system
                           (e.g., --evidence-filter okta:0,2 aws-prod:1)
  --delay SECONDS          Wait after page load before screenshot (default: 3)
  --profile NAME           Use a named profile from config
  --profile-dir DIR        Store persistent browser profiles for session reuse
  --save-session DIR       Save session cookies per system after login
  --import-cookies SYSTEM FILE
                           Import Firefox cookies (repeatable)
  --no-overwrite           Skip evidence items whose screenshot already exists
  --dry-run                Print plan without launching a browser
```

### Session Reuse

To avoid logging in manually every time:

```bash
# First run: log in and save sessions
python capture.py --save-session sessions/

# This creates sessions/aws-prod.json, sessions/okta.json, etc.
```

Then add `session_file` to each system in `config.yaml`:

```yaml
  aws-prod:
    login_url: "https://..."
    session_file: "sessions/aws-prod.json"
```

Subsequent runs will load the saved cookies and skip the login prompt. Re-run with `--save-session` when sessions expire.

> **Security:** Session files contain authentication cookies. Add `sessions/` to `.gitignore` and do not share them.

## Timestamp Options

```
python timestamp.py EVIDENCE_DIR [OPTIONS]

Options:
  --position          top-left, top-right, bottom-left, bottom-right (default: bottom-right)
  --opacity           Background opacity 0-255 (default: 200)
  --font-size         Font size in pixels (default: 28)
  --output DIR        Custom output directory (default: <evidence_dir>/timestamped)
```

## Output Structure

```
evidence/
  2026-03-09/                  # date folder (toggle USE_DATE_FOLDER in capture.py)
    aws/
      inspector-activated.png
      guardduty-findings.png
    gitlab/
      cicd-settings.png
    manifest.json              # metadata for successful captures
    run_log.json               # full log with successes, failures, errors
    timestamped/               # created by timestamp.py
      aws/
        inspector-activated.png
        guardduty-findings.png
      gitlab/
        cicd-settings.png
```

## Workflow

1. **Configure** — edit `config.yaml` to add/remove evidence targets
2. **Capture** — run `capture.py`; browsers open for all systems needing login
3. **Login** — complete SSO in each browser window, then press Enter once
4. **Wait** — the script captures all evidence unattended across all systems
5. **Review** — check the output folder and `run_log.json` for any failures
6. **Timestamp** — run `timestamp.py` to add per-evidence capture timestamps
7. **Deliver** — hand the evidence folder (or timestamped subfolder) to the auditor

## Overwrite Behaviour

- **Same-day re-run**: existing screenshots are overwritten (you want fresh captures)
- **`--no-overwrite`**: skips evidence items whose file already exists (useful for resuming an interrupted run)
- **Never deletes** folders or files it didn't create

## Date Folder Toggle

In `capture.py`, set `USE_DATE_FOLDER = False` to omit the date from the folder path:

```python
USE_DATE_FOLDER = False  # evidence/aws/... instead of evidence/2026-03-09/aws/...
```
