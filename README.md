# ZXO ModelRelay

English · [简体中文](README.zh-CN.md)

ModelRelay is a Windows desktop app that helps you choose which AI tool to use for a task. Enter a prompt to see the recommended model, its available quota and the reason for the recommendation. You decide when to send the task.

![New task in ModelRelay for Windows](docs/workspace.png)

## Install

Download `ModelRelay-1.2.0-Windows-x64.msi` from [GitHub Releases](https://github.com/zxo-ai/modelrelay-windows/releases/latest). Run the installer, then open **ZXO ModelRelay** from the desktop or Start menu. It installs for the current user on Windows 10 or 11 x64 and includes Python and Tk. You can uninstall it from Windows Settings.

The interface opens in English on first launch. Use the language control at the bottom of the sidebar to switch between **English** and **简体中文**. ModelRelay remembers your choice and keeps existing quota and routing preferences.

The release includes a SHA-256 checksum. The MSI is unsigned. The bundled Python executables retain their Python Software Foundation signatures.

```powershell
Get-FileHash .\ModelRelay-1.2.0-Windows-x64.msi -Algorithm SHA256
```

## Use the router

1. Open **New task** and start typing. The composer has keyboard focus. As you type, it shows the recommended model and the reason. **Routing options** lets you choose a task type or a specific endpoint.
2. Click **Send** or press **Ctrl+Enter**. The task shows the selected model and its routing reason while a supported CLI runs, then displays the response. You can cancel an active task. For desktop and web endpoints, choose **Copy & open**, then paste and send the task in that tool.
3. Select an item under **Recent tasks** to read the original prompt, model, reason and response. **New task** brings you back to the composer.
4. Open **Quotas** to inspect sources, usage windows and reset times. When a provider has no verified balance, you can record a percentage with an expiry time or edit the strengths of that endpoint.

The task history belongs to the current window. Changing the interface language preserves the original prompt and model response.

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

A current official reading takes precedence over a manual entry. An endpoint with a verified zero balance stays out of recommendations while that reading is valid. Expired percentages become unknown. A recent failed call temporarily lowers the endpoint's rank. To send the task again, select an endpoint and run it.

Quota details for supported services include links to the provider's usage page or help for the signed-in account. [Claude usage](https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work) · [GitHub Copilot usage](https://docs.github.com/en/copilot/how-tos/manage-and-track-spending/monitor-ai-usage) · [ChatGPT and Codex usage](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits)

### Local data

ModelRelay uses each tool's existing sign-in. Running a task sends the prompt to the selected service. A manual handoff updates the Windows clipboard. Quota refreshes can contact the corresponding account service. ModelRelay saves the interface language, manual quotas and domain preferences in `%LOCALAPPDATA%\ZXO\ModelRelay\preferences.json`. It keeps prompts and responses in the current window's memory. Provider tools may retain sessions according to their own settings.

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
