# Trace

[![Windows tests](https://github.com/imbdy/Trace/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/imbdy/Trace/actions/workflows/test.yml)
[Download a release](https://github.com/imbdy/Trace/releases) · [Run from source](#run-from-source) · [API reference](docs/API_CONTRACT.md)

Trace is a desktop debugging companion. Give it a project and a question. It checks the locations cited by your model against the files on disk, shows you the relevant lines and lets you review a proposed change before writing it.

<p align="center">
  <img src="docs/images/results-tour.gif" width="632" alt="Trace opens from the compact bar, investigates an expired cart and reports two verified locations">
</p>

## Your first investigation

1. Open the gear menu and choose **Ollama** or an **OpenAI-compatible API**. Enter the base URL if required and add your key if the service needs one. Choose **Load models** or type the model identifier. **Test connection** makes a short request. **Save connection** stores the configuration separately.
2. Click the face to open the workspace. Select **Choose project** and point Trace at the folder you want it to inspect.
3. Choose a mode, describe the issue and press **Enter**. Add a line with **Shift+Enter**. Screen capture is off by default. Turn it on only for a request that needs visual context.
4. Follow the live investigation stages or fold the panel while Trace works. The report opens when the investigation finishes. Use **Cancel** to request a stop and wait for the backend to confirm it.

| Mode | Example request | What to expect |
| --- | --- | --- |
| Debug | Why does checkout fail when a cart expires? | A diagnosis, supporting locations and a proposed change where possible |
| Explain | How does this route refresh a session? | A walkthrough of the code path |
| Review | Check the upload handler for edge cases. | Findings with severity and supporting evidence |

Use the **quick question** field for an explanation or a follow-up on the last investigation. For a conversation without project inspection or diagnostics, open **Chat** instead.

## Reading a report

**Answer** shows the conclusion, confidence and links to the cited lines. A verified location means the path and line range were checked against the source. The diagnosis still needs your judgment.

![Example answer for an expired shopping cart with two source locations and a suggested guard](docs/images/results-answer.png)

**Code & Diff** shows the proposed patch and source excerpts. **Preview** checks whether the patch still fits the current files without writing. **Apply fix** rechecks the affected files and keeps `.trace-bak` backups. An unverified patch is available for review only. Run your project's tests after any edit.

**Evidence** shows the basis for the model's confidence, warnings, missing information and report details when available.

<table>
  <tr>
    <td width="50%"><a href="docs/images/results-diff.png"><img src="docs/images/results-diff.png" alt="A two-line change in the dark Code and Diff view"></a></td>
    <td width="50%"><a href="docs/images/results-evidence.png"><img src="docs/images/results-evidence.png" alt="Evidence and confidence for the checkout example"></a></td>
  </tr>
</table>

The walkthrough and screenshots use sample data. The desktop app follows the system theme and reduced motion preference. Use the sun or moon in the report to change the theme.

- Ask a follow-up at the bottom of a report to start a linked investigation with fresh file checks.
- Search history to reopen a saved investigation. Removing a report leaves project files and backups intact.
- **Save report** exports a Markdown file. Check the contents before sharing code, paths or logs.
- Drag the face or header to move the companion. **Hide to tray** keeps it available. Choose **Quit** from the tray to exit.

### Desktop shortcuts

| Where | Keys | Action |
| --- | --- | --- |
| Companion | `Ctrl+H` | Open results and history |
| Companion | `Ctrl+,` | Open model connection |
| Companion | `Ctrl+0` | Return the companion to its default position |
| Companion | `Esc` | Go back or fold the panel |
| Report | `Ctrl+1`, `Ctrl+2`, `Ctrl+3` | Open Answer, Code & Diff or Evidence |
| Report | `Ctrl+K`, `Ctrl+B` | Search history or toggle the sidebar |
| Report | `Ctrl+N` | Start a new investigation |
| Report | `Ctrl+S` | Save the report as Markdown |

## Installation

Windows installers on [GitHub Releases](https://github.com/imbdy/Trace/releases) include a Python backend. These instructions and screenshots describe the current `main` branch. An older installer may have a different interface.

Trace needs access to a model. For local inference, start [Ollama](https://ollama.com), choose an installed local model and test the connection. The default identifier, `gemma4:31b-cloud`, uses a cloud service even when you connect through a local Ollama server.

## Run from source

Use Python 3.10 or newer and Node.js 22. From PowerShell on Windows, run the following commands.

```powershell
git clone https://github.com/imbdy/Trace.git
cd Trace
python -m venv .venv
$env:TRACE_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $env:TRACE_PYTHON -m pip install -e ".[screenshots,dev]"
cd electron
npm ci
npm run build
npm start
```

Electron starts and supervises the Python backend. To open a particular project, use `npm start -- --project-dir "C:\path\to\project"`. Rebuild after editing TypeScript or renderer assets.

For the lightweight Tk companion, run `.\.venv\Scripts\python.exe main.py` from the repository root. It supports project selection, Debug, Explain, Review and a separate report window. The full chat, model settings, history sidebar and Markdown export are in Electron.

To serve only the API, run `.\.venv\Scripts\python.exe main.py --backend-only`. The default base URL is `http://127.0.0.1:3777/api/v1`.

## Data and file changes

- The backend listens on loopback. The selected model provider may receive your prompt, source excerpts, diagnostics and an optional screenshot. Review your provider's data handling and pricing before sending private material.
- Project inspection uses bounded reads and skips common dependency and build directories. Trace redacts common token patterns. Review sensitive inputs yourself, especially screenshots.
- The Electron companion resets the screenshot and **Fix it for me** switches after starting a request. Automatic edits are available in Debug. Leave the switch off to review the patch first or set `TRACE_ALLOW_FILE_EDITS=0` to disable writes.
- Local history can contain source excerpts and paths. Set `TRACE_HISTORY=0` to disable the journal. Backups remain on disk until removed. The `POST /api/v1/cleanup-backups` endpoint previews removal by default.
- Trace prefers `TRACE_EDITOR` or a recognized editor for opening files at a line. The operating system's default handler may open just the file.

## Configuration

The gear menu configures the desktop provider. For source runs, the backend and CI, these environment variables are available.

| Variable | Default | Purpose |
|---|---|---|
| `TRACE_PROVIDER` | `ollama` | `ollama` or `openai-compatible` |
| `TRACE_MODEL` | `gemma4:31b-cloud` | Model identifier |
| `OLLAMA_HOST` | `http://127.0.0.1:11434` | Ollama endpoint |
| `OLLAMA_API_KEY` | unset | Ollama bearer token |
| `TRACE_API_BASE` | unset | OpenAI-compatible API base URL |
| `TRACE_BIND_HOST` | `127.0.0.1` | Loopback bind address |
| `TRACE_BIND_PORT` | `3777` | Backend port |
| `TRACE_CONNECT_TIMEOUT_S` | `5` | Connection timeout |
| `TRACE_READ_TIMEOUT_S` | `120` | Model response timeout |
| `TRACE_ALLOW_FILE_EDITS` | `1` | Set `0` to disable writes |
| `TRACE_ALLOW_TESTS` | `0` | Set `1` to allow the supported test runner |
| `TRACE_HISTORY` | `1` | Set `0` to disable the investigation journal |
| `TRACE_HISTORY_MAX` | `500` | Maximum journal entries |
| `TRACE_HISTORY_DIR` | platform default | Report journal location |
| `TRACE_FEATURE_<NAME>` | `0` | Opt-in experimental flag (e.g. `TRACE_FEATURE_DETAILED_HEALTH=1`) |
| `TRACE_PYTHON` | `python` | Python executable used by Electron |
| `TRACE_EDITOR` | unset | Editor command template for open-at-line, e.g. `code --goto {path}:{line}` |

Boolean switches are enabled only by `1`, `true`, `yes`, or `on`. Any other value when the variable is set (including an empty string or a typo) disables the switch; leaving it unset keeps the default shown above.

Useful Electron flags are `--project-dir DIR`, `--backend-port N`,
`--user-data-dir DIR`, and `--smoke`.

## Development checks

From the repository root after the setup above, run the same checks used by the Windows workflow.

```powershell
$env:TRACE_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $env:TRACE_PYTHON -m pytest -q
cd electron
npm test
npm run build
npm run test:desktop
```

The desktop smoke test launches Electron with a temporary profile and sample project. It exercises the preload bridge, Python backend, streamed progress, source verification, companion state and report window. A local fixture supplies model responses, so the test needs no provider account or API key.

To build a Windows installer, run these commands in `electron` with the same virtual environment.

```powershell
$env:PYTHON = $env:TRACE_PYTHON
& $env:PYTHON -m pip install pyinstaller
npm run build:backend
npm run dist:win
```

For implementation details, see the [architecture](docs/ARCHITECTURE.md), [API contract](docs/API_CONTRACT.md), [release notes](RELEASE_NOTES.md) and [changelog](CHANGELOG.md).
