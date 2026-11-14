# Compliance Evidence Screenshot Bot

<p align="center">
  <img src="icon.png" alt="Compliance Bot" width="128">
</p>

Automates capturing full-page screenshots of web consoles (AWS, GitLab, Jira, Okta, etc.) for compliance audits such as SOC2 and ISO27001.

## Table of Contents

- [Features](#features)
- [Setup](#setup)
- [Quick Start](#quick-start)
- [Recommended Workflow](#recommended-workflow)
- [macOS App (Dock launcher)](#macos-app-dock-launcher)
- [Profiles](#profiles)
- [Session Management](#session-management)
  - [Import from HAR file (recommended)](#import-from-har-file-recommended)
  - [Login & Save Session](#login--save-session)
  - [Session Source Selection](#session-source-selection)
  - [Import from Firefox](#import-from-firefox)
  - [Session Testing](#session-testing)
  - [Security Note](#security-note)
- [AWS Login — Read-Only Role](#aws-login--read-only-role)
- [Headless Mode](#headless-mode)
- [Parallel Capture](#parallel-capture)
- [Screen Lock Prevention](#screen-lock-prevention)
- [Censoring](#censoring)
  - [DOM Censoring (live, during capture)](#dom-censoring-live-during-capture)
  - [OCR Censoring (post-capture)](#ocr-censoring-post-capture)
  - [Manual Censoring (interactive)](#manual-censoring-interactive)
  - [Censor Configuration](#censor-configuration)
  - [Censoring and Folder Structure](#censoring-and-folder-structure)
- [GUI](#gui)
  - [Sessions tab](#sessions-tab)
  - [Capture tab](#capture-tab)
  - [Configuration tab](#configuration-tab)
  - [Timestamp tab](#timestamp-tab)
  - [Censor tab](#censor-tab)
  - [Log tab](#log-tab)
- [Configuration](#configuration)
  - [Required fields per evidence item](#required-fields-per-evidence-item)
  - [Dynamic Evidence (resolved at capture time)](#dynamic-evidence-resolved-at-capture-time)
  - [Optional fields per evidence item](#optional-fields-per-evidence-item)
  - [Optional fields per system](#optional-fields-per-system)
- [Capture Options](#capture-options)
  - [Session Reuse](#session-reuse)
- [Timestamp Options](#timestamp-options)
- [Censor Options](#censor-options)
- [Manual Censor Options](#manual-censor-options)
- [Output Structure](#output-structure)
- [Overwrite Behaviour](#overwrite-behaviour)
- [Date Folder Toggle](#date-folder-toggle)

## Features

- **YAML config** — define all evidence targets in one file, no code changes needed
- **Profiles / roles** — pre-defined system groups per team (security, devops, public) via `--profile`
- **Sessions-first GUI** — guided workflow with tabs for Sessions, Capture, Configuration, Timestamp, Censor, and Log
- **Basic / Advanced capture modes** — Basic mode keeps routine captures focused; Advanced mode exposes profiles, delays, filtering, browser visibility, censoring, and output controls
- **macOS app launcher** — `setup.sh` installs everything and creates a "Compliance Bot" app you can pin to the Dock; no terminal needed afterwards
- **Headless mode** — systems with saved sessions or no login run in headless (invisible) browsers, no windows stealing focus
- **SSO-friendly** — launches headed browsers only when manual login is needed; after login it saves the session and relaunches headlessly unless `--headed` is set
- **Login-all-then-capture** — all browsers open at once for login; click "Continue ↵" in the GUI (or press Enter in CLI), then walk away
- **Parallel cross-system capture** — interleaved batching captures evidence across all systems simultaneously, not one system at a time
- **Concurrent tabs** — configurable `max_tabs` per system (default: 5) to capture multiple pages in parallel batches
- **Smart page readiness** — waits for load, best-effort network idle, fonts, disappearing loaders, and stable page content; persistent loaders warn but do not block screenshots
- **Session management** — multiple ways to import browser sessions:
  - **HAR file import** — import cookies and Bearer tokens from Chrome or Firefox DevTools HAR exports with direct-host auto-detection
  - **Login & Save** — open a browser, log in manually, save session automatically
  - **Session source selection** — when both HAR and Login sessions exist, pick which one to use via radio buttons
  - **Firefox cookie import** — reads persistent + session cookies from Firefox's database and recovery files
- **Resilient HAR handling** — recovers complete requests from truncated HAR exports, waits for files to finish writing, and imports new or updated HARs automatically
- **HAR lifecycle reconciliation** — records each source HAR path and modification time, refreshes legacy sessions, and removes stale HAR sessions when their source disappears
- **Token-backed SPA support** — injects imported Bearer tokens only on hosts observed in the HAR and can seed exact-origin browser storage for applications with client-side auth guards
- **Session enable/disable** — toggle sessions on/off per system without deleting them
- **Session testing** — verify imported sessions work by opening a browser to the first evidence URL without capturing
- **Public site support** — set `login_url: null` to skip login for public pages; public systems are hidden from session panels
- **Full-page screenshots** — captures entire scrollable pages, expanding inner scroll containers
- **Dynamic evidence URLs** — resolve evidence URLs at capture time via API queries:
  - **JQL Search** — query Jira with JQL and auto-capture the N most recent matching tickets (Jira systems only)
  - **Athena Saved Query** — run an AWS Athena saved query by its ID and capture the results (`aws-logs` only)
  - **Dynamic templates** — multi-step API resolve chains for GitLab pipelines, merge requests, etc.
- **Static URL variables** — reuse one URL and filename template with one or many configurable values
- **Disabled systems** — mark systems as `disabled: true` to hide from capture while keeping config intact
- **Per-evidence selection** — in the GUI, select individual evidence items; only checked items are captured
- **Category filtering** — tag evidence with categories and selectively capture via `--categories`
- **Multi-account support** — use separate system entries for different accounts (e.g. `aws-prod`, `aws-dev`)
- **Pre-capture interactions** — type text, click elements across the main page or child iframes, verify post-click state, and expand containers before capturing
- **Evidence duplication** — duplicate configured evidence with automatic `-copy`, `-copy-2`, etc. filename generation
- **Filename collision protection** — duplicate evidence filenames are rejected case-insensitively in the GUI and config validation
- **Date-stamped folders** — organises output by date (toggleable)
- **Per-evidence & total timing** — capture logs show elapsed time per screenshot, per system, and total run time
- **Screen lock prevention** — automatically runs `caffeinate` on macOS to prevent sleep during captures
- **Timestamping** — companion script overlays per-evidence capture timestamps, either over the originals (**Keep only timestamped images**, the default) or as copies in `timestamped/`
- **Three-layer censoring** — independent censoring tools that can be combined:
  - **DOM censoring** — live in-browser text replacement during capture via `--censor`; produces a second screenshot with sensitive text blacked out at the DOM level
  - **OCR censoring** — post-capture regex + Tesseract OCR scanning; pixelates matched text regions irreversibly
  - **Manual censoring** — interactive rectangle editor for drawing censor regions on images; saves reusable recipes to `censor-manual.yaml` for repeatable redaction
- **Skip existing files** — `--no-overwrite` for both capture and timestamp to resume interrupted runs
- **Abort button** — kill a running capture and all spawned browsers instantly
- **Config change logging** — all configuration changes are timestamped in the Log tab
- **Persistent run settings** — date subfolder, timestamp after capture, keep only timestamped images, save session, skip existing files — all persist in config.yaml
- **Persistent browser profiles** — optionally reuse browser sessions across runs via `--profile-dir`
- **SSO session warm-up** — pre-navigates the first evidence URL when session cookies are loaded, so concurrent tabs don't race on SSO redirects
- **Graceful failure** — if one screenshot fails, the rest continue
- **Run log & manifest** — JSON metadata for every capture (success/failure, timestamps, URLs, per-item and system-level timings)
- **Session file sanitisation** — auto-fixes invalid cookie timestamps (milliseconds → seconds) before loading

## Setup

### macOS — easy setup (recommended)

No terminal knowledge needed beyond one command.

#### Before you start

| You need | Details |
|----------|---------|
| **A Mac with Apple Silicon** (M1 or newer) | Intel Macs are not supported by the easy setup |
| **macOS 13 Ventura or newer** | Required by the Chromium browser the bot uses |
| **Python 3.10 or newer** | Step 1 below. The `python3` built into macOS is 3.9 and **will not work** |
| **An administrator password** | Only for installing Python. On a company-managed Mac without admin rights, ask IT to install Python from python.org (or check Self Service) |
| **Internet access** during setup | Downloads about 350 MB (Python packages + Chromium). On a restrictive network/VPN, make sure `pypi.org` and `cdn.playwright.dev` are reachable |
| **About 1 GB of free disk space** | ~200 MB for the bot's Python environment + ~550 MB for Chromium |

**Not needed:**

- **Google Chrome** — the bot downloads its own Chromium during setup. Your normal browser (Chrome, Edge, or Firefox) is only used to log in and export HAR files.
- **Homebrew** — only required for optional OCR censoring (see the note below). Everything else works without it.
- **Xcode or developer tools.**

#### Where to put the folder

Put the `compliance-bot` folder directly in your **home folder** (e.g. `/Users/yourname/compliance-bot`). In Finder: **Go → Home** (`⇧⌘H`), then move the folder there.

Avoid **Desktop**, **Documents**, **Downloads**, and **iCloud Drive**:

- If iCloud "Desktop & Documents" sync is turned on, macOS uploads the bot's thousands of internal files and may remove local copies to save space, which breaks the bot.
- macOS asks for permission ("Compliance Bot would like to access files in your Documents folder") the first time the app opens a file there.

Choose the location **before** running the setup — if you move or rename the folder later, you need to run the setup again.

#### Steps

1. **Install Python** — download the latest **macOS 64-bit universal2 installer** from [python.org/downloads](https://www.python.org/downloads/) and double-click it. It already includes the GUI support the bot needs.
2. **Run the setup** — open **Terminal** (Applications → Utilities → Terminal), type `bash ` (with a space), drag the `setup.sh` file from the `compliance-bot` folder into the Terminal window, and press **Enter**. It installs everything the bot needs, including the Chromium browser. When it prints **Done**, you can close Terminal.
3. **Pin it to the Dock** — a Finder window opens showing **Compliance Bot**. Drag it onto your Dock.

From now on, just click **Compliance Bot** in the Dock. See [macOS App (Dock launcher)](#macos-app-dock-launcher) for details.

**Run `bash setup.sh` again only if:** you moved or renamed the folder (the app tells you), or an update changed `requirements.txt`. Updating `config.yaml` or the `.py` files needs nothing.

> **Optional — OCR censoring** needs Tesseract, which is installed with Homebrew. If you don't have Homebrew, install it first from [brew.sh](https://brew.sh) (needs an administrator password), then run `brew install tesseract`. Without Tesseract, OCR censoring is skipped; DOM censoring and manual censoring still work.

### Requirements

- **Python 3.10 or newer** (3.14 recommended). Python 3.9 and older will **not** work — the bot fails at startup with `TypeError: unsupported operand type(s) for |`.
- **Tkinter** (Tk support for Python) — needed for the GUI.
- **Tesseract** — only needed for OCR censoring.

> **macOS note:** the `python3` that ships with macOS is 3.9, which is too old. Install a newer Python from python.org (see above) or Homebrew.

Check your version with:

```bash
python3 --version
```

### macOS (Homebrew, manual)

```bash
# 1. Install Python, its Tk support, and Tesseract
#    (python-tk must match the Python version, otherwise: "No module named '_tkinter'")
brew install python@3.14 python-tk@3.14 tesseract

# 2. In the compliance-bot folder, create a virtual environment with that Python
cd compliance-bot
python3.14 -m venv .venv
source .venv/bin/activate

# 3. Install Python dependencies
python -m pip install -r requirements.txt

# 4. Install the browser used for captures
python -m playwright install chromium

# 5. Start the GUI
python gui.py
```

Each time you open a new terminal, run `source .venv/bin/activate` from the `compliance-bot` folder before `python gui.py`.

### Other platforms

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m playwright install chromium
```

On Linux, install Tk with your package manager if needed (e.g. `sudo apt install python3-tk`).

### Troubleshooting

| Problem | Fix |
|---------|-----|
| `TypeError: unsupported operand type(s) for \|` at startup | Python is too old — use 3.10+ (see above) |
| `No module named '_tkinter'` | macOS: `brew install python-tk@3.14` (same version as your Python). Linux: `sudo apt install python3-tk` |
| `No module named 'yaml'` / `'PIL'` / `'playwright'` | Activate the venv, then `python -m pip install -r requirements.txt` |
| Capture says *"Executable doesn't exist… Please run `playwright install`"* | Run `python -m playwright install chromium` **with the same Python/venv you use to start the GUI**. The bot only uses Chromium, so the full `playwright install` is not required (but also works) |
| OCR censoring skipped / `tesseract is not installed` | macOS: `brew install tesseract` |
| **Compliance Bot** app in the Dock doesn't open | Check `launcher.log` in the `compliance-bot` folder for the error. Re-running `bash setup.sh` fixes most problems |
| "Compliance Bot was not found" alert | The `compliance-bot` folder was moved or renamed — run `bash setup.sh` again from its new location |
| `CERTIFICATE_VERIFY_FAILED` in GitLab/Jira lookups | Python's certificate store is missing (common after a Python update) — run `/Applications/Python 3.14/Install Certificates.command` |
| A capture broke because a website changed | See [AI-MAINTENANCE.md](AI-MAINTENANCE.md) — what each integration assumes and what to send an AI to fix it |

`python -m playwright` is used instead of plain `playwright` so the browser is installed for the same Python that runs the bot — a common cause of the "please run playwright install" message.

## Quick Start

```bash
# 1. Create config.yaml from the example, then add your evidence targets
cp config.example.yaml config.yaml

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

# 8. Censor sensitive data (OCR-based)
python censor.py evidence/2026-04-09

# 9. Or capture with DOM censoring enabled
python capture.py --censor

# 10. Manual censor specific images
python censor_manual.py edit evidence/2026-04-09

# 11. Launch the GUI
python gui.py
```

## Recommended Workflow

The fastest way to run the bot is to **set up sessions first**, then let it capture everything in the background with no browser windows. There are two approaches:

### Option A: Import HAR files (recommended)

**Chrome / Edge:**
1. For each system, open the site and log in
2. Open DevTools (`F12`) → **Settings** (gear icon ⚙ in the top-right of the DevTools bar)
3. In the Settings page, find the **Network** section and check **"Allow to generate HAR with sensitive data"** → close Settings (X in the top-right)
4. Back in the main DevTools panel, click the **Network** tab in the top tab bar (next to Elements, Console, Sources…) — this is a different place from the Settings section in step 3 → reload the page
5. Click the **download button** (↓) → **"Export HAR (with sensitive data)"** → save to `har_imports/`

**Firefox:**
1. For each system, open the site and log in
2. Open DevTools (`F12`) → **Network** tab → reload the page
3. Gear icon (⚙) → **Save All As HAR** → save to `har_imports/`

**Then:**
4. In the GUI **Sessions tab**, click **Import All** — systems are auto-matched by domain
5. Click **▶ Continue to Capture** — switches to the Capture tab with session-ready systems pre-selected
6. Click **Start Capture** — all systems run in headless mode (no windows), fully unattended

### Option B: Login & Save Session

1. Open the **Sessions tab** and check the systems you want to log into — **Select all Isolated** / **Select all Interactive** add every system with that Method
2. Click **🔑 Login & Save Selected**
3. Browsers open for each one so you can complete SSO/MFA (Interactive systems share one Chrome window, one tab each)
4. Press **Continue ↵** in the Log tab — sessions are saved automatically
5. Click **▶ Continue to Capture** to switch to the Capture tab with those systems selected
6. Click **Start Capture** — those systems now run headless, no login needed

> **Why this matters:** With sessions loaded, the bot launches invisible (headless) browsers, captures all evidence across all systems in parallel, and finishes in under a minute — no windows popping up, no screen lock interruptions, no babysitting.

## macOS App (Dock launcher)

`setup.sh` creates a small **Compliance Bot** app in `~/Applications` that starts the GUI with the project's own Python environment — no terminal needed. It is created on your Mac (not downloaded), so macOS opens it without any "unidentified developer" warning.

**What `setup.sh` does** (safe to re-run at any time):

1. Finds Python 3.10+ with GUI support (python.org install first, then Homebrew)
2. Creates a virtual environment in `.venv/` and installs `requirements.txt`
3. Installs Chromium for that same environment (`python -m playwright install chromium`)
4. Creates `~/Applications/Compliance Bot.app` with the bot's icon and shows it in Finder

**How the app behaves:**

- Opens the GUI from the `compliance-bot` folder, so `config.yaml`, `sessions/`, `har_imports/`, and `evidence/` work exactly as when running `python gui.py`
- Finds Homebrew tools such as Tesseract, which apps opened from the Dock otherwise don't see
- Writes startup errors to `launcher.log` in the `compliance-bot` folder (overwritten on each launch)
- Remembers where the folder is — if you move or rename it, run `bash setup.sh` again

**Updating:** replace the `.py` files (or `git pull`) and keep using the same app. If `requirements.txt` changed, re-run `bash setup.sh`.

**Sharing with colleagues:** share the `compliance-bot` folder **without** `.venv/`, `sessions/`, `har_imports/`, and `evidence/` — sessions and HAR files contain login credentials. Each person runs `setup.sh` once on their own Mac.

**Removing:** delete `~/Applications/Compliance Bot.app` and the `.venv/` folder.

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

## Session Management

Sessions store browser cookies, origin storage, and, where needed, scoped Bearer-token metadata so you don't have to log in manually every time. The **Sessions tab** is the first tab in the GUI and provides the central place to manage authentication before capture.

Each method saves to a separate file — HAR imports go to `sessions/{system}.har.json` and Login & Save sessions go to `sessions/{system}.login.json`. When both exist for a system, the Sessions tab shows radio buttons to pick which one is active. This means importing a new HAR file never overwrites your Login & Save session, and vice versa.

The Sessions tab displays each system's configured **Method** (**Interactive – Isolated**, **Interactive**, **HAR**, or **ANY**) and **Expiry** as read-only guidance (**Auto** means the expiry is detected from the session, or no fixed Expiry is configured). Edit those values under **Configuration → System**. Each session shows only when it expires and how long is left, e.g. `expires 21 Oct 04:45 (in 11h)`, or `expiry unknown` when it can't be determined. Expired sessions show in red as "EXPIRED" and sessions in the last quarter of their lifetime show in orange. Where the expiry comes from is explained in [Session expiry detection](#session-expiry-detection). Session checkboxes start unchecked so capture selection is always explicit.

#### Session expiry detection

The bot reads the real expiry from the session itself whenever possible, for both HAR imports and Login & Save:

1. **Bearer token** — the token's expiry (JWT `exp` claim)
2. **Login cookie** — the expiry of the cookie that holds the login. Known cookies are detected automatically: `aws-creds` (AWS console, 12 h), `__Host-token` (FleetDM, 5 days), `tenant.session.token` (Atlassian/Jira), `CF_Authorization` (Cloudflare Access, 24 h), `dogweb` (Datadog, 30 days), `splunkd_*` (Splunk, 1 h idle timeout), and `FedAuth` (SharePoint, 5 days). For HAR imports, the expiry comes from the server response that set the cookie, since browsers don't record it on requests. For other systems, set **Expiry Cookie** under **Configuration → System** to the cookie's name (shell-style wildcards such as `session_*` are allowed)
3. **Configured Expiry** — a fixed lifetime (`session_expiry_minutes`) measured from when the session was obtained (the source HAR's modification time for imports). Use this for systems whose login cookie has no expiry date (e.g. GitLab, Okta, incident.io), or that end sessions sooner than their cookie says (e.g. SharePoint, where Microsoft sign-in policies end the session before the 5-day `FedAuth` cookie expires)

The earliest of these wins. Leave **Expiry** empty (shown as **Auto**) to rely on detection alone; set it when a site ends sessions sooner than its cookie says — e.g. SharePoint, where Microsoft sign-in policies end the session before the 5-day `FedAuth` cookie expires — or when nothing can be detected (e.g. incident.io, GitLab). The Sessions tab shows the configured value when it is the one in effect, otherwise **Auto**. Sessions with none of these show **expiry unknown** and are never treated as expired. A cookie or token expiry is the latest possible time — a site can still end the session earlier (e.g. idle timeout or logout).

The same expiry is used everywhere: Sessions tab, Capture-tab preselection, **Clear Expired Sessions**, the automatic cleanup on launch, and capture itself (an expired session triggers a fresh login).

> **Which method should I use?** **Interactive** for most systems, whatever their sign-in (Okta, Microsoft Entra or a site's own login). **Interactive – Isolated** when several systems log in to the same site with different accounts (the AWS accounts). **HAR import** remains available as a backup for any system.

### Interactive (Google Chrome profile)

Systems with Method **Interactive** (`session_hint: interactive`) use your installed **Google Chrome** with a dedicated bot profile in `sessions/chrome-profile/`, instead of the built-in browser. It works with any identity provider: the profile keeps each site's sign-in, so one Okta or Microsoft login covers every Interactive system. Because it's genuine, company-managed Chrome, the Microsoft SSO extension installed by company policy signs you in with the Mac's device identity, so Microsoft's device-compliance check passes — something the built-in browser and HAR imports can't do. Your normal Chrome profile is never touched and can stay open.

- **One profile for all Interactive systems.** They open as tabs of a single Chrome window, and only systems that need a login get a tab. Most sign in by themselves — check the tabs, complete any that still show a login page, then press **Continue ↵** as usual.
- **One session file per system.** After login, each system's own cookies (its evidence and login hosts only) are saved to `sessions/{system}.login.json`, exactly like Interactive – Isolated. They are loaded back into the profile before capture, because Chrome drops browser-session cookies (e.g. GitLab's) when it closes. Session expiry, the Sessions tab and **Clear Expired Sessions** work the same as for other methods.
- **Capture runs headless** in the same Chrome profile after login.
- **First start is slower** (up to about a minute) while Chrome installs the policy extensions into the new profile; later starts are quick.
- Requires Google Chrome. Only one bot run can use the profile at a time. The profile holds live sessions: treat `sessions/` as secret and never commit it.

> **Different logins on the same site** (e.g. the AWS accounts) can't share one Chrome profile — the last login would replace the others. Keep those systems on **Interactive – Isolated**.

### Import from HAR file (recommended)

Export a HAR file from your browser's DevTools and import it. Both Chrome and Firefox are supported.

**Chrome / Edge:**
1. Open the site and log in
2. Open DevTools (`F12`) → **Settings** (gear icon ⚙ in the top-right of the DevTools bar)
3. In the Settings page, find the **Network** section and check **"Allow to generate HAR with sensitive data"** → close Settings (X in the top-right)
4. Back in the main DevTools panel, click the **Network** tab in the top tab bar (next to Elements, Console, Sources…) — this is a different place from the Settings section in step 3 → reload the page
5. Click the **download button** (↓) → select **"Export HAR (with sensitive data)"**
6. Save the `.har` file to the `har_imports/` folder (use **Open folder** in the GUI to find it)

> **Important:** Without step 3, Chrome strips all cookies from the export and the session won't work.

**Firefox:**
1. Open the site and log in
2. Open DevTools (`F12`) → **Network** tab → reload the page
3. Click the gear icon (⚙) → **Save All As HAR**
4. Save the `.har` file to the `har_imports/` folder

**Then:** In the **Sessions tab**, click **Import All**.

Systems are auto-detected by matching domains. HAR files are also auto-imported on app launch (configurable).

Auto-detection prioritises direct request hosts over Referer and Origin metadata. This avoids assigning a HAR to an unrelated application merely because that application appeared as the navigation source. The importer tolerates BOMs and partially truncated exports, waits until a HAR's size and modification time are stable, and recovers complete request/response entries where possible.

Imported sessions store the source HAR path and modification time. At startup, the GUI updates sessions when the source HAR is newer, refreshes older session files that lack source metadata, and removes a HAR-derived session when its source file no longer exists and no matching replacement HAR is available.

Bearer-authenticated applications are supported as well as cookie-based applications. Tokens are injected only into API hosts where the same token was observed in the HAR. Applications whose route guards read browser storage can use `bearer_local_storage` to seed the token on one exact web origin before application code runs.

```yaml
bearer_local_storage:
  origin: https://example.com
  token_key: access_token
  expiry_key: logout_timestamp  # optional; receives the JWT expiry in milliseconds
```

> **Multiple accounts on the same domain (e.g. AWS):** If you have several systems sharing the same host (like `aws-prod`, `aws-sec-prod`, `aws-master`), their HAR files will look identical by domain. When you click **Import All**, the tool will detect the ambiguity and show a dialog asking which system each file belongs to. Auto-import on launch skips ambiguous files — use **Import All** manually for these.

### Login & Save Session

For fresh logins (e.g. when sessions have expired or for first-time setup):

1. Open the **Sessions tab** and check the systems you want to log into — **Select all Isolated** / **Select all Interactive** add every system with Method **Interactive – Isolated** / **Interactive**
2. Click **🔑 Login & Save Selected**
3. A browser opens for each one (Interactive systems share one Chrome window, one tab each) — complete SSO/MFA login
4. Press **Continue ↵** in the Log tab
5. Sessions are saved automatically

Login & Save always opens a fresh browser, even if a session already exists — so you can use it to re-authenticate expired sessions.

This also happens during normal captures when "Save session after login" is enabled in Run Settings.

> **AWS and OAuth systems:** HAR imports only capture cookies from the console domain, not the OAuth signin domain. AWS's auth flow redirects to `signin.aws.amazon.com`, which needs its own cookies. Use Login & Save for AWS — it captures cookies from all domains visited during the SSO flow.

### Session Source Selection

When both a HAR session and a Login & Save session exist for the same system, the Sessions tab shows radio buttons next to the system:

```
☑ aws-prod   login   8 hours   ◉ HAR 10 Apr 11:45 (today)  ○ Login 10 Apr 12:30 (today)
```

Click a radio button to switch the active session source. The choice is saved to `config.yaml` immediately. Only the selected source is used when capturing.

- **Auto-import** (on app launch) creates/updates `.har.json` files but won't switch the active source away from a Login & Save session
- **Clear All** deletes both `.har.json` and `.login.json` files for all systems

### Import from Firefox

The tool can read cookies directly from Firefox's profile — both persistent cookies from `cookies.sqlite` and session cookies from Firefox's `recovery.jsonlz4` session recovery file. This is useful for sites where you're already logged in via Firefox.

The Firefox import uses the Python `lz4` package from `requirements.txt` to decompress session recovery files. If recovery data cannot be decoded, persistent cookies from `cookies.sqlite` can still be imported.

> **Limitation:** Some sites (e.g. GitLab behind SSO) may not have importable cookies even with recovery file support. For these, use HAR import or Login & Save instead.

### Session Testing

After importing sessions, you can verify they work without starting a full capture. The tool opens a browser with the session loaded and navigates to the first evidence URL. If you see the page content, the session is valid; if you're redirected to login, it has expired. Press Enter to close the test browsers.

### Security Note

HAR exports and session files contain authentication cookies and may contain Bearer tokens or sensitive response data. Add `har_imports/` and `sessions/` to `.gitignore`, restrict their filesystem permissions, and do not share or commit them.

## AWS Login — Read-Only Role

When logging into AWS accounts via SSO, you will be presented with a role selection screen. **Always choose your organisation's read-only role** (e.g. `ReadOnly`) for evidence captures. This ensures read-only access and matches audit expectations. The terminal will show a reminder when AWS systems are being captured.

## Headless Mode

When a system has a saved session or no `login_url` (public site), the bot launches it in **headless mode** — no browser window appears. This means:

| System state               | Browser mode | Window visible? |
|----------------------------|-------------|-----------------|
| Session loaded             | Headless    | No              |
| Public site (`login_url: null`) | Headless | No             |
| Needs manual login         | Headed      | Yes (for SSO)   |
| Manual login completed during capture | Headless after session save | No during evidence capture |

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

On macOS, the bot automatically runs `caffeinate -di` during captures to prevent the display from sleeping and the system from idle-sleeping. This is handled automatically — no configuration needed. The `caffeinate` process is killed when the capture finishes or is aborted.

## Censoring

Three independent censoring methods are available. They can be used individually or in sequence, but DOM censoring and OCR censoring are never combined on the same image (they target different stages of the pipeline).

### DOM Censoring (live, during capture)

Censors text **in the browser** before taking a screenshot. When enabled with `--censor`, each evidence item produces **two screenshots**: the original and a DOM-censored copy.

The censoring engine uses a JavaScript TreeWalker to find all text nodes and input/textarea values in the page, matching them against regex patterns and literal strings from the config. Matched text is wrapped in styled `<span>` elements (default: `background:#000; color:#000`), making it visually blacked out. Input/textarea values are replaced with `████` characters.

```bash
# Capture with DOM censoring enabled
python capture.py --censor

# Or enable "Censor during capture" checkbox in the GUI Capture tab
```

Output goes to `dom-censored/{system}/` alongside the originals in `{system}/`.

### OCR Censoring (post-capture)

Scans captured screenshots with **Tesseract OCR**, matches detected text against regex patterns and literal strings, then **pixelates** the matched regions (irreversible downscale + nearest-neighbour upscale). Originals are never modified.

```bash
# Censor timestamped screenshots (default source)
python censor.py evidence/2026-04-20

# Censor raw screenshots instead
python censor.py evidence/2026-04-20 --source .

# Dry run — preview matches without writing
python censor.py evidence/2026-04-20 --dry-run
```

Output goes to `censored/{system}/`.

Features:
- Global and per-system regex patterns and literal strings
- Per-system fixed regions (pixel coordinates) for areas OCR can't detect
- Configurable pixelation block size, padding, minimum OCR confidence, entropy filtering
- Dry run mode to preview what would be censored
- Skip existing censored files for incremental runs

### Manual Censoring (interactive)

An interactive rectangle editor for manually redacting specific areas of screenshots. Draw rectangles over sensitive content, and the tool saves the coordinates as reusable "recipes" in `censor-manual.yaml`.

```bash
# Open the interactive editor
python censor_manual.py edit evidence/2026-04-20 --source timestamped

# Re-apply saved recipes (no GUI, fully automated)
python censor_manual.py replay evidence/2026-04-20 --source timestamped
```

**Workflow:**
1. Click **✎ Manual Censor** in the GUI Censor tab (or run CLI)
2. An image picker shows all screenshots — select the ones that need attention
3. The editor opens with click-drag rectangle drawing, undo, clear, zoom, and prev/next navigation
4. On close, recipes are saved to `censor-manual.yaml` and pixelated output is written to `censored/{system}/`
5. Next time, click **▶ Replay Recipes** to re-apply the same redactions automatically

Recipe format in `censor-manual.yaml`:
```yaml
recipes:
  aws-prod/ec2-instances:
    - [120, 340, 580, 370]     # [x1, y1, x2, y2]
    - [120, 390, 580, 420]
  cloudflare/dns-records:
    - [50, 200, 400, 600]
```

### Censor Configuration

All censoring tools share pattern/string definitions in `config.yaml`:

```yaml
censor:
  global_patterns:           # regex patterns applied to all systems
    - label: "Email addresses"
      pattern: "[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\\.[a-zA-Z]{2,}"
    - label: "IPv4 addresses"
      pattern: "\\b\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\b"
  global_strings:            # literal strings censored everywhere
    - "secret-value-123"
  system_patterns:           # per-system regex patterns
    aws-prod:
      - label: "Account ID"
        pattern: "\\b\\d{12}\\b"
  system_strings:            # per-system literal strings
    aws-prod:
      - "123456789012"
  system_regions:            # fixed pixel regions (OCR censor only)
    aws-prod:
      - [0, 0, 200, 50]
  ocr:                       # OCR-specific settings
    pixelate_block_size: 15
    padding: 5
    min_confidence: 20
    entropy_min_length: 8
    entropy_threshold: 3.5
  dom:                       # DOM censor settings
    replacement_style: "background:#000; color:#000"
```

### Censoring and Folder Structure

Each tool produces output in a predictable folder structure. DOM and OCR censoring are mutually exclusive (never combined on the same image).

| Pipeline                        | Folders produced                                                                |
|---------------------------------|---------------------------------------------------------------------------------|
| Capture only                    | `{sys}/`                                                                        |
| Capture + Timestamp             | `{sys}/` + `timestamped/{sys}/`                                                 |
| Capture + DOM                   | `{sys}/` + `dom-censored/{sys}/`                                                |
| Capture + DOM + Timestamp       | `{sys}/` + `dom-censored/{sys}/` + `timestamped/{sys}/` + `timestamped/dom-censored/{sys}/` |
| Capture + OCR                   | `{sys}/` + `censored/{sys}/`                                                    |
| Capture + Timestamp + OCR       | `{sys}/` + `timestamped/{sys}/` + `censored/{sys}/`                             |
| Capture + Manual                | `{sys}/` + `censored/{sys}/`                                                    |

Timestamp mirrors all existing subfolders — if `dom-censored/` or `censored/` exist when timestamp.py runs, it produces `timestamped/dom-censored/` or `timestamped/censored/` respectively.

With **Keep only timestamped images** (the default, `timestamp.py --in-place`) there is no `timestamped/` folder: the images in `{sys}/` and `dom-censored/{sys}/` are replaced by their timestamped version. OCR and manual censoring then read those already-timestamped images and write `censored/{sys}/`; the **Timestamped** source in the Censor tab uses them automatically.

| Pipeline (Keep only timestamped images) | Folders produced                          |
|-----------------------------------------|-------------------------------------------|
| Capture + Timestamp                     | `{sys}/` (timestamped)                    |
| Capture + DOM + Timestamp               | `{sys}/` + `dom-censored/{sys}/` (both timestamped) |
| Capture + Timestamp + OCR or Manual     | `{sys}/` (timestamped) + `censored/{sys}/` |

## GUI

Launch the graphical interface for easier operation:

```bash
python gui.py
# or with a custom config:
python gui.py --config my-config.yaml
```

### Sessions tab

The first tab and starting point for authenticated captures:

- **Import from HAR** — folder path, Browse, Open folder, Import All, and export instructions
- HAR files are auto-imported on launch when enabled; missing source HARs are reconciled with generated session files
- **Session list** with an explicit checkbox, read-only Method and Expiry labels, and the session's expiry time and time left (color-coded). When both a HAR and a Login session exist, radio buttons labelled HAR/Login pick the active one
- Radio buttons select the active source when both HAR and Login & Save sessions exist
- **Check All / Uncheck All** and Advanced-only session clearing actions
- **Check All with Valid Session** ticks exactly the systems whose session is present and not expired (and unticks the rest), ready for **Continue to Capture**
- **Clear Expired Sessions** deletes every expired session file after confirmation, together with the HAR export it was imported from if that HAR is in the HAR import folder (the HAR holds the same expired credentials, and keeping it would re-import an expired session). A HAR is kept if a still-valid session uses it; HAR files outside the import folder are never deleted, and files that can't be deleted are listed in the Log tab
- Expired sessions and their HAR exports are also removed **automatically on launch**, and right after an auto-import brings in an already-expired HAR. Removals are listed in the Log tab
- A session is expired when its detected expiry (Bearer token or login cookie) or configured **Expiry** has passed — see [Session expiry detection](#session-expiry-detection). Sessions with no known expiry are never removed
- **Login & Save Selected** opens interactive authentication only for the checked systems, regardless of their configured method
- **Select all Isolated** / **Select all Interactive** add every system with that Method to the selection (they don't start a login). Put `isolated.png` / `interactive.png` in `assets/` to show an icon on these buttons
- **Continue to Capture** enables only when all checked systems have valid sessions, then copies exactly that checked subset into Capture
- Workflow guidance highlights the next valid action: select systems, log in, continue, or start capture

Method and Expiry are edited under **Configuration → System**, not directly in Sessions.

### Capture tab

- In Basic mode, select systems and individual evidence items, choose an output folder, and start capture
- Systems with valid active sessions are preselected when continuing from Sessions; session checkboxes themselves remain unchecked by default
- Selecting/deselecting evidence auto-toggles the parent system checkbox
- Toggle **Advanced** to show profiles, date folders, timestamps, saved-session behavior, delay, category filters, skip-existing, DOM censoring, browser visibility, and Dry Run
- **Keep only timestamped images** (on by default) replaces each screenshot with its timestamped version instead of adding a `timestamped/` folder. It implies **Timestamp after capture**, which is then ticked and greyed out
- **Active Sessions** shows a compact read-only summary with age and color-coded status
- **Manage Sessions** switches back to the Sessions tab
- **Select with session** selects only systems that have active sessions
- Dry Run or Start Capture; Abort kills the running capture and spawned browsers
- "Show browser" maps to `--headed`; otherwise a capture that required interactive login continues in a fresh headless context after the session is saved
- Disabled systems are hidden from this tab

### Configuration tab

- Browse all systems and evidence in a tree view (sorted by category A-Z)
- **➕ Add evidence…** row at the end of each system's children — click to quickly add evidence to that system
- Edit System settings including session Method and Expiry; saved changes immediately refresh the Sessions tab
- Edit evidence fields including URL, delay, capture mode, viewport, selectors, click confirmation, and expand options
- **Duplicate Evidence** deep-copies an item and generates the next available `-copy` filename
- Add, edit, and duplicate operations reject case-insensitive `file_name` collisions within a system
- Toggle systems as disabled/enabled
- Timestamp settings editor with live preview
- Run Settings: date subfolder, timestamp after capture, keep only timestamped images (`gui.timestamped_only`, default on), save session after login, skip existing files, maximize window, auto-import HAR on launch
- Add new systems (optionally using an existing system as a template)
- Newly added systems with a `login_url` appear in Sessions immediately; public systems remain excluded
- Add new evidence items to any system via the Add Evidence button or per-system ➕
- Delete systems or individual evidence entries
- Unsaved changes warning when switching tabs
- Save Config writes changes to disk and refreshes the Capture tab
- All dialog windows (Add System, Add Evidence, How to Export HAR) open centered over the main window

### Timestamp tab

- Select any evidence folder to apply timestamps (Browse or quick-pick from existing date folders)
- Skip existing timestamped files option
- Follows **Keep only timestamped images**: when on, the originals are replaced; images that are already timestamped are always skipped, so running it twice never adds a second timestamp
- Useful when you didn't enable "Timestamp after capture" during the run
- Runs `timestamp.py` with output streamed to the Log tab

### Censor tab

- Select an evidence date folder (Browse or quick-pick from existing folders)
- **Source radio**: Timestamped / DOM-censored / Raw — pick which subfolder to censor from
- **Skip existing** checkbox — skip images that already have a censored version
- **Dry Run** — preview OCR matches without writing files
- **▶ Censor** — run OCR censoring on the selected folder
- **✎ Manual Censor** — opens image picker → interactive rectangle editor
- **▶ Replay Recipes** — re-apply saved manual censor recipes; switches to Log tab
- **Left pane** — OCR settings (pixelation block size, padding, confidence, entropy) with live pixelation preview; DOM settings (replacement CSS) with live CSS preview
- **Right pane** — Global patterns, global strings, system-specific patterns, system-specific strings
- **Save Changes** — writes all censor settings to `config.yaml` immediately

### Log tab

- Live output from captures, timestamp runs, censor runs, session imports, and config changes
- Per-evidence and total run timing displayed in capture output
- Manual censor editor logs applied/skipped images on close
- Replay Recipes automatically switches to the Log tab with results
- Logs persist across runs (separated by horizontal rules); Clear Log button to reset
- "Continue ↵" button sends Enter to the running subprocess (for confirming login prompts)
- "⛔ Abort" button kills the running capture and all spawned browsers
- **Open Evidence Folder** opens the exact output directory used by the latest capture, including its date subfolder
- Open run_log.json directly

## Configuration

Edit `config.yaml` to define your evidence targets. Each system has a `login_url` and a list of evidence items:

```yaml
systems:
  aws-prod:
    login_url: "https://yourcompany.okta.com/app/amazon_aws/.../sso/saml"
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
| `url`         | Full URL of the page to screenshot (not needed for dynamic or variable URL items) |
| `file_name`   | Filename-safe identifier (becomes `<file_name>.png`)  |
| `description` | What this evidence demonstrates (for audit docs)      |

### Dynamic Evidence (resolved at capture time)

Instead of hardcoding URLs, evidence items can use **dynamic resolution** to find the correct page automatically. Two modes are supported:

#### JQL Search (`dynamic_jql`)

Available only for Jira systems (system name `jira` or starting with `jira-`). Queries Jira's REST API with a JQL search and expands into N evidence items (one per result). Useful for recurring tickets like firewall reviews, access reviews, etc.

```yaml
  jira:
    host: mycompany.atlassian.net
    login_url: https://mycompany.atlassian.net/
    evidence:
    - dynamic_jql: 'labels = "firewall-review" AND labels = "external" ORDER BY created DESC'
      count: 2                                    # capture the 2 most recent matches
      file_name: "external-fw-review-{key}"       # placeholders: {key}, {index}, {summary}
      description: "External firewall review {key}"
      category: Firewall
      capture_mode: fullpage
```

| Field          | Description                                                        |
|----------------|--------------------------------------------------------------------|
| `dynamic_jql`  | JQL query string                                                   |
| `count`        | Number of most recent results to capture (default: 1)              |
| `file_name`    | Pattern with placeholders: `{key}` (ticket key), `{index}` (1-based), `{summary}` |
| `description`  | Pattern with same placeholders                                     |

At resolve time, the bot queries `https://{host}/rest/api/3/search/jql` and replaces the single config entry with N concrete evidence items.

#### Dynamic URL Templates (`dynamic_url`)

For GitLab and other APIs, templates define multi-step resolve chains that extract values from API responses:

```yaml
    - dynamic_url: gitlab_latest_pipeline
      project_id: 42
      project_path: "my-group/my-project"
      file_name: "pipeline-latest"
      description: "Latest pipeline for my-project"
```

Templates are defined in `resolve.py` (DYNAMIC_TEMPLATES dict) and support fields, resolve steps with JSON path extraction, and URL composition. Each template is offered in the GUI only for its own system.

#### Athena Saved Query (`aws-logs` only)

Runs an Athena saved query and captures the results. In Configuration, choose URL type **Athena Saved Query** and enter the query's **Query ID** (the UUID shown in Athena → Saved queries). To capture another saved query, add another evidence with a different Query ID.

```yaml
  aws-logs:
    evidence:
    - dynamic_url: aws_athena_saved_query
      query_id: 00000000-1111-2222-3333-444444444444
      file_name: aws-athena-flowlogs-query
      description: Athena saved query to show deny and allowed flowlogs events
```

At capture time the bot opens the query editor, dismisses the optional **Acknowledge** popup, opens the query from the **Saved queries** tab, waits until **Run** is enabled (proving the query loaded), clicks **Run**, and waits 30 s before the screenshot. The query must be in the `primary` workgroup in `eu-west-1`. A direct saved-query link isn't used because Athena redirects it to an empty editor.

The screenshot is always taken at a fixed 1600 px height, whatever **Capture Mode** says: full-page mode removes the fixed heights Athena's SQL editor and results grid depend on, which leaves both blank.

#### Freshservice New Hire / Termination Tickets (`freshservice` only)

Captures the newest N tickets tagged `new_hire`/`new_joiner` (**New Hire Tickets**) or `termination` (**Termination Tickets**), optionally limited to one requester and workspace with `ticket_filter` on the system (see below). In Configuration, choose the URL type, then set:

| Field        | Meaning                                                                 |
| ------------ | ----------------------------------------------------------------------- |
| `count`      | How many tickets to capture, newest first (1–100, default 3)            |
| `date_range` | `last 6 months` (default), `last 1 year` or `custom`                    |
| `start_date` / `end_date` | Only for `custom`: `DD-MM-YYYY`, both days included        |

```yaml
  freshservice:
    evidence:
    - dynamic_url: freshservice_terminations
      count: 3
      date_range: custom
      start_date: 01-01-2026
      end_date: 30-06-2026
      file_name: freshservice-termination-{id}
      description: Termination ticket {display_id}
```

Each ticket becomes its own capture of `https://<freshservice host>/a/tickets/<id>`. Placeholders for `file_name` / `description`: `{id}` (numeric ID), `{display_id}` (`SR-…` or `INC-…`), `{index}` (1 = newest) and `{subject}`. In `file_name` the values are lower-cased and characters other than letters, digits, `.`, `_` and `-` become `-`. If the file name has neither `{id}` nor `{index}`, `-{id}` is appended so names stay unique. Before each ticket screenshot the bot closes the **Freddy AI** side panel if it is open, so the ticket gets the full width.

To limit New Hire / Termination lists to one requester and workspace, add `ticket_filter` to the Freshservice system (both keys optional; the requester `id` and `name` are as shown in Freshservice's own filter URL):

```yaml
  freshservice:
    login_url: https://yourcompany.freshservice.com/
    ticket_filter:
      workspace_id: '2'
      requester:
        id: 12345678901
        name: 'Onboarding Bot'
```

The list is read after login, from the same request the Freshservice ticket list page makes, so it needs a valid Freshservice session. The host comes from the system's `login_url`. Dates are converted to UTC from your Mac's time zone.

**Ticket Filter** works the same way for any filter: build the filter in Freshservice, copy the URL from the browser and paste it as **Filter URL**, then set **Count**. The tickets are taken in the list's own sort order, and the URL's page size is raised to 100 so it doesn't limit the count.

```yaml
    - dynamic_url: freshservice_filter
      filter_url: https://yourcompany.freshservice.com/a/tickets/view/new?order_by=created_at&order_type=desc&query_hash=...
      count: 3
      file_name: freshservice-ticket-{id}
      description: Freshservice ticket {display_id}
```

#### Static URL with variable

Use this URL type when most of a URL is fixed but one value changes between captures. In Configuration, choose **Static URL with variable**, enter the placeholder name without braces, and enter one value per line. Each value creates a separate capture.

```yaml
- url_template: https://fleet.example.com/hosts/manage?query={QUERY}&page=0&order_key=display_name&order_direction=asc&software_title_id=1234
  url_variable: QUERY
  url_values:
    - LAPTOP-001
    - LAPTOP-002
    - LAPTOP-003
  file_name: fleetdm-av-device-{QUERY}
  description: FleetDM AV status for {QUERY}
```

This produces `fleetdm-av-device-laptop-001.png`, `fleetdm-av-device-laptop-002.png`, and `fleetdm-av-device-laptop-003.png`. Do not include `.png` in `file_name`; the bot adds it automatically. For multiple values, `file_name` must contain the placeholder so captures cannot overwrite each other.

In `file_name`, each value is made file-name safe: lowercased, with spaces and other special characters replaced by `-` (`Daily SAST` → `daily-sast`). Everywhere else the value is used exactly as written.

The placeholder can also be used in `description` and in the interaction fields (`click_selector`, `click_wait_for_selector`, `wait_for_selector`, `type_text`, `type_selector`, `click_all`, `expand_selector`). It does not have to appear in the URL — for example, to capture several rows of the same page by clicking each one:

```yaml
- url_template: https://gitlab.example.com/groups/my-group/-/security/policies?type=SCAN_EXECUTION
  url_variable: POLICY
  url_values:
    - Daily secret detection
    - Daily SAST
  file_name: gitlab-policy-{POLICY}
  description: 'GitLab scan execution policy: {POLICY}'
  click_selector: tbody tr[role="row"][tabindex="0"]:has-text("{POLICY}")
```

This captures `gitlab-policy-daily-secret-detection.png` and `gitlab-policy-daily-sast.png`, each after clicking the table row containing that policy name. The placeholder must be used in at least one field.

Existing `url_date` configurations remain supported as single-value `{date}` templates.

### Optional fields per evidence item

| Field               | Description                                                                 |
|---------------------|-----------------------------------------------------------------------------|
| `control_id`        | Optional compliance control reference (e.g. `"CC6.1"`, `"A.8.15"`). Config-only: not written to `manifest.json` or `run_log.json` |
| `category`          | Evidence category (e.g. `"Encryption"`) — used with `--categories` filter   |
| `capture_mode`      | `"fullpage"`, `"viewport"` (default), or integer for custom height in px. Full-page ignores hidden content that would make the page implausibly tall (e.g. code editors' internal layers) and is capped at 16,000 px, beyond which Chromium crashes |
| `delay`             | Seconds to wait after page load before screenshot (default: 3)             |
| `page_timeout`      | Page load timeout in seconds (default: 60)                                  |
| `wait_for_selector` | CSS selector to wait for before screenshot                                  |
| `viewport`          | Custom viewport as `{width: N, height: N}`                                  |
| `type_text`         | Text to type into a field before capturing (presses Enter, waits for load)  |
| `type_selector`     | CSS selector of the input field for `type_text` (default: `"input"`)       |
| `click_selector`    | CSS selector of a single element to click before capture (e.g. table row)   |
| `click_wait_for_selector` | CSS selector that must become visible after `click_selector`; missing click or confirmation fails this evidence item |
| `click_timeout`     | Seconds to search for the click and confirmation selectors (default: 10)   |
| `click_pause`       | Seconds to wait after `click_selector` click (default: 2)                  |
| `click_all`         | CSS selector to click repeatedly until it disappears (e.g. "Show More")     |
| `click_all_pause`   | Seconds to wait between `click_all` clicks (default: 2)                    |
| `click_steps`       | Ordered list of clicks to perform before capture (see below); runs before `click_selector` and `click_all`. Edited in `config.yaml` only |
| `expand_selector`   | CSS selector of a container to force-expand for fullpage capture            |
| `url_template`      | Static URL; may contain the placeholder named by `url_variable`              |
| `url_variable`      | Placeholder name without braces, for example `QUERY`                         |
| `url_values`        | Non-empty list of values; each value creates a separate capture              |
| `url_date`          | Legacy single value for `{date}` templates; retained for compatibility       |

`click_selector` and `click_wait_for_selector` search both the main document and child frames. A plain `click_selector` remains best-effort for backward compatibility; configure `click_wait_for_selector` when the interaction is required for valid evidence.

#### Click steps (several clicks in order)

Use `click_steps` when a page needs more than one click before the screenshot — for example dismissing a popup and then pressing a button. Steps run in order; each one waits for its element, clicks it, then pauses. (For Athena saved queries, use the [Athena Saved Query](#athena-saved-query-aws-logs-only) URL type instead — it builds these steps for you.)

```yaml
- url: https://example.com/reports
  file_name: report-generated
  description: Report generated after accepting the notice
  click_steps:
  - selector: 'button:has-text("Acknowledge")'   # popup that only sometimes appears
    optional: true
    timeout: 15
  - selector: 'role=tab[name="Reports"]'
    timeout: 30
  - selector: 'role=button[name="Generate" s]'     # exact "Generate" button
    timeout: 30
    wait_for: 'role=table'                         # must appear after the click
    pause: 10
```

Always quote selectors in single quotes in `config.yaml` — they contain characters such as `:` and `"` that YAML would otherwise misread.

| Step field | Description |
|------------|-------------|
| `selector` | Element to click (required). Searched in the page and in iframes |
| `optional` | `true` = skip silently if the element doesn't appear (e.g. a popup that isn't always shown). Default `false`: a missing element fails this evidence |
| `timeout`  | Seconds to wait for the element to appear (default: 10) |
| `pause`    | Seconds to wait after clicking (default: 2) |
| `wait_for` | Optional selector that must appear after the click, otherwise the evidence fails |

**Choosing selectors:** AWS (and other) consoles use generated class names like `awsui_button_vjswe_1gf7k_17` that change between releases — don't use them. Match the button by its visible label instead: `role=button[name="Run" s]` matches only a button labelled exactly "Run" (the `s` makes it exact and case-sensitive, so "Run again" is not matched), while `button:has-text("Acknowledge")` matches a button containing that text.

### Optional fields per system

| Field           | Description                                                              |
|-----------------|--------------------------------------------------------------------------|
| `host`          | Hostname for API calls (used by dynamic URL/JQL resolution)              |
| `login_url`     | SSO login URL. Set to `null` or omit for public sites (no login needed)  |
| `login_hint`    | Text shown in a browser badge during Login & Save (e.g. `"Select the read-only role"`) |
| `viewport`      | Custom viewport as `{width: N, height: N}` for all evidence in this system (default: 1920×1080) |
| `max_tabs`      | Max concurrent browser tabs for this system (default: 3)                 |
| `delay`         | Default delay for all evidence in this system (overridden per-evidence)  |
| `page_timeout`  | Default page timeout for this system (overridden per-evidence)           |
| `session_file`  | Path to saved session state JSON (`.har.json` or `.login.json`)          |
| `session_hint`  | Session method: `interactive` (Interactive), `isolated` (Interactive – Isolated), `har`, `public`, or omit for any. The older values `entra` and `login` are still accepted and read as `interactive` and `isolated`. Saving `public` in the GUI clears login/session settings |
| `session_expiry_minutes` | Fixed session lifetime in minutes (e.g. `30`, `480`, `1440`). Caps the detected expiry (the earlier wins); use it when a site ends sessions sooner than its cookie says, or when nothing can be detected |
| `session_expiry_cookie` | Name of the login cookie whose expiry equals the session lifetime, for systems not detected automatically |
| `bearer_local_storage` | Optional `{origin, token_key, expiry_key}` mapping for Bearer-authenticated SPAs whose client-side route guard reads localStorage. `origin` must be exact |
| `disabled`      | Set to `true` to exclude from captures (still visible in Configuration tab) |
| `capture_first` | Set to `true` for systems with short sessions (e.g. Okta admin): they are captured on their own before all other systems. GUI: **Capture first** in the system settings |
| `ticket_filter` | Freshservice only: optional `{workspace_id, requester: {id, name}}` added to the New Hire / Termination ticket lists |
| `retries`       | Number of retries for failed evidence captures (default: 2)              |

> **Priority:** evidence-level > system-level > CLI default

Evidence `file_name` values must be unique within each system, case-insensitively. Configuration validation fails before capture when duplicates are present.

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
  --force-login            Ignore existing sessions and force headed login
  --headed                 Keep browser windows visible even when sessions exist
  --import-cookies SYSTEM FILE
                           Import a HAR or Firefox cookie file (repeatable)
  --no-overwrite           Skip evidence items whose screenshot already exists
  --censor                 Enable DOM censoring during capture
  --proxy HOST:PORT        Route browser traffic through an HTTP proxy
  --dry-run                Print plan without launching a browser
```

Exit codes: `0` all evidence captured, `2` the run finished but some evidence failed (the rest is saved, and the GUI still timestamps it), `1` setup error or nothing captured.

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

> **Tip:** Session tick boxes on the Sessions tab only choose which systems to log in or capture; unticking never disables a saved session. To make a system log in again instead of using its saved session, clear it (**Clear Selected Sessions**) or delete its file in `sessions/`.

## Timestamp Options

```
python timestamp.py EVIDENCE_DIR [OPTIONS]

Options:
  --position          top-left, top-right, bottom-left, bottom-right (default: bottom-right)
  --opacity           Background opacity 0-255 (default: 200)
  --font-size         Font size in pixels (default: 28)
  --output DIR        Custom output directory (default: <evidence_dir>/timestamped)
  --no-overwrite      Skip images that already have a timestamped version
  --in-place          Replace the originals with the timestamped version (no timestamped/ folder);
                      already-timestamped images are skipped. Can't be combined with --output
```

Every timestamped PNG carries a `compliance-bot-timestamp` text chunk with the capture time; `--in-place` uses it to avoid stamping an image twice.

## Censor Options

```
python censor.py [EVIDENCE_DIR] [OPTIONS]

Options:
  EVIDENCE_DIR        Evidence date folder (e.g. evidence/2026-04-20)
  --folder DIR        Process all PNGs in a folder (no manifest needed)
  --source SUBFOLDER  Source subfolder within evidence dir (default: timestamped;
                      uses the date folder itself when there is no timestamped/ folder)
  --output DIR        Custom output directory (default: <evidence_dir>/censored)
  --skip-existing     Skip images that already have a censored version
  --dry-run           Preview matches without writing files
  --config FILE       Path to config.yaml (default: config.yaml)
```

## Manual Censor Options

```
python censor_manual.py edit EVIDENCE_DIR [OPTIONS]
python censor_manual.py replay EVIDENCE_DIR [OPTIONS]

Subcommands:
  edit                Open the interactive rectangle editor
  replay              Re-apply saved recipes (no GUI)

Options:
  EVIDENCE_DIR        Evidence date folder (e.g. evidence/2026-04-20)
  --source SUBFOLDER  Source subfolder (default: timestamped; uses the date folder
                      itself when there is no timestamped/ folder)
  --output DIR        Custom output directory (replay only; default: <evidence_dir>/censored)
```

## Output Structure

```
evidence/
  2026-04-09/                  # date folder (toggleable in Run Settings)
    aws-prod/                  # raw screenshots
      inspector-activated.png
      guardduty-findings.png
    gitlab/
      cicd-settings.png
    dom-censored/              # created by capture.py --censor
      aws-prod/
        inspector-activated.png
    timestamped/               # created by timestamp.py (not with Keep only timestamped images)
      aws-prod/
        inspector-activated.png
      gitlab/
        cicd-settings.png
      dom-censored/            # timestamped DOM-censored copies
        aws-prod/
          inspector-activated.png
    censored/                  # created by censor.py or censor_manual.py
      aws-prod/
        inspector-activated.png
    manifest.json              # metadata for successful captures
    run_log.json               # full log with successes, failures, errors
    run_log-HHMMSS.json        # earlier runs of the same day (login-only runs don't write a log)
  censor-manual.yaml           # manual censor recipes (project root)
```

With **Keep only timestamped images** (default), there is no `timestamped/` folder: `aws-prod/`, `gitlab/` and `dom-censored/` contain the timestamped screenshots directly.

## Workflow

> **For the fastest experience**, see [Recommended Workflow](#recommended-workflow) above — import sessions first, then capture headless.

For a first-time run without sessions:

1. **Configure** — edit `config.yaml` to add/remove evidence targets (or use the Configuration tab)
2. **Capture** — run `capture.py` or click Start Capture; headed browsers open for systems needing login
3. **Login** — complete SSO in each browser window, then press Enter / Continue ↵
4. **Walk away** — the bot captures all evidence unattended across all systems in parallel
5. **Review** — check the output folder and `run_log.json` for any failures
6. **Timestamp** — run `timestamp.py` or use the Timestamp tab to add per-evidence capture timestamps
7. **Censor** — optionally run OCR or manual censoring on the timestamped screenshots
8. **Deliver** — hand the evidence folder (or censored subfolder) to the auditor

With "Save session after login" enabled, step 2-3 only happens once — subsequent runs skip straight to headless capture.

## Overwrite Behaviour

- **Same-day re-run**: existing screenshots are overwritten (you want fresh captures)
- **`--no-overwrite`**: skips evidence items whose file already exists (useful for resuming an interrupted run)
- **Timestamp `--no-overwrite`**: skips images that already have a timestamped copy
- **Timestamp `--in-place`** (Keep only timestamped images): replaces each original with its timestamped version; images already timestamped are skipped. The image is written to a temporary file and renamed, so an interrupted run never leaves a broken screenshot
- **Never deletes** folders or files it didn't create — the one exception is expired-session cleanup, which removes expired session files and their HAR exports **only from the HAR import folder** (`har_imports/`), never HAR files imported from elsewhere
- **GUI**: "Skip existing files" checkbox in Run Settings (persists in config.yaml)

## Date Folder Toggle

In the GUI Run Settings, toggle "Date subfolder" on/off. Or in `capture.py`, set `USE_DATE_FOLDER = False`:

```python
USE_DATE_FOLDER = False  # evidence/aws/... instead of evidence/2026-04-09/aws/...
```

## macOS-Specific Features

The tool is cross-platform Python, but includes several macOS-specific enhancements:

- **Screen lock prevention** — automatically runs `caffeinate -di` during captures to prevent display and idle sleep. Killed when the capture finishes or is aborted. On other platforms this is a no-op.
- **Browser hiding** — after login, headed browsers are sent to the background using `osascript` so they don't steal focus during capture.
- **HAR folder** — **Open folder** button uses `open` (macOS Finder). On other platforms, use your file manager to navigate to the `har_imports/` folder.
- **Dock launcher** — `setup.sh` creates a macOS app bundle that starts the GUI without a terminal. Other platforms run `python gui.py`.
- **Headless mode** — works identically on all platforms. Systems with sessions or no login always run headless (invisible), regardless of OS.
