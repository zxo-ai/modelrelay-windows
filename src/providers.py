"""Discover and dispatch to local Windows AI clients. No credential files are read."""

from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import http.client
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass

from models import Endpoint


CODE = ("编程", "推理")
TEXT = ("写作", "长文档", "推理")
RESEARCH = ("研究", "长文档")
GENERAL = ("通用",)
ANTIGRAVITY = ("编程", "研究")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_LOCK = threading.Lock()
_CATALOG_LOCK = threading.Lock()
_TARGETS = {}
_catalog = ("", 0.0, [])
_desktop_cache = (0.0, {})
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# CLIs whose execute-mode switches were checked against their own --help output
# (Codex 0.174, Claude Code 2.1.334, Gemini CLI 0.72.1, agy 1.5.26, Grok 1.0.106, Hermes 1.0.0).
ACT = frozenset({"codex-cli", "claude-cli", "gemini-cli", "antigravity-cli", "grok-cli", "hermes-cli"})
ASK_TIMEOUT = 600
ACT_TIMEOUT = 1800
# Vendor messages meaning the account or client cannot be used at all, so retrying soon is pointless.
_ACCOUNT_UNAVAILABLE = re.compile(
    r"no longer supported|client is not supported|not supported for (?:this|your) account|"
    r"subscription (?:has )?(?:expired|ended)|account (?:has been |is )?(?:suspended|disabled|deactivated)", re.I)


def account_unavailable(detail: str) -> bool:
    return bool(_ACCOUNT_UNAVAILABLE.search(detail or ""))


@dataclass(frozen=True)
class _Target:
    id: str
    channel: str
    path: str = ""
    script: str = ""
    model: str = ""
    family: str = ""


def _roots():
    local = Path(os.environ["LOCALAPPDATA"])
    roaming = Path(os.environ["APPDATA"])
    home = Path.home()
    programs = Path(os.environ.get("ProgramW6432") or os.environ["ProgramFiles"])
    programs32 = Path(os.environ.get("ProgramFiles(x86)") or programs)
    return local, roaming, home, programs, programs32


def _dirs():
    local, roaming, home, programs, programs32 = _roots()
    dirs = []
    for winget in [local / "Microsoft/WinGet/Packages", programs / "WinGet/Packages"]:
        for pattern in ["OpenAI.Codex_*", "Anthropic.ClaudeCode_*", "GitHub.Copilot*", "Amazon.Kiro*"]:
            with contextlib.suppress(OSError):
                dirs.extend(winget.glob(pattern))
    dirs.extend([
        home / ".local/bin", home / ".grok/bin", home / ".kiro/bin", local / "agy/bin", local / "GitHubCopilotCLI",
        local / "Programs/Ollama", local / "Programs/Kiro CLI/bin", local / "Programs/Amazon Q/bin",
        programs / "Amazon/Q/bin", programs / "Amazon Q/bin",
        local / "Microsoft/WindowsApps", local / "Microsoft/WinGet/Links",
        programs / "WinGet/Links", roaming / "npm",
    ])
    trusted = (programs, programs32, local / "Programs", local / "Microsoft/WinGet", roaming / "npm")
    for raw in os.environ.get("PATH", "").split(os.pathsep):
        p = Path(os.path.normpath(raw.strip().strip('"')))
        if p.is_absolute() and not str(p).startswith("\\\\") and any(p.is_relative_to(root) for root in trusted):
            dirs.append(p)
    return list(dict.fromkeys(p for p in dirs if p.is_dir()))


def _exe(dirs, *names):
    for directory in dirs:
        if directory.name.casefold() == "copilot-shim":
            continue  # VS Code's installer prompt, not a usable Copilot CLI binary.
        for name in names:
            path = directory / name
            if path.is_file():
                return str(path)
    return ""


def _gemini(dirs):
    direct = _exe(dirs, "gemini.exe")
    if direct:
        return direct, ""
    for directory in dirs:
        for relative in ("bundle/gemini.js", "dist/index.js"):
            entry = directory / "node_modules/@google/gemini-cli" / relative
            if entry.is_file():
                node = _exe([directory] + dirs, "node.exe")
                if node:
                    return node, str(entry)
    return "", ""


def _npm_binary(dirs, provider):
    """Locate official native npm payloads without executing generated .cmd wrappers."""
    cpu = platform.machine().lower()
    if cpu in {"amd64", "x86_64"}:
        arch, triple = "x64", "x86_64-pc-windows-msvc"
    elif cpu in {"arm64", "aarch64"}:
        arch, triple = "arm64", "aarch64-pc-windows-msvc"
    else:
        return ""
    base, optional, binary = {
        "codex": ("@openai/codex", f"@openai/codex-win32-{arch}", f"vendor/{triple}/bin/codex.exe"),
        "claude": ("@anthropic-ai/claude-code", f"@anthropic-ai/claude-code-win32-{arch}", "claude.exe"),
        "copilot": ("@github/copilot", f"@github/copilot-win32-{arch}", "copilot.exe"),
    }[provider]
    relative = [f"{base}/node_modules/{optional}/{binary}", f"{optional}/{binary}"]
    if provider == "claude":
        relative.append(f"{base}/bin/claude.exe")
    if provider == "codex":
        relative.append(f"{base}/{binary}")
    for directory in dirs:
        modules = directory / "node_modules"
        if not modules.is_dir():
            continue
        for name in relative:
            path = modules / name
            if path.is_file():
                # An incomplete Claude npm install can leave bin/claude.exe as a text placeholder.
                with contextlib.suppress(OSError):
                    with path.open("rb") as file:
                        if file.read(2) == b"MZ":
                            return str(path)
    return ""


def _app_table():
    global _desktop_cache
    with _CATALOG_LOCK:
        cached_until, apps = _desktop_cache
        if time.monotonic() < cached_until:
            return dict(apps)
    local, _, _, programs, programs32 = _roots()
    roots = (programs, programs32, local / "Programs", local / "Google", local / "AnthropicClaude")
    # Only fixed, read-only PowerShell is used to list registered applications.
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); ConvertTo-Json -Compress -InputObject @(Get-StartApps | Select-Object Name,AppID)"
    apps = {}
    try:
        result = _execute([str(ps), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
                          None, None, 12, workdir=Path(tempfile.gettempdir()))
        for item in json.loads(result):
            name, appid = item["Name"], item["AppID"]
            path = Path(appid)
            if path.is_absolute():
                if path.suffix.lower() != ".exe" or not path.is_file() or not any(path.is_relative_to(r) for r in roots):
                    continue
                target = str(path)
            elif re.fullmatch(r"[\w.!() -]{1,240}", appid):
                target = "shell:AppsFolder\\" + appid
            else:
                continue
            if appid.casefold().startswith("openai.codex_2p2nqsd0c76g0!"):
                name = "Codex"
            apps[name.casefold()] = target
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        pass  # CLI and web discovery remains usable without a Windows Start menu.
    with _CATALOG_LOCK:
        _desktop_cache = time.monotonic() + (60 if apps else 10), dict(apps)
    return apps


def _parse_agy_models(text):
    options = {}
    for line in text.splitlines()[:200]:
        pair = line.strip().split("\t")
        if len(pair) != 2:
            continue
        model, label = pair
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,119}", model) or not (0 < len(label) <= 180 and label.isprintable()):
            continue
        effort = re.search(r"\s+\((Low|Medium|High|XHigh)\)$", label, re.IGNORECASE)
        family = label[:effort.start()] if effort else label
        key = family.casefold()
        if key not in options or (effort and effort.group(1).casefold() == "medium"):
            options[key] = (model, label, family)
    return list(options.values())[:32]


def _agy_models(path):
    global _catalog
    with _CATALOG_LOCK:
        previous, until, models = _catalog
        if previous == path and time.monotonic() < until:
            return list(models)
    try:
        models = _parse_agy_models(_execute([path, "models"], None, None, 6, workdir=Path(tempfile.gettempdir())))
    except (OSError, RuntimeError):
        models = []
    with _CATALOG_LOCK:
        _catalog = path, time.monotonic() + (600 if models else 50), models
    return list(models)


def _chat_models(data):
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return []
    models = []
    for row in data["models"]:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,199}", name):
            continue
        if row.get("remote_model") or row.get("remote_host") or re.search(r"[-:]cloud$", name, re.I):
            continue
        capabilities = row.get("capabilities")
        if capabilities and (not isinstance(capabilities, list) or "completion" not in capabilities):
            continue
        models.append(name)
    return sorted(set(models), key=str.casefold)[:48]


def _local_models():
    # Query only loopback. Do not start the service, pull model weights or send input to remote model aliases.
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=0.8)
    try:
        conn.request("GET", "/api/tags")
        response = conn.getresponse()
        if response.status != 200:
            return []
        return _chat_models(json.loads(response.read(512 * 1024 + 1)))
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return []
    finally:
        conn.close()


def discover() -> list[Endpoint]:
    dirs = _dirs()
    targets = {}
    entries = []

    def add(id_, name, vendor, channel, strengths, path="", script="", model="", family="", detail="", execute=False):
        target = _Target(id_, channel, path, script, model, family)
        targets[id_] = target
        entries.append(Endpoint(id=id_, name=name, vendor=vendor, channel=channel, strengths=tuple(strengths),
                                description=detail, launch_target=path, model=model, available=bool(path),
                                can_execute=bool(path and execute),
                                can_act=bool(path and execute and id_.split(":", 1)[0] in ACT)))

    gemini, script = _gemini(dirs)
    amazon_dirs = [p for p in dirs if re.search(r"[\\/](Amazon Q|AmazonQ|Amazon[\\/]Q)([\\/]|$)", str(p), re.I)]
    cli = [
        ("codex", "Codex CLI", "OpenAI", CODE, _exe(dirs, "codex.exe", "codex-x86_64-pc-windows-msvc.exe",
                                                    "codex-aarch64-pc-windows-msvc.exe") or _npm_binary(dirs, "codex")),
        ("claude", "Claude Code", "Anthropic", TEXT + ("编程",), _exe(dirs, "claude.exe") or _npm_binary(dirs, "claude")),
        ("gemini", "Gemini CLI", "Google", RESEARCH, gemini),
        ("antigravity", "Antigravity CLI", "Google", ANTIGRAVITY, _exe(dirs, "agy.exe")),
        ("hermes", "Hermes Agent CLI", "Nous Research", GENERAL, _exe(dirs, "hermes.exe")),
        ("copilot", "GitHub Copilot CLI", "GitHub", CODE, _exe(dirs, "copilot.exe") or _npm_binary(dirs, "copilot")),
        ("grok", "Grok CLI", "xAI", ("研究", "推理"), _exe(dirs, "grok.exe")),
        ("kiro", "Kiro CLI", "Amazon", CODE, _exe(dirs, "kiro-cli.exe")),
        ("amazonq", "Amazon Q CLI", "Amazon", CODE, _exe(amazon_dirs, "q.exe")),
    ]
    for key, name, vendor, strengths, exe in cli:
        detail = "使用该 CLI 的当前账号与默认模型。" if exe else "未发现受支持的本机 CLI 安装。"
        add(key + "-cli", name, vendor, "CLI", strengths, exe, script=script if key == "gemini" else "",
            detail=detail, execute=True)
        if key == "antigravity" and exe:
            for model, label, family in _agy_models(exe):
                domains = TEXT if family.lower().startswith("claude") else ANTIGRAVITY
                add("antigravity-cli:" + model, label + " · Antigravity", vendor, "CLI", domains, exe, model=model,
                    family=family, detail="Antigravity 官方目录中的模型 " + model + "。", execute=True)
    ollama = _exe(dirs, "ollama.exe")
    models = _local_models() if ollama else []
    if not models:
        detail = "请启动本机 Ollama 并准备本地模型后刷新。" if ollama else "未发现 Ollama CLI。"
        add("ollama-cli", "Ollama", "Ollama", "CLI", GENERAL, ollama, detail=detail)
    for model in models:
        # Stable per-model ID also keeps any manually entered observations on the correct model.
        add("ollama-cli:" + model, "Ollama · " + model, "Ollama", "CLI", GENERAL, ollama, model=model,
            detail="使用本机已安装的模型 " + model + "。", execute=True)

    apps = _app_table()
    desktop = [
        ("codex", "Codex", "OpenAI", CODE, ("Codex",)), ("chatgpt", "ChatGPT", "OpenAI", GENERAL + ("写作", "推理"), ("ChatGPT",)),
        ("claude", "Claude", "Anthropic", TEXT, ("Claude",)), ("gemini", "Gemini", "Google", RESEARCH, ("Gemini",)),
        ("antigravity", "Antigravity", "Google", CODE, ("Antigravity", "Antigravity IDE")),
        ("hermes", "Hermes Agent", "Nous Research", GENERAL, ("Hermes Agent", "Hermes Desktop")),
        ("copilot", "GitHub Copilot", "GitHub", CODE, ("GitHub Copilot",)),
        ("mscopilot", "Microsoft Copilot", "Microsoft", GENERAL, ("Microsoft Copilot", "Copilot")),
        ("grok", "Grok", "xAI", ("研究", "推理"), ("Grok",)),
        ("grokbot", "Grok Bot", "Grok Bot", ("研究", "推理"), ("Grok Bot",)),
        ("kiro", "Kiro", "Amazon", CODE, ("Kiro",)),
        ("doubao", "豆包", "字节跳动", ("写作", "通用"), ("豆包", "Doubao")),
        ("trae", "TRAE", "TRAE", CODE, ("TRAE", "TraeCode", "TRAE IDE")),
    ]
    for key, name, vendor, strengths, aliases in desktop:
        path = next((apps[a.casefold()] for a in aliases if a.casefold() in apps), "")
        add(key + "-desktop", name, vendor, "桌面", strengths, path,
            detail="打开已安装的桌面客户端，粘贴任务后由你发送。" if path else "未发现已注册的 Windows 桌面入口。")
    web = [
        ("chatgpt", "ChatGPT", "OpenAI", GENERAL + ("写作", "推理"), "https://chatgpt.com/"),
        ("claude", "Claude", "Anthropic", TEXT, "https://claude.ai/new"),
        ("gemini", "Gemini", "Google", RESEARCH, "https://gemini.google.com/app"),
        ("antigravity", "Antigravity", "Google", CODE, "https://antigravity.google.com/"),
        ("copilot", "GitHub Copilot", "GitHub", CODE, "https://github.com/copilot"),
        ("mscopilot", "Microsoft Copilot", "Microsoft", GENERAL, "https://copilot.microsoft.com/"),
        ("amazonq", "AWS assistant", "Amazon", CODE, "https://console.aws.amazon.com/"),
        ("grok", "Grok", "xAI", ("研究", "推理"), "https://grok.com/"),
        ("doubao", "豆包", "字节跳动", ("写作", "通用"), "https://www.doubao.com/chat/"),
    ]
    details = {"amazonq": "打开 AWS 控制台，选择顶部的 AWS assistant 图标后粘贴任务。",
               "antigravity": "登录符合资格的个人 Google AI Pro 或 Ultra 账号，在远程对话输入框粘贴任务。"}
    for key, name, vendor, strengths, url in web:
        detail = details.get(key, "打开官方网页，粘贴任务后由你发送。")
        add(key + "-web", name, vendor, "网页", strengths, url, detail=detail)
    with _LOCK:
        _TARGETS.clear()
        _TARGETS.update(targets)
    return entries


def antigravity_quota_label(endpoint: Endpoint):
    with _LOCK:
        target = _TARGETS.get(endpoint.id)
        return target.family if target else ""


def _resolve(endpoint):
    with _LOCK:
        target = _TARGETS.get(endpoint.id)
    if not target or not target.path:
        raise RuntimeError("该入口当前不可用，请刷新入口后重试。")
    return target


def open_endpoint(endpoint: Endpoint) -> None:
    target = _resolve(endpoint)
    if target.path.startswith("shell:AppsFolder\\"):
        subprocess.Popen([str(Path(os.environ["SystemRoot"]) / "explorer.exe"), target.path],
                         shell=False, close_fds=True)
    elif target.channel == "CLI":
        args = [target.path] + ([target.script] if target.script else [])
        subprocess.Popen(args, shell=False, creationflags=subprocess.CREATE_NEW_CONSOLE, cwd=Path.home())
    else:
        os.startfile(target.path)


def _invocation(target, prompt, workdir=None):
    """Build the argument list. With workdir set, the agent may edit files and run commands there."""
    args = [target.path] + ([target.script] if target.script else [])
    data = None
    id_ = target.id.split(":", 1)[0]
    act = workdir is not None
    if act and id_ not in ACT:
        raise RuntimeError("此入口不支持执行模式。")
    if id_ == "codex-cli":
        args += ["exec", "--json", "--ephemeral", "--skip-git-repo-check", "--sandbox",
                 "workspace-write" if act else "read-only", "--color", "never"]
        if act:
            args += ["-C", str(workdir)]
        args += ["-"]
        data = prompt
    elif id_ == "claude-cli":
        args += ["--print", "--output-format", "json"]
        if act:
            args += ["--permission-mode", "acceptEdits", "--allowed-tools", "Bash PowerShell",
                     "--permission-prompts", "none"]
        else:
            args += ["--tools", ""]
        args += ["--strict-mcp-config", "--no-session-persistence"]
        data = prompt
    elif id_ == "gemini-cli":
        # Ask mode trusts only a new, initially empty temporary directory.
        args += ["--skip-trust", "--approval-mode", "yolo" if act else "plan",
                 "-p", "Answer the request supplied on standard input.", "--output-format", "json"]
        data = prompt
    elif id_ == "antigravity-cli":
        if target.model:
            args += ["--model", target.model]
        args += ["--mode", "auto" if act else "plan", "--disable-slash-commands",
                 "--input-format", "stream-json", "--output-format", "stream-json"]
        data = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False)
    elif id_ == "hermes-cli":
        if act:
            args += ["chat", "--oneshot", "--quiet", "--in", str(workdir), "--yolo",
                     "--max-turns", "90", "--run-budget", str(ACT_TIMEOUT - 100), "--query-file", "-"]
        else:
            args += ["--ignore-rules", "chat", "--oneshot", "--quiet", "--toolsets", "clarify",
                     "--max-turns", "1", "--run-budget", "240", "--query-file", "-"]
        data = prompt
    elif id_ == "grok-cli":
        if act:
            args += ["--always-approve", "--cwd", str(workdir)]
        else:
            args += ["--permission-mode", "plan"]
        args += ["--no-subagents", "--output-format", "json", "--single=" + prompt]
    elif id_ == "copilot-cli":
        args += ["--deny-tool", "*", "--prompt=" + prompt]
    elif id_ in {"kiro-cli", "amazonq-cli"}:
        args += ["chat", "--no-interactive", "--", prompt]
    elif id_ == "ollama-cli" and target.model:
        args += ["run", target.model]
        data = prompt
    else:
        raise RuntimeError("此入口使用手动交接。")
    return args, data


def check_workdir(value) -> Path:
    """Validate a folder chosen for execute mode. Whole drives and the home folder itself are refused."""
    if not value or not str(value).strip():
        raise ValueError("执行文件夹不存在，请重新选择。")
    try:
        folder = Path(value).resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ValueError("执行文件夹不存在，请重新选择。") from None
    if not folder.is_dir():
        raise ValueError("执行文件夹不存在，请重新选择。")
    if folder == Path(folder.anchor) or folder == Path.home().resolve():
        raise ValueError("请选择一个具体的项目文件夹，不要选择整个磁盘或用户主目录。")
    return folder


def _events(text):
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


class _ProviderFailure(RuntimeError):
    """A recognized vendor failure envelope, distinct from malformed or incomplete output."""


class TruncatedResponse(str):
    """Keep the response body opaque while allowing its truncation notice to be localized."""

    notice = "[响应超长，已截断]"

    def __new__(cls, body):
        return super().__new__(cls, body + "\n" + cls.notice)

    def display(self, translate):
        return self[:-len(self.notice)] + translate(self.notice)


def _diagnostic(text, prompt=""):
    """Keep the cause compact and omit a request echoed by the CLI."""
    # Only compare the head and tail we might actually show. Verbose CLI failures can be several MiB.
    chunks = [text[:2048], text[-1024:]] if len(text) > 3072 else [text]
    chunks = [_ANSI.sub("", chunk).replace("\r\n", "\n").strip() for chunk in chunks]
    normalized = prompt.replace("\r\n", "\n").strip()
    marker = "[…]"
    if normalized:
        for ascii_mode in (None, False, True):
            def encode(value):
                return value if ascii_mode is None else json.dumps(value, ensure_ascii=ascii_mode)[1:-1]

            raw = normalized if ascii_mode is None else prompt
            whole = encode(raw) if len(raw) <= 3072 else ""
            head, tail = encode(raw[:64])[:64], encode(raw[-64:])[-64:]
            for i, chunk in enumerate(chunks):
                if whole and len(whole) < 4:
                    chunk = re.sub(r"(?<!\w)" + re.escape(whole) + r"(?!\w)", marker, chunk)
                elif whole:
                    chunk = chunk.replace(whole, marker)
                # At a capture boundary only a prefix or suffix of the echoed request may fit.
                if len(raw) > 64:
                    if len(chunks) == 2 and i == 1 and tail in chunk:
                        chunk = marker + chunk.rpartition(tail)[2]
                    elif head in chunk:
                        chunk = chunk.partition(head)[0] + marker
                    elif tail in chunk:
                        chunk = marker + chunk.rpartition(tail)[2]
                chunks[i] = chunk
        if "\n" in normalized:
            # Avoid allocating a list of every line in a large document.
            sample = "\n".join(chunks)
            for line in re.finditer(r"[^\n]+", normalized):
                if line.end() - line.start() <= 3072:
                    part = line.group().strip()
                    if len(part) >= 4 and part in sample:
                        chunks = [chunk.replace(part, marker) for chunk in chunks]
    text = "\n…\n".join(chunks)
    return text[:700] + "\n…\n" + text[-297:] if len(text) > 1000 else text


def _codex_answer(text):
    message = ""
    error = ""
    done = False
    for event in _events(text):
        kind = event.get("type")
        if kind == "turn.started":
            message, error, done = "", "", False
        elif kind == "item.completed":
            item = event.get("item")
            if (isinstance(item, dict) and item.get("type") == "agent_message" and item.get("phase") != "commentary"
                    and isinstance(item.get("text"), str)):
                message = item["text"].strip()
        elif kind in ("error", "turn.failed"):
            info = event.get("error") or event
            if isinstance(info, dict) and isinstance(info.get("message"), str):
                error = info["message"]
            if kind == "turn.failed":
                done = False
                message = ""
        elif kind == "turn.completed":
            done = True
    if done and message:
        return message
    if error:
        raise _ProviderFailure(error)
    raise RuntimeError("Codex 未返回已完成的最终回答。")


def _result_answer(text):
    try:
        result = json.loads(text)
    except ValueError:
        result = {}
    if not isinstance(result, dict) or result.get("type") != "result":
        raise RuntimeError("CLI 未返回可识别的最终响应。")
    answer = result.get("result") or result.get("text")
    if result.get("is_error") or result.get("subtype") != "success":
        reasons = result.get("errors")
        if not answer and isinstance(reasons, list):
            answer = "\n".join(reason for reason in reasons if isinstance(reason, str))
        if isinstance(answer, str) and answer.strip():
            raise _ProviderFailure(answer)
        raise RuntimeError("CLI 报告本次任务失败。")
    if not isinstance(answer, str) or not answer.strip():
        raise RuntimeError("CLI 的最终结果没有文本。")
    return answer.strip()


def _gemini_answer(text):
    try:
        body = json.loads(text)
    except ValueError:
        body = {}
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            reason = error.get("message")
            if isinstance(reason, str) and reason.strip():
                raise _ProviderFailure(reason)
            raise RuntimeError("Gemini 报告任务失败。")
        answer = body.get("response")
        if not error and isinstance(answer, str) and answer.strip():
            return answer.strip()
    raise RuntimeError("Gemini 未返回有效的最终回答。")


def _conversation_id(value):
    if isinstance(value, str) and len(value) == 36:
        with contextlib.suppress(ValueError):
            if str(uuid.UUID(value)) == value.lower():
                return value.lower()
    return ""


class AntigravityTurnError(RuntimeError):
    def __init__(self, message, conversation_id=""):
        super().__init__(message)
        self.conversation_id = _conversation_id(conversation_id)


def resume_antigravity(endpoint_id, conversation_id):
    conversation_id = _conversation_id(conversation_id)
    if not conversation_id or endpoint_id.split(":", 1)[0] != "antigravity-cli":
        raise ValueError("无效的 Antigravity 会话。")
    target = _resolve(Endpoint("antigravity-cli"))
    recovery = _roots()[0] / "ZXO" / "ModelRelay" / "Recovery"
    recovery.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([target.path, "--mode", "plan", "--conversation", conversation_id],
                     cwd=recovery, shell=False, creationflags=subprocess.CREATE_NEW_CONSOLE)


_AGY_DENIAL = re.compile(r'Print mode: soft-denying tool confirmation(?: "[A-Za-z0-9_.-]{1,80}")? at step \d+')
_AGY_STOP = {
    "WAITING": "Antigravity 正在等待输入。请在交互终端继续。",
    "CANCELED": "Antigravity 已取消这次执行。",
    "INTERRUPTED": "Antigravity 的执行已中断。",
    "ERROR": "Antigravity 报告本次任务失败。",
    "SUCCESS": "Antigravity 已结束执行，但没有提供可显示的最终答复。",
}


def _agy_completed_step(events, conversation_id):
    # Only the last response in this turn can be a final answer. Tool output,
    # thoughts and earlier progress messages must never become an answer.
    parts = []
    index = None
    for event in reversed(events):
        if event.get("event") != "step_update":
            break
        step = event.get("step_update")
        if not isinstance(step, dict) or step.get("conversation_id") != conversation_id:
            break
        if step.get("step_type") == "checkpoint" and index is None:
            continue
        step_index = step.get("step_index")
        if step.get("step_type") != "agent_response" or type(step_index) is not int:
            break
        if index is None:
            if step.get("state") != "DONE":
                break
            index = step_index
        elif step_index != index or step.get("state") != "ACTIVE":
            break
        delta = step.get("text_delta")
        if isinstance(delta, str):
            parts.append(delta)
    return "".join(reversed(parts)).strip()


def _agy_answer(text, *, stderr="", log=None, prompt="", clipped=False, exit_code=0):
    events = list(_events(text))
    last = events.pop() if events else {}
    result = last.get("result") if last.get("event") == "result" else None
    result = result if isinstance(result, dict) else {}
    conversation_id = result.get("conversation_id")
    if not conversation_id:
        conversation_id = next((e.get("conversation_id") for e in reversed(events)
                                if e.get("event") == "init"), None)
    status = result.get("status")
    reason = result.get("error")
    succeeded = status == "SUCCESS" and not reason and not exit_code
    if succeeded:
        answer = result.get("response")
        if isinstance(answer, str) and answer.strip():
            return answer.strip()

    message = "Antigravity 未返回完整的最终回答。"
    if isinstance(status, str):
        message = _AGY_STOP.get(status, message)
    detail = reason if isinstance(reason, str) and reason.strip() else stderr
    denial = _AGY_DENIAL.search(stderr)
    if log is not None and not denial:
        with contextlib.suppress(OSError):
            end = log.seek(0, os.SEEK_END)
            log.seek(max(0, end - 65536))
            denial = _AGY_DENIAL.search(log.read().decode("utf-8", "replace"))
    if denial:
        message = "Antigravity 需要确认工具操作，后台执行无法批准。请在交互终端继续原会话。"
        detail = denial.group()
    elif succeeded and not clipped and conversation_id:
        answer = _agy_completed_step(events, conversation_id)
        if answer:
            return answer
    elif exit_code and not detail:
        detail = f"CLI 退出码 {exit_code}"
    if detail:
        message += "\n" + _diagnostic(detail, prompt)
    raise AntigravityTurnError(message, conversation_id)


_READ_ANSWER = {"codex-cli": _codex_answer, "grok-cli": _result_answer, "claude-cli": _result_answer,
                "antigravity-cli": _agy_answer, "gemini-cli": _gemini_answer}


def run(endpoint: Endpoint, prompt: str, cancel: threading.Event, *, workdir=None) -> str:
    """Run one task. With workdir, the agent works in that folder and may change files there."""
    target = _resolve(endpoint)
    if cancel.is_set():
        raise InterruptedError("任务已取消。")
    if not prompt.strip() or "\0" in prompt:
        raise ValueError("请输入不含空字符的任务文本。")
    if workdir is not None:
        workdir = check_workdir(workdir)
    args, data = _invocation(target, prompt, workdir)
    if len(subprocess.list2cmdline(args).encode("utf-16-le")) // 2 >= 32767:
        raise ValueError("文本超出此 CLI 的 Windows 参数长度限制，请缩短文本或选用支持标准输入的入口。")
    env = {**os.environ, "NO_COLOR": "1"}
    if target.id.startswith("ollama-cli:"):
        if target.model not in _local_models():
            raise RuntimeError("本机模型已不可用，请刷新入口后重新选择。")
        env["OLLAMA_HOST"] = "127.0.0.1:11434"
    folder = workdir or Path(tempfile.mkdtemp(prefix="ModelRelay-"))
    try:
        cli = target.id.split(":")[0]
        parse = _READ_ANSWER.get(cli)
        with contextlib.ExitStack() as cleanup:
            log = None
            if cli == "antigravity-cli":
                # agy can emit a tool denial only to its file log, even with exit code zero.
                log = cleanup.enter_context(tempfile.NamedTemporaryFile(prefix="ModelRelay-agy-", suffix=".log",
                                                                        delete_on_close=False))
                args += ["--log-file", log.name]
            return _execute(args, data, cancel, ACT_TIMEOUT if workdir else ASK_TIMEOUT, workdir=folder, env=env,
                            tail_stdout=cli in {"antigravity-cli", "codex-cli"}, parse=parse, prompt=prompt, agy_log=log)
    finally:
        # Third-party processes may create files. Never recurse through their output or links,
        # and never remove a folder the user chose.
        if workdir is None:
            with contextlib.suppress(OSError):
                folder.rmdir()


class _BasicJob(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedJob(ctypes.Structure):
    _fields_ = [("Basic", _BasicJob), ("Io", ctypes.c_uint64 * 6), ("ProcessMemory", ctypes.c_size_t),
                ("JobMemory", ctypes.c_size_t), ("PeakProcessMemory", ctypes.c_size_t), ("PeakJobMemory", ctypes.c_size_t)]


class _Job:
    """A private Windows job terminates our CLI's child processes on cancellation or app exit."""
    def __init__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        limits = _ExtendedJob()
        limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.handle or not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()

    def attach(self, process):
        if self.handle and not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            self.close()

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def _kill_tree(process):
    if process.poll() is not None:
        return
    # Windows installations that prohibit nested jobs still have taskkill for this exact PID and its descendants.
    tool = str(Path(os.environ["SystemRoot"]) / "System32/taskkill.exe")
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run([tool, "/PID", str(process.pid), "/T", "/F"], timeout=3, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    with contextlib.suppress(OSError):
        process.kill()


def read_cli_output(args, *, timeout, workdir, env=None):
    """Run a fixed metadata query with the same timeout and descendant cleanup as dispatch."""
    return _execute(args, None, None, timeout, workdir=workdir, env=env, output_limit=256*1024)


def _execute(args, data, cancel, timeout, *, workdir, env=None, tail_stdout=False, parse=None,
             output_limit=4*1024*1024, prompt="", agy_log=None):
    if cancel and cancel.is_set():
        raise InterruptedError("任务已取消。")
    job = _Job()
    try:
        process = subprocess.Popen(args, shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   cwd=workdir, env=env, creationflags=_NO_WINDOW)
    except BaseException:
        job.close()
        raise
    job.attach(process)
    output, error = bytearray(), bytearray()
    clipped = []

    def drain(stream, buffer, cap, tail=False):
        with stream:
            while chunk := stream.read(32768):
                if tail:
                    buffer.extend(chunk)
                    if len(buffer) > cap:
                        del buffer[:-cap]
                        if buffer is output and not clipped:
                            clipped.append(True)
                elif len(buffer) + len(chunk) <= cap:
                    buffer.extend(chunk)
                else:
                    buffer.extend(chunk[:max(0, cap-len(buffer))])
                    if not clipped:
                        clipped.append(True)

    def write():
        with contextlib.suppress(OSError, ValueError):
            with process.stdin:
                if data is not None:
                    process.stdin.write((data + "\n").encode("utf-8"))

    stdout = threading.Thread(target=drain, args=(process.stdout, output, output_limit, tail_stdout), daemon=True)
    stderr = threading.Thread(target=drain, args=(process.stderr, error, 8192, True), daemon=True)
    stdin = threading.Thread(target=write, daemon=True)
    deadline = time.monotonic() + timeout
    try:
        stdout.start()
        stderr.start()
        stdin.start()
        while process.poll() is None or stdout.is_alive() or stderr.is_alive() or stdin.is_alive():
            if cancel and cancel.is_set():
                raise InterruptedError("任务已取消。")
            if time.monotonic() >= deadline:
                raise TimeoutError("CLI 等待超时。供应商可能已接收该任务。")
            if cancel:
                cancel.wait(0.05)
            else:
                time.sleep(0.05)
        text = _ANSI.sub("", output.decode("utf-8", "replace")).strip()
        detail = _ANSI.sub("", error.decode("utf-8", "replace")).strip()
        if parse is _agy_answer:
            return _agy_answer(text, stderr=detail, log=agy_log, prompt=prompt, clipped=bool(clipped),
                               exit_code=process.returncode)
        if process.returncode:
            diagnostic = detail
            if parse and text:
                try:
                    parse(text)
                except _ProviderFailure as reason:
                    diagnostic = str(reason)
                except RuntimeError as malformed:
                    if not diagnostic:
                        # This branch contains an application-generated parser message, not provider text.
                        raise RuntimeError(f"CLI 退出码 {process.returncode} · {malformed}") from None
            elif not parse and not diagnostic:
                diagnostic = text
            raise RuntimeError(f"CLI 退出码 {process.returncode}\n{_diagnostic(diagnostic, prompt)}".strip())
        if not text:
            raise RuntimeError(("CLI 已退出，未返回文本。\n" + _diagnostic(detail, prompt)).strip())
        if parse:
            try:
                return parse(text)
            except _ProviderFailure as reason:
                raise RuntimeError("供应商返回错误。\n" + _diagnostic(str(reason), prompt)) from None
        return TruncatedResponse(text) if clipped and not tail_stdout else text
    finally:
        if job.handle:
            job.close()
        elif process.poll() is None:
            _kill_tree(process)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=3)
