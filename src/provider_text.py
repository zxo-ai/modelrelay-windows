"""English display text for discovery, routing and CLI dispatch."""

import re

import quota_text


_DOMAINS = {
    "编程": "Coding", "推理": "Reasoning", "写作": "Writing",
    "研究": "Research", "长文档": "Long documents", "通用": "General",
}
_REASONS = {
    "额度未知": "Quota unknown",
    "可直接运行": "Direct CLI run",
    "手动转交": "Manual handoff",
    "近期调用失败，已降低优先级": "Lower priority after a recent failure",
    "入口不可用": "Endpoint unavailable",
    "额度已用完": "Quota exhausted",
    "临近重置": "Resets soon",
    "响应快": "Usually fast",
    "响应慢": "Usually slow",
    "不支持执行模式": "No execute mode",
    "账号或客户端暂不可用，暂停推荐": "Account or client unavailable; paused",
}
_QUOTA_MESSAGES = {
    "暂无数据", "未知", "手工记录", "针对该入口手工填写；切换服务账号后需重新核对。",
    "暂无此入口的可核实读数，可手工记录。", "读数不在当前有效时间内，请刷新或重新记录。",
    "本次刷新未取得新读数，沿用上次核实的零额度。",
}
_MESSAGES = {
    "桌面": "Desktop", "网页": "Web", "CLI": "CLI",
    "豆包": "Doubao", "字节跳动": "ByteDance",
    "使用该 CLI 的当前账号与默认模型。": "Uses the CLI’s current account and default model.",
    "未发现受支持的本机 CLI 安装。": "No supported local CLI installation was found.",
    "请启动本机 Ollama 并准备本地模型后刷新。": "Start Ollama locally and make a local model available, then refresh.",
    "未发现 Ollama CLI。": "Ollama CLI was not found.",
    "打开已安装的桌面客户端，粘贴任务后由你发送。": "Opens the installed desktop app. Paste and send the task there.",
    "未发现已注册的 Windows 桌面入口。": "No registered Windows desktop app was found.",
    "打开 AWS 控制台，选择顶部的 AWS assistant 图标后粘贴任务。":
        "Open the AWS console, select the AWS assistant icon at the top, then paste your task.",
    "登录符合资格的个人 Google AI Pro 或 Ultra 账号，在远程对话输入框粘贴任务。":
        "Sign in with an eligible personal Google AI Pro or Ultra account, then paste your task into a remote conversation.",
    "打开官方网页，粘贴任务后由你发送。": "Opens the official website. Paste and send the task there.",
    "该入口当前不可用，请刷新入口后重试。": "This endpoint is unavailable. Refresh the list and try again.",
    "此入口使用手动交接。": "This endpoint requires a manual handoff.",
    "该入口已不存在，请刷新。": "This endpoint is no longer listed. Refresh to update the list.",
    "未知任务领域。": "Unrecognized task category.",
    "剩余百分比必须在 0 到 100 之间。": "Enter a remaining percentage between 0 and 100.",
    "有效期必须为 1 到 168 个小时。": "Enter a validity period between 1 and 168 hours.",
    "无效的手工记录。": "Invalid manual quota entry.",
    "Codex 未返回已完成的最终回答。": "Codex did not return a completed final answer.",
    "CLI 未返回可识别的最终响应。": "The CLI did not return a recognizable final response.",
    "CLI 报告本次任务失败。": "The CLI reported that the task failed.",
    "CLI 的最终结果没有文本。": "The CLI’s final result contained no text.",
    "Gemini 报告任务失败。": "Gemini reported that the task failed.",
    "Gemini 未返回有效的最终回答。": "Gemini did not return a valid final answer.",
    "Antigravity 未返回回答。": "Antigravity did not return an answer.",
    "无效的 Antigravity 会话。": "Invalid Antigravity conversation.",
    "Antigravity 需要确认工具操作，后台执行无法批准。请在交互终端继续原会话。":
        "Antigravity needs your approval to use a tool. Continue the original conversation in an interactive terminal.",
    "Antigravity 正在等待输入。请在交互终端继续。": "Antigravity is waiting for input. Continue in an interactive terminal.",
    "Antigravity 已取消这次执行。": "Antigravity canceled this run.",
    "Antigravity 的执行已中断。": "The Antigravity run was interrupted.",
    "Antigravity 报告本次任务失败。": "Antigravity reported that the task failed.",
    "Antigravity 已结束执行，但没有提供可显示的最终答复。": "Antigravity finished without providing a final answer to display.",
    "Antigravity 未返回完整的最终回答。": "Antigravity did not return a complete final answer.",
    "任务已取消。": "Task canceled.",
    "请输入不含空字符的任务文本。": "Enter a task without null characters.",
    "文本超出此 CLI 的 Windows 参数长度限制，请缩短文本或选用支持标准输入的入口。":
        "The task exceeds the Windows argument limit for this CLI. Shorten it or choose an endpoint that accepts standard input.",
    "本机模型已不可用，请刷新入口后重新选择。": "The local model is unavailable. Refresh and select a model again.",
    "CLI 等待超时。供应商可能已接收该任务。": "The CLI timed out. The provider may already have received the task.",
    "CLI 已退出，未返回文本。": "The CLI exited without returning text.",
    "供应商返回错误。": "The provider returned an error.",
    "[响应超长，已截断]": "[Response truncated]",
    "此入口不支持执行模式。": "This endpoint does not support execute mode.",
    "执行文件夹不存在，请重新选择。": "The execute-mode folder no longer exists. Choose it again.",
    "请选择一个具体的项目文件夹，不要选择整个磁盘或用户主目录。":
        "Choose a specific project folder, not a whole drive or your home folder.",
    "无效的设置。": "Invalid setting.",
    "请至少选择一个擅长领域。": "Select at least one strength.",
}

_MODEL_DESCRIPTION = re.compile(r"(Antigravity 官方目录中的模型|使用本机已安装的模型) ([A-Za-z0-9][A-Za-z0-9_.:/-]{0,199})。")
_PERCENT = re.compile(r"剩余 ((?:<0\.1|>99\.9|100|-?0|[1-9][0-9]?|(?:0|[1-9][0-9]?)\.[1-9])%)")
_SUCCESS = re.compile(r"成功率 ((?:100|[1-9]?[0-9])%)")
_EXIT = re.compile(r"CLI 退出码 (-?[0-9]{1,10})")
_LOCAL_EXIT = re.compile(r"CLI 退出码 (-?[0-9]{1,10}) · (.+)")


def _reason(text):
    if text in _REASONS:
        return _REASONS[text]
    if text.startswith("适合") and text[2:] in _DOMAINS:
        domain = _DOMAINS[text[2:]].lower()
        return "Good fit for general tasks" if text[2:] == "通用" else "Good fit for " + domain
    if text.startswith("可承接") and text.endswith("任务") and text[3:-2] in _DOMAINS:
        topic = text[3:-2]
        if topic == "长文档":
            return "Can work with long documents"
        return "Can handle " + _DOMAINS[topic].lower() + " tasks"
    remaining = _PERCENT.fullmatch(text)
    if remaining:
        return remaining.group(1) + " remaining"
    success = _SUCCESS.fullmatch(text)
    return success.group(1) + " success rate" if success else None


def translate(text: str) -> str | None:
    """Translate app-owned labels, leaving model IDs and provider diagnostics untouched."""
    if not isinstance(text, str) or not text:
        return None
    if text in _MESSAGES:
        return _MESSAGES[text]
    if text in _DOMAINS:
        return _DOMAINS[text]
    if text in _QUOTA_MESSAGES:
        return quota_text.translate(text)
    header, newline, detail = text.partition("\n")
    exit_code = _EXIT.fullmatch(header)
    if exit_code:
        return "CLI exit code " + exit_code.group(1) + newline + detail
    local_exit = _LOCAL_EXIT.fullmatch(text)
    if local_exit and local_exit.group(2) in _MESSAGES:
        return "CLI exit code " + local_exit.group(1) + " · " + _MESSAGES[local_exit.group(2)]
    if newline and header in {"CLI 已退出，未返回文本。", "供应商返回错误。"}:
        return _MESSAGES[header] + newline + detail
    if newline and header.startswith("Antigravity ") and header in _MESSAGES:
        return _MESSAGES[header] + newline + detail
    description = _MODEL_DESCRIPTION.fullmatch(text)
    if description:
        prefix = ("Model in the official Antigravity catalog: "
                  if description.group(1).startswith("Antigravity") else "Uses the installed local model ")
        return prefix + description.group(2) + "."
    if " · " in text:
        translated = [_reason(part) for part in text.split(" · ")]
        return " · ".join(translated) if all(translated) else None
    return _reason(text)
