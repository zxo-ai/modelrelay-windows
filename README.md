# ZXO ModelRelay

English · [简体中文](README.zh-CN.md)

ModelRelay is a Windows desktop app that helps you choose which AI tool to use for a task. Enter a prompt to see the recommended model, its available quota and the reason for the recommendation. You decide when to send the task.

## Install

Download `ModelRelay-1.1.1-Windows-x64.msi` from [GitHub Releases](https://github.com/zxo-ai/modelrelay-windows/releases/latest). Run the installer, then open **ZXO ModelRelay** from the desktop or Start menu. It installs for the current user on Windows 10 or 11 x64 and includes Python and Tk. You can uninstall it from Windows Settings.

The interface opens in English. Click **简体中文** next to **Refresh** in the upper right to switch to Chinese. Click **English** there to switch back. ModelRelay remembers your choice on the next launch and keeps existing quota and routing preferences.

The release includes a SHA-256 checksum. The MSI is unsigned. The bundled Python executables retain their Python Software Foundation signatures.

```powershell
Get-FileHash .\ModelRelay-1.1.1-Windows-x64.msi -Algorithm SHA256
```

## Use the router

1. Enter a task. Let ModelRelay detect the task type, or select a domain such as coding, reasoning, writing, research or long documents.
2. Review the recommended model and quota. You can also pick an available endpoint yourself.
3. For supported CLIs, run the task to see its response in the app. You can cancel an active task. For desktop and web endpoints, ModelRelay copies the prompt and opens the selected tool so you can paste it and send it there.
4. Open the quota view to inspect the source, observation time, usage windows and reset times. When a provider has no verified balance, you can record a percentage with an expiry time or edit the task domains for that endpoint.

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
