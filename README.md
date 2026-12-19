# AI Manager + Widget

[**Download the Windows installer (x64)**](https://github.com/RinorAgaj/ai-manager-widget/releases/latest/download/AI-Manager-Widget-Setup.exe) · [Release notes](https://github.com/RinorAgaj/ai-manager-widget/releases/latest) · [SHA-256 checksum](https://github.com/RinorAgaj/ai-manager-widget/releases/latest/download/AI-Manager-Widget-Setup.exe.sha256)

If you switch between coding agents, it's easy to lose track of which terminal has the conversation you need. AI Manager lets you find a recent session, pick up where you left off, or queue a follow-up for later. It works with Codex, Claude Code, Gemini CLI, Antigravity CLI and custom commands. Features vary by tool.

![Floating widget with Keep Active, editor, terminal, notes, queue and notification shortcuts](docs/screenshots/widget.png)

Double-click the widget to open the manager. You can also open your project in VS Code, start a terminal or jot down a note without leaving your current window.

## Install on Windows

1. Download **AI-Manager-Widget-Setup.exe** above. The installer is unsigned, so Windows may show a publisher warning. To verify the file, compare the output of `Get-FileHash .\AI-Manager-Widget-Setup.exe` in PowerShell with the linked checksum.
2. Run setup from your regular Windows account. It downloads about 97 MB from Python.org and PyPI and checks every download. You don't need to install Python yourself.
3. Open **AI Manager + Widget** from the Start menu. Choose the tools you use or select **Start offline** to try notes and local automations. Sign in through each tool's own login screen.
4. Add your project folder, then open **Agent Control** to start a session. Closing the main window keeps the widget and scheduler running. To quit, use the tray menu.

<details>
<summary>See Quick Notes with a sample Markdown file</summary>

<img src="docs/screenshots/quick_notes.png" width="480" alt="Quick Notes showing a Markdown checklist and a code block">

</details>

## Run from source

On Windows x64 with Python 3.12 installed, open PowerShell in the repository folder and run the following commands.

~~~powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python main.py
~~~

## Configure your tools

1. Pick tools or select **Start offline**. Browse for an executable if a tool isn't detected. Install or repair selected tools only after reviewing the package and source. WinGet verifies installer hashes. Gemini CLI uses npm's official registry and integrity checks with install scripts disabled. New tools may require reopening the app to refresh PATH.
2. Use **Sign in** to open the provider's own flow. Complete it there. Native Google clients show their own sign-in and status. A tool version check does not establish identity, a successful launch does not establish delivery, and connection checks send no prompts.
3. Add a local project. Optionally sign in with GitHub CLI, check the displayed identity, browse accessible repositories and confirm a clone into a new folder. No pushes or Git identity changes are performed. A cancelled clone can leave a hidden partial folder next to the destination.
4. Choose defaults and review. **Agent Control** lets you select a project and agent, validate the command, choose **Run now** or a future time and confirm. A prompt can consume allowance. Use **Settings → Open setup** to change choices. Applying settings restarts the app. Cancelling discards staged preferences. Tool installs, logins and clones are separate, immediate actions.

One account is created for each selected tool. **Advanced** supports additional Codex homes and custom commands. Each Codex home needs its own native login. One Claude profile and one account per Google client are active at a time. Google clients use their own native profile. Never put passwords, cookies or API keys in settings, prompts or arguments. Use a trusted executable. Avoid launching in a project you do not trust.

### Tool support

| Tool | Discover | Resume | Live queue | Fork | Usage and reset | Replies | Primer |
|---|---|---|---|---|---|---|---|
| OpenAI Codex | Local history | UUID | CLI queue, terminal Enter | Yes | App-server metadata | Yes | Yes |
| Claude Code | Local history | UUID | Verified terminal | Yes | Optional passive bridge | Yes | Yes |
| Google Gemini CLI | List from Agent Control | UUID if advertised | No | No | No | No | No |
| Google Antigravity CLI | Last cached session per configured folder | UUID | No | No | No | No | No |
| Custom executable | No | No | No | No | No | No | No |

All support launching and scheduling a new process. Google is [transitioning Gemini CLI](https://geminicli.com/) to [Antigravity CLI](https://antigravity.google/docs/overview/?tab=cli). Keep them separate. Older Gemini versions support indices only. Use the native session picker in that case. Antigravity uses the [last conversation cache and --conversation](https://antigravity.google/docs/cli/commands/resume/). Check current [Codex](https://developers.openai.com/codex/cli/reference/), [Claude](https://code.claude.com/docs/en/cli-reference), [GitHub login](https://cli.github.com/manual/gh_auth_login) and [clone](https://cli.github.com/manual/gh_repo_clone) documentation if commands change.

For a custom command, select a local agent executable, for example a hypothetical C:\Tools\ExampleAgent.exe. Enter one argument per line. No extra quoting is needed for spaces. An example argument list follows.

~~~text
--directory
{project}
--model
{model}
--prompt
{prompt}
~~~

The four supported substitutions are {project}, {model}, {effort} and {prompt}. Each argument stays a single argument, including Unicode, spaces and line breaks. The app does not load project-provided agent definitions. Use the permission, model and effort fields for native tools. Agent presets and settings are local plaintext. Job payloads are Windows DPAPI protected. Native processes necessarily receive their own command lines. Do not store secrets in notes, presets or logs.

### Daily use

* Double-click the widget or use the tray to open AI Manager + Widget. Right-click to choose desktop or always-on-top mode, lock or recover the position. The widget includes project actions, Quick Notes, Session Queue, the bell and a Keep Active switch. Closing the window keeps the tray and scheduler running.
* Session Queue lists open and recent sessions. Search, preview, save a message, select multiple targets, delay or choose a reset time. **Only press Enter** submits text already typed in a verified open terminal. No action targets the focused window. Closed sessions can wait for approval or resume with a prompt. Late or changed targets require review. Check job history before retrying an uncertain result.
* Continue at reset uses the recorded limit plus a configurable delay of at least two minutes. Claude usage is only as recent as its latest status-line observation. Install or remove the optional bridge in Settings. It requires Git Bash and jq. Codex refreshes metadata without sending a model turn. Window Primer sends a real request after confirmation.
* Sessions supports native resume and fork, filtering, IDs and paths. Only Codex homes support compatible copying, goal handling, index repair and backup restore. Close active writers first. Never convert a native session across providers.
* Automations includes timed and unlimited Keep Active, pause and resume, Prevent Sleep with a display option, system actions and cancellable power timers. The scheduler must be running and Windows awake. Check for active work before power actions.
* Notes stores text and Markdown in the app data folder unless you choose another location. First-level folders form groups. Use preview, search, drag-in import, archive and trash. Resolve conflicts before exiting. Quick Notes shares the same editor. Changing the root leaves the previous files where they were.

## Storage and recovery

Application files live in %LOCALAPPDATA%\Programs\AIManagerPublic and user data in %LOCALAPPDATA%\AIManagerPublic. Qt preferences use HKCU\Software\AIManagerPublic. Startup is an optional per-user Run value. No preferences or secrets are migrated from other software. If a shortcut name is occupied, look inside the AI Manager + Widget folder. For missing tools, run diagnostics in Settings, recheck versions and browse or reinstall from the official vendor. Sign in again if a native session expired. Local features work offline.

To repair or upgrade, exit from the tray and rerun setup. Before uninstalling, remove the optional Claude bridge from Settings and exit. Use Windows Installed apps. The uninstaller leaves data, projects and separately installed tools intact. Back up data before manually removing it.

## Build and verify

On Windows x64 with Python 3.12.7, run in PowerShell.

~~~powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\python -m pyflakes core ui tests tools main.py
.\.venv\Scripts\python tools\package.py
~~~

The packaging script verifies NSIS and the runtime archives against pinned SHA-256 digests. It uses the archive file lists to generate uninstall instructions. The installer and its checksum appear in `release/`. The runtime archives stay out of the installer. See [NOTICE.md](NOTICE.md) and [the download manifest](installer/runtime.lock).

For a local PyInstaller build, run `.\.venv\Scripts\python build.py`. That separate build bundles third-party libraries and needs a separate distribution review.

## License

[GPL-3.0-only](LICENSE). See [third-party notices](NOTICE.md).
