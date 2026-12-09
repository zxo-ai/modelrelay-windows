# ZXO ModelRelay

English · [简体中文](README.zh-CN.md)

ModelRelay is a Windows task router for the AI agents on your computer. It weighs each model's strengths, how soon its quota resets and how reliably it has worked on this computer, sends the task to the best fit, and hands it to the next agent if that one fails. Enter a prompt to see the recommendation, its score breakdown and the backups before you send it.

![New task in ModelRelay for Windows](docs/workspace.png)

## Install

Download `ModelRelay-1.3.0-Windows-x64.msi` from [GitHub Releases](https://github.com/zxo-ai/modelrelay-windows/releases/latest). Run the installer, then open **ZXO ModelRelay** from the desktop or Start menu. It installs for the current user on Windows 10 or 11 x64 and includes Python and Tk. You can uninstall it from Windows Settings.

The interface opens in English on first launch. Use the language control at the bottom of the sidebar to switch between **English** and **简体中文**. ModelRelay remembers your choice and keeps existing quota and routing preferences.

The release includes a SHA-256 checksum. The MSI is unsigned. The bundled Python executables retain their Python Software Foundation signatures.

```powershell
Get-FileHash .\ModelRelay-1.3.0-Windows-x64.msi -Algorithm SHA256
```

## Use the router

1. Open **New task** and start typing. The composer has keyboard focus. As you type, it shows the recommended model, the reason, a score breakdown and the agents that take over if it fails. **Routing options** lets you choose a task type, a specific endpoint and the execute-mode folder, and set whether to recommend only agents that run here, hand off on failure and keep history on this computer.
2. The **Ask mode / Execute mode** switch below the prompt sets how agents work. In ask mode an agent answers read-only from an empty temporary folder. In execute mode it can change files and run commands in the project folder you chose, without asking for each step. Execute mode is off each time the app starts, and a whole drive or your home folder cannot be chosen.
3. Click **Send** or press **Ctrl+Enter**. The task shows the selected model and its routing reason while a supported CLI runs, then displays the response. You can cancel an active task. If the agent fails (quota exhausted, a denied tool, a timeout and so on), ModelRelay hands the task to the next agent from a different CLI, up to three in total, and lists the hand-offs under the result. In execute mode the next agent is told that the folder may already contain partial changes. A task sent to an endpoint you picked yourself is not handed off. For desktop and web endpoints, choose **Copy & open**, then paste and send the task in that tool.
4. Select an item under **Recent tasks** to read the original prompt, model, reason and response. **New task** brings you back to the composer.
5. Open **Quotas** to inspect sources, usage windows and reset times. When a provider has no verified balance, you can record a percentage with an expiry time or edit the strengths of that endpoint.

Changing the interface language preserves the original prompt and model response.

If an Antigravity task pauses for input or a tool needs approval, choose **Resume Antigravity session** in the result or session history. It opens the same conversation in an interactive terminal where you can review the request.

### Quota sources

| Endpoint | What ModelRelay reads |
| --- | --- |
| Codex CLI | Rate-limit windows returned by the local app server for the active account. |
| Claude Code | The local `/usage` report and, when needed, `/model` to identify the applicable model-specific window. |
| Google Antigravity CLI | `agy usage --json` and the local model catalog. Models in the same provider group share a quota. |
| Grok CLI | Subscription usage from the local Grok ACP interface. Additional credits are listed separately when available. |
| Gemini desktop | Supported usage windows shown on the open official usage page, read through Windows accessibility. |
| Hermes | Usage fields reported by the configured provider through `hermes usage --json`. |
| Other desktop, CLI and web endpoints | Local availability. A missing percentage is shown as unknown. |

A current official reading takes precedence over a manual entry. An endpoint with a verified zero balance stays out of recommendations while that reading is valid. Expired percentages become unknown.

### How routing scores an endpoint

| Part | Rule |
| --- | --- |
| Fit | A 0–100 task fit from the model family's default profile (Claude Opus/Sonnet, Codex, Gemini, Grok, Hermes and others), counted at half. Profiles are starting estimates; strengths you save on the Quotas page take precedence. |
| Quota left | One fifth of the remaining percentage. Below 10% it subtracts 20 to keep the endpoint in reserve. An unknown quota counts 6. |
| Resets soon | Up to 10 points when plenty remains shortly before a reset, so quota that would expire is used before a scarce weekly allowance. |
| Runs here | 10 points for a CLI that runs inside ModelRelay. By default only these are recommended; desktop and web handoffs are suggested when none is available. |
| Success and speed | Successes, failures (older results count less) and average duration recorded on this computer, after at least two runs: up to ±15, plus ±3 when an agent is usually fast or slow. A failure in the last five minutes subtracts 90. |

Quota details for supported services include links to the provider's usage page or help for the signed-in account. [Claude usage](https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work) · [GitHub Copilot usage](https://docs.github.com/en/copilot/how-tos/manage-and-track-spending/monitor-ai-usage) · [ChatGPT and Codex usage](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits)

### Local data

ModelRelay uses each tool's existing sign-in. Running a task sends the prompt to the selected service. A manual handoff updates the Windows clipboard. Quota refreshes can contact the corresponding account service. ModelRelay saves the interface language, manual quotas, domain preferences, routing options, the execute-mode folder and each endpoint's success and failure counts and average duration in `%LOCALAPPDATA%\ZXO\ModelRelay\preferences.json`; it records no task text there. With **Keep task history on this computer** on (the default), the last 200 prompts, responses and hand-offs are saved in `history.json` in the same folder. You can clear them on the Recent tasks page, and turning the option off deletes the file. Provider tools may retain sessions according to their own settings.

## Run and build from source

On Windows x64, use CPython 3.12 or newer with Tk. From the repository root run:

```powershell
py src\__main__.py
```

Run the tests and build the offline installer:

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
$env:MODELRELAY_GUI_TEST = '1'
py -m unittest discover -s tests -v
py tools\package.py
```

The GUI tests open temporary native windows. The build downloads pinned Python distributions from python.org, verifies their SHA-256 hashes and writes an MSI and its checksum to `artifacts\`. CPython and Tcl/Tk retain their accompanying licenses.
