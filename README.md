# Compliance Evidence Screenshot Bot

<p align="center">
  <img src="icon.png" alt="Compliance Bot" width="128">
</p>

Automates capturing full-page screenshots of web consoles (AWS, GitLab, Jira, Okta, etc.) for compliance audits such as SOC2 and ISO27001.

## Table of Contents

- [TL;DR](#TL;DR)
- [Features](#features)
- [Setup](#setup)
- [Quick Start](#quick-start)
- [Recommended Workflow](#recommended-workflow)
- [Profiles](#profiles)
- [Session Management](#session-management)
  - [Import from HAR file (recommended)](#import-from-har-file-recommended)
  - [Login & Save Session](#login--save-session)
  - [Session Source Selection](#session-source-selection)
  - [Session Testing](#session-testing)
  - [Security Note](#security-note)
- [Headless Mode](#headless-mode)
- [Parallel Capture](#parallel-capture)
- [Screen Lock Prevention](#screen-lock-prevention)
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
- [Overwrite Behaviour](#overwrite-behaviour)
- [Date Folder Toggle](#date-folder-toggle)

## TL;DR
The easiest way to use this tool is to just to use the GUI, most options are straightforward.
```
python gui.py
``` 

## Features

- **YAML config** — define all evidence targets in one file, no code changes needed
- **Profiles / roles** — pre-defined system groups per team (security, devops, public) via `--profile`
- **GUI** — graphical interface with tabs for Capture, Configuration, Timestamp, and Log
- **macOS executable** — build with PyInstaller; config.yaml stays external for easy updates
- **Headless mode** — systems with saved sessions or no login run in headless (invisible) browsers, no windows stealing focus
- **SSO-friendly** — launches headed browsers only when manual login is needed; waits for you to log in via Okta/SSO, then captures unattended
- **Login-all-then-capture** — all browsers open at once for login; click "Continue ↵" in the GUI (or press Enter in CLI), then walk away
- **Parallel cross-system capture** — interleaved batching captures evidence across all systems simultaneously, not one system at a time
- **Concurrent tabs** — configurable `max_tabs` per system (default: 5) to capture multiple pages in parallel batches
- **Smart page-load detection** — navigates all tabs at once, then confirms page load events (no wasted `networkidle` timeouts)
- **Session management** — multiple ways to import browser sessions:
  - **HAR file import** — import cookies from Firefox DevTools HAR exports with auto-detection
  - **Login & Save** — open a browser, log in manually, save session automatically
  - **Session source selection** — when both HAR and Login sessions exist, pick which one to use via radio buttons
  - **Firefox cookie import** — reads persistent + session cookies from Firefox's database and recovery files
- **Session enable/disable** — toggle sessions on/off per system without deleting them
- **Session testing** — verify imported sessions work by opening a browser to the first evidence URL without capturing
- **Public site support** — set `login_url: null` to skip login for public pages; public systems are hidden from session panels
- **Full-page screenshots** — captures entire scrollable pages, expanding inner scroll containers
- **Disabled systems** — mark systems as `disabled: true` to hide from capture while keeping config intact
- **Per-evidence selection** — in the GUI, select individual evidence items; only checked items are captured
- **Category filtering** — tag evidence with categories and selectively capture via `--categories`
- **Multi-account support** — use separate system entries for different accounts (e.g. `aws-prod`, `aws-dev`)
- **Pre-capture interactions** — type text, click elements, expand containers before capturing
- **Date-stamped folders** — organises output by date (toggleable)
- **Per-evidence & total timing** — capture logs show elapsed time per screenshot, per system, and total run time
- **Screen lock prevention** — automatically runs `caffeinate` on macOS to prevent sleep during captures
- **Timestamping** — companion script overlays per-evidence capture timestamps (never modifies originals)
- **Skip existing files** — `--no-overwrite` for both capture and timestamp to resume interrupted runs
- **Abort button** — kill a running capture and all spawned browsers instantly
- **Config change logging** — all configuration changes are timestamped in the Log tab
- **Persistent run settings** — date subfolder, timestamp after capture, save session, skip existing files — all persist in config.yaml
- **Persistent browser profiles** — optionally reuse browser sessions across runs via `--profile-dir`
- **SSO session warm-up** — pre-navigates the first evidence URL when session cookies are loaded, so concurrent tabs don't race on SSO redirects
- **Graceful failure** — if one screenshot fails, the rest continue
- **Run log & manifest** — JSON metadata for every capture (success/failure, timestamps, URLs, per-item and system-level timings)
- **Session file sanitisation** — auto-fixes invalid cookie timestamps (milliseconds → seconds) before loading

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
python timestamp.py evidence/2026-04-09

# 8. Launch the GUI
python gui.py
```

## Recommended Workflow

The fastest way to run the bot is to **set up sessions first**, then let it capture everything in the background with no browser windows. There are two approaches:

### Option A: Import HAR files

1. For each system, open the site in **Firefox** and log in
2. Open DevTools (`F12`) → **Network** tab → reload the page
3. Gear icon (⚙) → **Save All As HAR** → save to the `har_imports/` folder
4. In the GUI **Capture tab**, click **Import All** — systems are auto-matched by domain
5. Click **Start Capture** — all systems run in headless mode (no windows), fully unattended

### Option B: Login & Save Session

1. Select systems in the **Capture tab**
2. Click **🔑 Login and Save Session**
3. Browsers open for each system — complete SSO/MFA login in each
4. Press **Continue ↵** in the Log tab — sessions are saved automatically
5. Next time you click **Start Capture**, those systems run headless — no login needed

> **Why this matters:** With sessions loaded, the bot launches invisible (headless) browsers, captures all evidence across all systems in parallel, and finishes in under a minute — no windows popping up, no screen lock interruptions, no babysitting.

## Profiles

Profiles group systems by team/role. Define them in `config.yaml`:

```yaml
profiles:
  security:
    description: "Security team"
    systems: [aws-prod, aws-sec-prod, okta, sharepoint, incident-io, status-page]
  devops:
    description: "DevOps team
    systems: [aws-prod, sharepoint, incident-io, status-page]
  public:
    description: "Public systems only"
    systems: [status-page]
```

Use via CLI (`--profile security`) or select in the GUI dropdown.

## Session Management

Sessions store browser cookies so you don't have to log in manually every time. The GUI provides multiple methods to create and manage sessions.

Each method saves to a separate file — HAR imports go to `sessions/{system}.har.json` and Login & Save sessions go to `sessions/{system}.login.json`. When both exist for a system, the Sessions panel shows radio buttons to pick which one is active. This means importing a new HAR file never overwrites your Login & Save session, and vice versa.

> **Which method should I use?** For most systems, **HAR import** is fastest. For AWS and other OAuth/SSO-heavy systems where HAR cookies don't capture the full auth chain, use **Login & Save**.

### Import from HAR file

Export a HAR file from Firefox DevTools and import it. This is the most reliable method for all site types.

1. Open the site in Firefox and log in
2. Open DevTools (`F12`) → **Network** tab → reload the page
3. Click the gear icon (⚙) → **Save All As HAR**
4. Save the `.har` file to the `har_imports/` folder (use **Open folder** in the GUI to find it)
5. In the **Capture tab** sessions panel, click **Import All**

Systems are auto-detected by matching domains. HAR files are also auto-imported on app launch (configurable).

> **Note:** Chrome/Edge HAR exports strip cookies, making them unusable. Use Firefox.

> **Multiple accounts on the same domain (e.g. AWS):** If you have several systems sharing the same host (like `aws-prod`, `aws-sec-prod`, `aws-master`), their HAR files will look identical by domain. When you click **Import All**, the tool will detect the ambiguity and show a dialog asking which system each file belongs to. Auto-import on launch skips ambiguous files — use **Import All** manually for these.

### Login & Save Session

For fresh logins (e.g. when sessions have expired or for first-time setup):

1. Select systems in the **Capture tab**
2. Click **🔑 Login and Save Session** in the bottom bar
3. A browser opens for each selected system — complete SSO/MFA login
4. Press **Continue ↵** in the Log tab
5. Sessions are saved automatically

Login & Save always opens a fresh browser, even if a session already exists — so you can use it to re-authenticate expired sessions.

This also happens during normal captures when "Save session after login" is enabled in Run Settings.

> **AWS and OAuth systems:** HAR imports only capture cookies from the console domain, not the OAuth signin domain. AWS's auth flow redirects to `signin.aws.amazon.com`, which needs its own cookies. Use Login & Save for AWS — it captures cookies from all domains visited during the SSO flow.

### Session Source Selection

When both a HAR session and a Login & Save session exist for the same system, the Sessions panel shows radio buttons under the system checkbox:

```
☑ aws-prod
    ◉ HAR import  —  10 Apr 11:45 (today)
    ○ Login & Save  —  10 Apr 12:30 (today)
```

Click a radio button to switch the active session source. The choice is saved to `config.yaml` immediately. Only the selected source is used when capturing.

- **Auto-import** (on app launch) creates/updates `.har.json` files but won't switch the active source away from a Login & Save session
- **Clear All** deletes both `.har.json` and `.login.json` files for all systems

### Session Testing

After importing sessions, you can verify they work without starting a full capture. The tool opens a browser with the session loaded and navigates to the first evidence URL. If you see the page content, the session is valid; if you're redirected to login, it has expired. Press Enter to close the test browsers.

### Security Note

Session files contain authentication cookies. Add `sessions/` to `.gitignore` and do not share them.

## Headless Mode

When a system has a saved session or no `login_url` (public site), the bot launches it in **headless mode** — no browser window appears. This means:

| System state               | Browser mode | Window visible? |
|----------------------------|-------------|-----------------|
| Session loaded             | Headless    | No              |
| Public site (`login_url: null`) | Headless | No             |
| Needs manual login         | Headed      | Yes (for SSO)   |

Headless browsers use a 1920×1080 viewport to match typical desktop screenshots. Headed browsers open maximised as before.

> **Tip:** Import sessions for all systems first (via HAR or Login & Save), then every subsequent capture runs fully headless — nothing steals focus, nothing interrupts your work.

## Parallel Capture

The bot captures evidence across **all systems simultaneously** using interleaved cross-system batching:

1. Each round picks up to `max_tabs` evidence items from every active system
2. **Phase 1 — Navigate:** all tabs navigate to their URLs at once (network requests overlap)
3. **Phase 2 — Confirm load:** each tab confirms its page has loaded (near-instant since pages loaded during Phase 1)
4. **Phase 3 — Settle:** a short shared delay (1 second) lets pages finish rendering
5. **Phase 4 — Screenshot:** each tab takes its screenshot

This means a 12-system capture with 5 tabs each can have 60 pages loading in parallel. The default `max_tabs` is 5; customise per system in `config.yaml` (e.g. `max_tabs: 2` for rate-limited systems like Okta).

Log output is prefixed with `[SYSTEM_NAME]` for readability when multiple systems run concurrently.

## Screen Lock Prevention

On macOS, the bot automatically runs `caffeinate -di` during captures in headed mode to prevent the display from sleeping and the system from idle-sleeping. This is handled automatically — no configuration needed. The `caffeinate` process is killed when the capture finishes or is aborted.

## GUI

Launch the graphical interface for easier operation:

```bash
python gui.py
# or with a custom config:
python gui.py --config my-config.yaml
```

### Capture tab

- Select a profile or manually check/uncheck systems and individual evidence items
- Selecting/deselecting evidence auto-toggles the parent system checkbox
- Set output folder, date subfolder toggle, delay, category filters
- **Sessions panel** (right side):
  - **HAR import** — folder path, Browse, Open folder, Import All, "How to export?" help
  - **Session checkboxes** — enable/disable sessions per system; when both HAR and Login sessions exist, radio buttons let you pick the active source
  - **Session date/age** — shows when each session was created ("today", "1 day ago", etc.)
  - **Select with session** — select only systems that have active sessions
- Save session after login, skip existing files, timestamp after capture — all configurable and persistent
- Dry Run or Start Capture; Abort button to kill running captures
- 🔑 Login and Save Session button for quick manual logins
- Disabled systems are hidden from this tab

### Configuration tab

- Browse all systems and evidence in a tree view (sorted by category A-Z)
- **➕ Add evidence…** row at the end of each system's children — click to quickly add evidence to that system
- Edit any field: URL, delay, capture mode, viewport, selectors, click/expand options
- Toggle systems as disabled/enabled
- Timestamp settings editor with live preview
- Run Settings: date subfolder, timestamp after capture, save session after login, skip existing files, maximize window, auto-import HAR on launch
- Add new systems (optionally using an existing system as a template)
- Add new evidence items to any system via the Add Evidence button or per-system ➕
- Delete systems or individual evidence entries
- Unsaved changes warning when switching tabs
- Save Config writes changes to disk and refreshes the Capture tab
- All dialog windows (Add System, Add Evidence, How to Export) open centered over the main window

### Timestamp tab

- Select any evidence folder to apply timestamps (Browse or quick-pick from existing date folders)
- Skip existing timestamped files option
- Useful when you didn't enable "Timestamp after capture" during the run
- Runs `timestamp.py` with output streamed to the Log tab

### Log tab

- Live output from captures, timestamp runs, session imports, and config changes
- Per-evidence and total run timing displayed in capture output
- Logs persist across runs (separated by horizontal rules); Clear Log button to reset
- "Continue ↵" button sends Enter to the running subprocess (for confirming login prompts)
- "⛔ Abort" button kills the running capture and all spawned browsers
- Open run_log.json directly

## Configuration

Edit `config.yaml` to define your evidence targets. Each system has a `login_url` and a list of evidence items:

```yaml
systems:
  aws-prod:
    login_url: "https://your-company.okta.com/app/amazon_aws/.../sso/saml"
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
| `click_selector`    | CSS selector of a single element to click before capture (e.g. table row)   |
| `click_pause`       | Seconds to wait after `click_selector` click (default: 2)                  |
| `click_all`         | CSS selector to click repeatedly until it disappears (e.g. "Show More")     |
| `click_all_pause`   | Seconds to wait between `click_all` clicks (default: 2)                    |
| `expand_selector`   | CSS selector of a container to force-expand for fullpage capture            |

### Optional fields per system

| Field           | Description                                                              |
|-----------------|--------------------------------------------------------------------------|
| `login_url`     | SSO login URL. Set to `null` or omit for public sites (no login needed)  |
| `login_hint`    | Text shown in a browser badge during Login & Save (e.g. `"Select FullReadOnly role"`) |
| `max_tabs`      | Max concurrent browser tabs for this system (default: 3)                 |
| `delay`         | Default delay for all evidence in this system (overridden per-evidence)  |
| `page_timeout`  | Default page timeout for this system (overridden per-evidence)           |
| `session_file`  | Path to saved session state JSON (`.har.json` or `.login.json`)          |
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

To avoid logging in manually every time, use the GUI's HAR import or Login & Save (recommended), or the CLI:

```bash
# First run: log in and save sessions
python capture.py --save-session sessions/

# This creates sessions/aws-prod.login.json, sessions/okta.login.json, etc.
```

Then add `session_file` to each system in `config.yaml`:

```yaml
  aws-prod:
    login_url: "https://..."
    session_file: "sessions/aws-prod.login.json"
```

Subsequent runs will load the saved cookies and skip the login prompt. In the GUI, enable "Save session after login" in Run Settings to auto-save sessions during every capture that requires login.

> **Tip:** You can disable a session per-system in the Capture tab without deleting the file — useful when a session has expired but you want to keep it for reference.

## Timestamp Options

```
python timestamp.py EVIDENCE_DIR [OPTIONS]

Options:
  --position          top-left, top-right, bottom-left, bottom-right (default: bottom-right)
  --opacity           Background opacity 0-255 (default: 200)
  --font-size         Font size in pixels (default: 28)
  --output DIR        Custom output directory (default: <evidence_dir>/timestamped)
  --no-overwrite      Skip images that already have a timestamped version
```

## Output Structure

```
evidence/
  2026-04-09/                  # date folder (toggleable in Run Settings)
    aws-prod/
      inspector-activated.png
      guardduty-findings.png
    gitlab/
      cicd-settings.png
    manifest.json              # metadata for successful captures
    run_log.json               # full log with successes, failures, errors
    timestamped/               # created by timestamp.py
      aws-prod/
        inspector-activated.png
      gitlab/
        cicd-settings.png
```

## Workflow

> **For the fastest experience**, see [Recommended Workflow](#recommended-workflow) above — import sessions first, then capture headless.

For a first-time run without sessions:

1. **Configure** — edit `config.yaml` to add/remove evidence targets (or use the Configuration tab)
2. **Capture** — run `capture.py` or click Start Capture; headed browsers open for systems needing login
3. **Login** — complete SSO in each browser window, then press Enter / Continue ↵
4. **Walk away** — the bot captures all evidence unattended across all systems in parallel
5. **Review** — check the output folder and `run_log.json` for any failures
6. **Timestamp** — run `timestamp.py` or use the Timestamp tab to add per-evidence capture timestamps
7. **Deliver** — hand the evidence folder (or timestamped subfolder) to the auditor

With "Save session after login" enabled, step 2-3 only happens once — subsequent runs skip straight to headless capture.

## Overwrite Behaviour

- **Same-day re-run**: existing screenshots are overwritten (you want fresh captures)
- **`--no-overwrite`**: skips evidence items whose file already exists (useful for resuming an interrupted run)
- **Timestamp `--no-overwrite`**: skips images that already have a timestamped copy
- **Never deletes** folders or files it didn't create
- **GUI**: "Skip existing files" checkbox in Run Settings (persists in config.yaml)

## Date Folder Toggle

In the GUI Run Settings, toggle "Date subfolder" on/off. Or in `capture.py`, set `USE_DATE_FOLDER = False`:

```python
USE_DATE_FOLDER = False  # evidence/aws/... instead of evidence/2026-04-09/aws/...
```

## macOS-Specific Features

The tool is cross-platform Python, but includes several macOS-specific enhancements:

- **Screen lock prevention** — automatically runs `caffeinate -di` during captures to prevent display and idle sleep. Killed when the capture finishes or is aborted. On other platforms this is a no-op.
- **HAR folder** — **Open folder** button uses `open` (macOS Finder). On other platforms, use your file manager to navigate to the `har_imports/` folder.
- **Headless mode** — works identically on all platforms. Systems with sessions or no login always run headless (invisible), regardless of OS.
