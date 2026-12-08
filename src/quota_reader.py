"""Read account limits from the selected CLI. Never read credentials or chat history."""
from __future__ import annotations

import json
import math
import os
import queue
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from models import Endpoint, Quota, percent_text


SOURCES = {
    "codex-cli": "Codex · account/rateLimits/read",
    "claude-cli": "Claude Code · /usage",
    "antigravity-cli": "Antigravity · usage --json",
    "grok-cli": "Grok Build · ACP billing",
    "hermes-cli": "Hermes · usage --json",
    "gemini-desktop": "Gemini 桌面 · 官方用量限额面板",
}
MAX_BYTES = 256 * 1024
TIMEOUT = 18
FRESH_FOR = timedelta(minutes=5)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class QuotaUnavailable(ValueError):
    """Contains only a public diagnostic that is safe to display."""


def _object(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return value if isinstance(value, list) else []


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, OverflowError):
        return None


def _percent(value):
    value = _number(value)
    return value if value is not None and 0 <= value <= 100 else None


def _timestamp(value):
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            return parsed.astimezone(UTC) if parsed.tzinfo else None
        if isinstance(value, (float, int)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _label(value):
    if not isinstance(value, str) or not value.strip():
        return "未命名窗口"
    return "".join(c for c in value.strip() if c.isprintable())[:72]


@dataclass
class _Window:
    name: str
    left: float | None
    reset: datetime | None
    shared: bool = True

    def current(self, now):
        return self.left is not None and (self.reset is None or self.reset > now)


def _used(name, used, reset, shared=True):
    used = _percent(used)
    return _Window(name, None if used is None else 100 - used, reset, shared)


def _zero_deadline(windows, now, freshness):
    """Account stays blocked while any shared zero window is still in force."""
    zeros = [w for w in windows if w.shared and w.left == 0 and w.current(now)]
    if not zeros:
        return None
    expiration = min(freshness, max(w.reset or freshness for w in zeros))
    resets = [w.reset for w in zeros]
    # A zero with no scheduled reset is not proof of unlimited blockage.
    reset = max(resets) if all(resets) else None
    return expiration, reset


def _summarize(source, windows, observed, now, note="", max_age=FRESH_FOR):
    lines = [note] if note else []
    for window in windows:
        text = "额度未知" if window.left is None else "剩余 " + percent_text(window.left)
        if window.reset is not None:
            when = window.reset.astimezone().strftime("%m-%d %H:%M")
            text += f" · {when} 重置"
            if window.reset <= now:
                text = "等待重置后的新读数"
        lines.append(f"{window.name}  {text}")
    if not lines:
        lines.append("供应商未返回账户剩余额度。")

    applicable = [w for w in windows if w.shared]
    current = [w for w in applicable if w.current(now)]
    limiting = min(current, key=lambda w: w.left, default=None)
    # If some shared window is unknown, only an authoritative zero is conclusive.
    complete = limiting and (len(current) == len(applicable) or limiting.left == 0)
    freshness = observed + max_age
    zero = _zero_deadline(applicable, now, freshness)
    if zero:
        expiry, reset = zero
    else:
        expiry = min([freshness] + [w.reset for w in current if w.reset])
        reset = limiting.reset if limiting else None
    fresh = observed <= now + timedelta(seconds=30) and expiry > now
    if not fresh:
        lines.insert(0, "读数已过期，等待供应商更新。")
    return Quota(source=source, detail="\n".join(lines), observed_utc=observed, expires_utc=expiry,
                 remaining_percent=limiting.left if complete and fresh else None,
                 reset_utc=reset if complete and fresh else None)


def _duration(minutes):
    value = _number(minutes)
    if value is None or not value.is_integer() or value <= 0:
        return "额度窗口"
    minutes = int(value)
    if minutes % 1440 == 0:
        return f"{minutes // 1440} 天"
    if minutes % 60 == 0:
        return f"{minutes // 60} 小时"
    return f"{minutes} 分钟"


def _codex(result, now):
    bucket = _object(result.get("rateLimitsByLimitId")).get("codex") or result.get("rateLimits")
    if not isinstance(bucket, dict) or bucket.get("limitId") not in (None, "codex"):
        raise QuotaUnavailable("Codex 未返回默认模型额度窗口。")
    windows = []
    for key in ("primary", "secondary"):
        if bucket.get(key) is not None:
            w = _object(bucket[key])
            windows.append(_used(_duration(w.get("windowDurationMins")), w.get("usedPercent"), _timestamp(w.get("resetsAt"))))
    if result.get("ordinaryUsageAllowed") is False:
        windows.append(_Window("常规模型使用权限", 0, None))
    credits = _object(bucket.get("credits"))
    balance = _number(credits.get("balance"))
    note = ""
    if credits.get("unlimited") is True:
        note = "供应商标记账户积分为不限量。"
    elif balance is not None and balance >= 0:
        note = "另有账户积分 " + f"{balance:,.2f}".rstrip("0").rstrip(".")
    return _summarize(SOURCES["codex-cli"], windows, now, now, note)


_CLAUDE_LINE = re.compile(r"^(Current session|Current week(?: \(([^()\r\n]{1,48})\))?):\s*([0-9]+(?:\.[0-9]+)?)% used(?:\s*[·•]\s*resets (.{1,100}))?$", re.I)
_CLAUDE_TIME = re.compile(r"^(?:(\w{3}) (\d{1,2}),\s*)?(\d{1,2})(?::(\d{2}))?\s*([ap])m\s*\(([A-Za-z0-9_/+\-]{1,80})\)$", re.I)
_CLAUDE_MODEL = re.compile(r"^Current model: `([^`\r\n]{1,70})`\s*$", re.I | re.M)
_CLAUDE_FAMILY = re.compile(r"^(?:Claude[ -])?(Opus|Sonnet|Fable|Haiku)(?:[ -]\d+(?:[.-]\d+)*)?(?:\[1m\])?$", re.I)
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


@lru_cache(maxsize=32)
def _windows_zone_name(iana):
    """Map a named IANA zone with Windows' own ICU/CLDR data."""
    import ctypes
    lib = ctypes.WinDLL(os.path.join(os.environ["SystemRoot"], "System32", "icu.dll"))
    convert = lib.ucal_getWindowsTimeZoneID
    convert.argtypes = [ctypes.c_wchar_p, ctypes.c_int32, ctypes.c_wchar_p, ctypes.c_int32,
                        ctypes.POINTER(ctypes.c_int32)]
    output = ctypes.create_unicode_buffer(128)
    error = ctypes.c_int32()
    length = convert(iana, -1, output, len(output), ctypes.byref(error))
    return output.value if error.value <= 0 and 0 < length < len(output) else None


def _cli_zone(name):
    if name in ("UTC", "GMT", "Etc/UTC", "Etc/GMT"):
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # The embedded Windows distribution has no IANA database. Older native
        # CLIs ignore TZ and print the OS zone. Verify the zone ID before letting
        # the OS convert each date (with its own historical DST rules).
        if os.name == "nt":
            import winreg
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                    r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation") as key:
                    local_id = winreg.QueryValueEx(key, "TimeZoneKeyName")[0]
                if _windows_zone_name(name) == local_id:
                    return None  # datetime.astimezone(None) uses the system zone.
            except (OSError, AttributeError, KeyError):
                pass
        raise ValueError("Unrecognized CLI time zone.") from None


def _claude_reset(text, now):
    match = _CLAUDE_TIME.fullmatch(text.strip())
    if not match:
        return None
    month, day, hour, minute, half, zone_name = match.groups()
    if not 1 <= int(hour) <= 12:
        return None
    try:
        zone = _cli_zone(zone_name)
        local_now = now.astimezone(zone)
        month_number = _MONTHS.index(month.lower()) + 1 if month else local_now.month
        hour = int(hour) % 12 + (12 if half.lower() == "p" else 0)
        candidates = []
        for year in range(local_now.year - 1, local_now.year + 2):
            try:
                local = datetime(year, month_number, int(day or local_now.day), hour, int(minute or 0), tzinfo=zone)
                candidates.append(local.astimezone(UTC))
            except ValueError:
                continue
        nearest = min(candidates, key=lambda dt: abs(dt - now))
        if not month and nearest < now - timedelta(hours=12):
            nearest += timedelta(days=1)
        return nearest
    except ValueError:
        return None


def _claude_lines(data):
    if data.get("is_error") is not False or type(data.get("num_turns")) is not int or data["num_turns"] != 0:
        raise QuotaUnavailable("此版本未返回 Claude 本地 /usage 报告。")
    return [m for line in str(data.get("result") or "").splitlines() if (m := _CLAUDE_LINE.fullmatch(line.strip()))]


def _claude_family(label):
    match = _CLAUDE_FAMILY.fullmatch(label) if isinstance(label, str) else None
    return match[1].casefold() if match else None


def _claude(data, now):
    windows, uncertain = [], []
    selected = data.get("_modelrelay_selected_model")
    selected_family = _claude_family(selected)
    has_scoped = False
    for match in _claude_lines(data):
        section, scope, used, date_text = match.groups()
        shared = not scope or scope.casefold() == "all models"
        scope_family = _claude_family(scope)
        name = "当前会话" if section.casefold() == "current session" else ("全模型周额度" if shared else _label(scope) + " 周额度")
        applies = shared or (selected_family is not None and scope_family == selected_family)
        window = _used(name, used, _claude_reset(date_text or "", now), applies)
        windows.append(window)
        if not shared:
            has_scoped = True
            if not selected_family or not scope_family:
                uncertain.append(window)
    note = ""
    if has_scoped:
        note = ("CLI 当前模型为 " + _label(selected) + "，路由使用其适用窗口。"
                if selected_family else "CLI 未确认当前模型，另有型号专属额度。")
    quota = _summarize(SOURCES["claude-cli"], windows, now, now, note)
    if quota.remaining_percent is not None and quota.remaining_percent > 0:
        if any(not w.current(now) or w.left < quota.remaining_percent for w in uncertain):
            quota.remaining_percent = quota.reset_utc = None
            quota.detail += "\n部分型号的适用范围未确定，暂不使用总百分比。"
    return quota


def _antigravity(data, now, model_name=None):
    if data.get("status") != "SUCCESS":
        raise QuotaUnavailable("Antigravity 未返回账户额度。请检查登录、网络或账号资格。")
    groups = [_object(g) for g in _items(_object(_object(data.get("command")).get("data")).get("groups"))]
    source = SOURCES["antigravity-cli"]
    if model_name is not None:
        # Match two vendor-provided catalogs by complete labels, not substrings. A renamed
        # family, missing membership, or multiple matching groups is an unknown reading.
        marker = "models within this group:"
        def matches(group):
            description = str(group.get("description", "")).casefold()
            return description.startswith(marker) and model_name.casefold() in {
                name.strip() for name in description[len(marker):].split(",")}
        groups = [g for g in groups if matches(g)]
        if len(groups) != 1:
            return Quota(source=source, detail="供应商未提供此模型到唯一额度组的对应关系。")

    windows, exhausted = [], []
    for group in groups:
        name = _label(group.get("name"))
        buckets = _items(group.get("buckets"))
        group_windows = []
        for bucket in map(_object, buckets):
            fraction = _number(bucket.get("remaining_fraction"))
            left = fraction * 100 if fraction is not None and 0 <= fraction <= 1 else None
            reset = _timestamp(bucket.get("reset_time"))
            if reset == EPOCH and fraction == 1:
                reset = None  # Unused bucket has no scheduled reset.
            group_windows.append(_Window(name + " / " + _label(bucket.get("window") or bucket.get("name")), left, reset))
        windows.extend(group_windows or [_Window(name, None, None)])
        exhausted.append(_zero_deadline(group_windows, now, now + FRESH_FOR))
    note = ""
    if model_name:
        note = f"{_label(model_name)} 使用 {_label(groups[0].get('name'))} 的共享额度。"
    elif len(groups) > 1:
        note = "各模型组独立。汇总显示所有组都能保证的最低剩余比例。"
    quota = _summarize(source, windows, now, now, note)
    if len(groups) > 1 and quota.remaining_percent == 0:
        if all(exhausted):
            # For independent groups the whole route may reopen as soon as *one*
            # group recovers, after that group's last shared blocking window.
            quota.expires_utc = min(end for end, reset in exhausted)
            resets = [reset for end, reset in exhausted]
            quota.reset_utc = min(resets) if all(resets) else None
        else:
            quota.remaining_percent = quota.reset_utc = None
            quota.detail = "部分模型组额度为零，请按模型组选择。\n" + quota.detail
    return quota


def _grok(result, now):
    cfg = _object(result.get("config"))
    if not cfg:
        raise QuotaUnavailable("Grok 未返回订阅周期额度。可在客户端输入 /usage 查看。")
    period = _object(cfg.get("currentPeriod"))
    period_type = period.get("type")
    label = "周额度" if period_type == "USAGE_PERIOD_TYPE_WEEKLY" else (
        "月额度" if period_type == "USAGE_PERIOD_TYPE_MONTHLY" else "当前周期")
    # The protobuf Cent message encodes zero as an empty object. An absent
    # message means the provider did not supply an amount.
    def cents(value):
        if not isinstance(value, dict):
            return None
        return 0 if not value else _number(value.get("val"))
    windows = []
    reset = _timestamp(period.get("end") or cfg.get("billingPeriodEnd"))
    if cfg.get("creditUsagePercent") is not None:
        windows.append(_used(label, cfg["creditUsagePercent"], reset))
    else:
        limit, used = cents(cfg.get("monthlyLimit")), cents(cfg.get("used"))
        if limit is not None and used is not None and 0 <= used <= limit and limit > 0:
            windows.append(_used("月额度", 100 * (used / limit), reset))
    prepaid = cents(cfg.get("prepaidBalance"))
    note = f"另有预付余额 USD {prepaid / 100:.2f}" if prepaid is not None and prepaid >= 0 else ""
    return _summarize(SOURCES["grok-cli"], windows, now, now, note)


def _hermes(data, now):
    observed, provider = _timestamp(data.get("fetched_at")), data.get("provider")
    if not observed or not isinstance(provider, str) or not provider or data.get("unavailable_reason"):
        raise QuotaUnavailable("Hermes 当前配置的供应商未返回账户额度，请检查供应商设置和网络。")
    # Hermes may also report token spend or model-only windows in the same payload.
    shared_names = {"openai-codex": {"Session", "Weekly"}, "anthropic": {"Current session", "Current week"},
                    "openrouter": {"API key quota"}}.get(provider, set())
    windows = []
    for w in map(_object, _items(data.get("windows"))):
        name = _label(w.get("label"))
        windows.append(_used(name, w.get("used_percent"), _timestamp(w.get("resets_at")), name in shared_names))
    note = "当前供应商 " + _label(provider)
    for line in _items(data.get("details")):
        m = re.fullmatch(r"Credits balance: (\$\d+(?:\.\d+)?|unlimited)", str(line))
        if m:
            note += " · 账户余额 " + m[1]
    if not windows:
        note += " · 供应商未提供剩余百分比。"
    return _summarize(SOURCES["hermes-cli"], windows, observed, now, note)


_GEMINI_PANEL = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$apps = @(Get-Process -Name Gemini -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 })
if ($apps.Count -ne 1) { return }
$app = $apps[0]
if ($app.MainModule.FileVersionInfo.CompanyName -ne 'Google LLC') { return }
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1')
$sig = Get-AuthenticodeSignature -LiteralPath $app.Path
if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch '(^|,\s*)CN=Google LLC(,|$)') { return }
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle($app.MainWindowHandle)
$sub = [System.Windows.Automation.TreeScope]::Subtree
$type = [System.Windows.Automation.AutomationElement]::ControlTypeProperty
$name = [System.Windows.Automation.AutomationElement]::NameProperty
function Named($s) { New-Object System.Windows.Automation.PropertyCondition($name, $s, [System.Windows.Automation.PropertyConditionFlags]::IgnoreCase) }
function Kind($c) { New-Object System.Windows.Automation.PropertyCondition($type, $c) }
$title = @($root.FindAll($sub, (Named '用量限额'))) + @($root.FindAll($sub, (Named 'Usage limits')))
if ($title.Count -ne 1 -or $title[0].Current.ControlType -ne [System.Windows.Automation.ControlType]::Text) { return }
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$heading = $walker.GetParent($title[0])
$panel = $walker.GetParent($heading)
if ($null -eq $panel -or $panel.Current.ClassName -notmatch '(?:^|\s)route-island-host(?:\s|$)') { return }
$lists = @($panel.FindAll($sub, (Kind ([System.Windows.Automation.ControlType]::List))))
$rows = @()
foreach ($list in $lists) {
    if ($title[0].Current.Name -eq '用量限额' -and $list.Current.Name -ne '用量周期') { continue }
    $items = @($list.FindAll([System.Windows.Automation.TreeScope]::Children, (Kind ([System.Windows.Automation.ControlType]::ListItem))) | ForEach-Object { $_.Current.Name })
    if ($items.Count -ne 2) { continue }
    $current = @($items | Where-Object { $_ -match '^(当前用量|Current usage)' })
    $weekly = @($items | Where-Object { $_ -match '^(每周限额|Weekly limit)' })
    if ($current.Count -eq 1 -and $weekly.Count -eq 1) {
        if ($rows.Count -ne 0) { return }
        $rows = $items
    }
}
$age = @($heading.FindAll($sub, (Kind ([System.Windows.Automation.ControlType]::Text))) | ForEach-Object { $_.Current.Name } | Where-Object { $_ -match '^(刚刚更新|\d+\s*(秒|分钟|小时|天)前更新|(?:last\s+)?updated\s+.{1,60})$' })
if ($age.Count -eq 1 -and $rows.Count -eq 2) {
    $instance = @($app.Id, $app.MainWindowHandle.ToInt64(), $app.StartTime.ToUniversalTime().Ticks)
    [pscustomobject]@{age = $age[0]; rows = $rows; instance = $instance} | ConvertTo-Json -Compress
}
"""


def _gemini_reset(text, observed):
    match = re.fullmatch(r"(?:(\d{1,2})月(\d{1,2})日)?\s*(\d{1,2}):(\d{2})", text)
    if not match:
        return None
    month, day, hour, minute = map(lambda v: int(v) if v else None, match.groups())
    local = observed.astimezone().replace(tzinfo=None)
    try:
        if month is None:
            # Gemini omits the date on same-day resets. A same-day time already past
            # could be an old reading; do not invent tomorrow's capacity.
            nearest = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        else:
            dates = []
            for year in range(local.year - 1, local.year + 2):
                try:
                    dates.append(datetime(year, month, day, hour, minute))
                except ValueError:
                    pass
            nearest = min(dates, key=lambda dt: abs(dt - local))
        return nearest.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        return None


_AGE_UNITS = {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}
_EN_AGE_UNITS = {"second": "秒", "sec": "秒", "minute": "分钟", "min": "分钟",
                 "hour": "小时", "hr": "小时", "day": "天"}
_MONTH_WORDS = "january february march april may june july august september october november december".split()
_EN_MONTH = {label: index for index, full in enumerate(_MONTH_WORDS, 1) for label in (full, full[:3])}
_EN_MONTH["sept"] = 9
_PANEL_PERCENT = r"([0-9]+(?:\.[0-9]+)?)"
_EN_USED = re.compile(_PANEL_PERCENT + r"%\s*used", re.I)
_EN_LABELS = {"current usage": "当前用量", "weekly limit": "每周限额"}
_EN_DATE = re.compile(r"(?:([a-z]{3,9})\.?\s+(\d{1,2})|(\d{1,2})\s+([a-z]{3,9})\.?)"
                      r"(?:,\s*(?:at\s+)?|\s+(?:at\s+)?)", re.I)


def _gemini_age(age):
    """Return a conservative age interval plus a language-neutral internal label."""
    if not isinstance(age, str):
        raise QuotaUnavailable("Gemini 面板未提供可核实的更新时间。")
    english = re.fullmatch(r"(?:last\s+)?updated\s+(.+)", age.strip(), re.I)
    if age == "刚刚更新" or (english and english[1].casefold() == "just now"):
        return 0, 60, "刚刚更新"
    if english:
        match = re.fullmatch(r"(\d{1,4}|an?)\s+(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)\s+ago",
                             english[1], re.I)
        if match:
            amount = int(match[1]) if match[1].isdigit() else 1
            unit = _EN_AGE_UNITS[match[2].lower().removesuffix("s")]
    else:
        match = re.fullmatch(r"(\d{1,4})\s*(秒|分钟|小时|天)前更新", age)
        if match:
            amount, unit = int(match[1]), match[2]
    if not match:
        raise QuotaUnavailable("Gemini 面板未提供可核实的更新时间。")
    seconds = _AGE_UNITS[unit]
    return amount * seconds, (amount + 1) * seconds, f"{amount} {unit}前更新"


def _english_panel_reset(value):
    """Normalize the displayed local date/time without guessing a missing date or year."""
    value = value.strip()
    date = _EN_DATE.match(value)
    prefix = ""
    if date:
        month = _EN_MONTH.get((date[1] or date[4]).lower())
        if month is None:
            return None
        day = int(date[2] or date[3])
        prefix = f"{month}月{day}日"
        value = value[date.end():]
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?:\s*([ap])\.?m\.?)?", value, re.I)
    if not match:
        return None
    hour, minute = int(match[1]), int(match[2])
    if match[3]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if match[3].lower() == "p" else 0)
    if hour > 23 or minute > 59:
        return None
    return f"{prefix}{hour}:{minute:02}"


def _gemini_row(row):
    if not isinstance(row, str) or len(row) > 150:
        return None
    for label in _EN_LABELS.values():
        if row.startswith(label):
            used = re.search(r"已使用\s*" + _PANEL_PERCENT + "%", row)
            reset = re.search(r"重置时间[：:]\s*((?:\d{1,2}月\d{1,2}日)?\s*\d{1,2}:\d{2})", row)
            return (label, _percent(used[1]), reset[1].strip()) if used and reset else None
    label = re.match(r"(current usage|weekly limit)", row, re.I)
    if not label:
        return None
    # UI Automation can concatenate sibling text without spaces. Remove exactly
    # one percentage and parse the entire remaining reset, in either field order.
    body = row[label.end():].strip()
    used = _EN_USED.match(body)
    if used:
        reset_text = body[used.end():]
    else:
        # Match the reset clock first to disambiguate "17:401% used".
        split = re.fullmatch(r"(.+?\d{1,2}:\d{2}(?:\s*[ap]\.?m\.?)?)\s*(" + _EN_USED.pattern + r")", body, re.I)
        if not split:
            return None
        reset_text = split[1]
        used = _EN_USED.fullmatch(split[2])
    reset = re.fullmatch(r"\s*resets(?:\s+at)?\s*:?\s*(.+)", reset_text, re.I)
    value = _english_panel_reset(reset[1]) if reset else None
    return (_EN_LABELS[label[1].lower()], _percent(used[1]), value) if value else None


class _PanelClock:
    """A background window can freeze its relative-age label for many minutes."""
    def __init__(self):
        self._lock = threading.Lock()
        self._snapshot = None
        self._last_wall = None
        self._last_age_lower = 0
        self._observed = None

    def observe(self, instance, values, lower, upper, now):
        if (not isinstance(instance, list) or len(instance) != 3
                or any(type(value) is not int or value <= 0 for value in instance)):
            return None
        signature = (tuple(instance), tuple(sorted(values)))
        candidate = now - timedelta(seconds=upper)
        with self._lock:
            if self._last_wall and now < self._last_wall:
                return None
            # A lower *non-overlapping* age interval is evidence the panel was
            # updated. Merely alternating "just now" and "one minute ago" isn't.
            if signature != self._snapshot or upper < self._last_age_lower:
                self._observed = candidate
            else:
                self._observed = min(self._observed, candidate)
            self._snapshot = signature
            self._last_age_lower = lower
            self._last_wall = now
            return self._observed


_GEMINI_CLOCK = _PanelClock()


def _gemini_desktop(data, now, panel_clock=None):
    lower, upper, age = _gemini_age(data.get("age"))
    values = [value for row in _items(data.get("rows")) if (value := _gemini_row(row))]
    if len(values) != 2 or len({name for name, used, reset in values}) != 2:
        raise QuotaUnavailable("Gemini 桌面面板未同时显示当前用量和每周限额。")
    # Use the oldest end of the displayed interval. Only the product's active
    # reader can also compare consecutive observations of the same signed window.
    reported = now - timedelta(seconds=upper)
    observed = panel_clock.observe(data.get("instance"), values, lower, upper, now) if panel_clock else reported
    windows = []
    for name, used, reset in values:
        deadline = _gemini_reset(reset, observed or reported)
        windows.append(_used(name, used if deadline is not None else None, deadline))
    quota = _summarize(SOURCES["gemini-desktop"], windows, observed or reported, now, "面板显示" + age + "。",
                       max_age=timedelta(minutes=15))
    if observed is None:
        quota.remaining_percent = quota.observed_utc = quota.expires_utc = quota.reset_utc = None
        quota.detail = "系统时间或用量窗口身份无法核实，等待新读数。\n" + quota.detail
    elif observed + timedelta(seconds=2) < reported:
        quota.detail += "\n面板更新状态未前进，沿用首次核实的观测时间。"
    return quota


def parse_quota(provider_id, report, now, model_name=None, *, panel_clock=None):
    if not isinstance(report, dict):
        raise QuotaUnavailable("供应商返回了无法识别的额度格式。")
    if provider_id == "antigravity-cli":
        return _antigravity(report, now, model_name)
    if provider_id == "gemini-desktop":
        return _gemini_desktop(report, now, panel_clock)
    return {"codex-cli": _codex, "claude-cli": _claude, "grok-cli": _grok, "hermes-cli": _hermes}[provider_id](report, now)


def _rpc(exe, codex, options):
    """Initialize first, then make exactly one read-only request with a shared deadline."""
    args = ["app-server", "--listen", "stdio://"] if codex else ["agent", "stdio"]
    process = subprocess.Popen([exe, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, **options)
    replies = queue.Queue(maxsize=130)
    def drain():
        try:
            # Bound frames as well as their sizes. Each adapter expects two matching replies.
            received = 0
            for _ in range(128):
                line = process.stdout.readline(MAX_BYTES + 1)
                received += len(line)
                if not line or len(line) > MAX_BYTES or received > 2 * MAX_BYTES:
                    break
                replies.put_nowait(json.loads(line))
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            replies.put_nowait(None)
    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    deadline = time.monotonic() + TIMEOUT
    def send(method, params, request_id=None):
        frame = {"method": method, "params": params}
        if not codex:
            frame["jsonrpc"] = "2.0"
        if request_id is not None:
            frame["id"] = request_id
        process.stdin.write(json.dumps(frame, separators=(",", ":")).encode() + b"\n")
        process.stdin.flush()
        if request_id is None:
            return
        while True:
            try:
                response = replies.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError from None
            if response is None:
                raise QuotaUnavailable("CLI 未返回额度协议响应。")
            if not isinstance(response, dict) or type(response.get("id")) is not int or response["id"] != request_id:
                continue
            if not isinstance(response.get("result"), dict):
                raise QuotaUnavailable("CLI 未能读取当前账号额度。可在对应客户端查看。")
            return response["result"]
    try:
        info = {"name": "modelrelay", "version": "1"}
        if codex:
            send("initialize", {"clientInfo": {**info, "title": "ModelRelay"}}, 0)
            send("initialized", {})
            return send("account/rateLimits/read", {}, 1)
        send("initialize", {"protocolVersion": 1, "clientCapabilities": {}, "clientInfo": info}, 0)
        return send("_x.ai/billing", {}, 1)
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            # Only our newly launched process tree may be terminated.
            if os.name == "nt":
                from providers import _kill_tree
                _kill_tree(process)
            else:
                process.kill()
            process.wait(timeout=3)
        thread.join(timeout=0.2)
        if not thread.is_alive():
            process.stdout.close()


def _fetch(endpoint):
    from providers import read_cli_output

    env = os.environ.copy()
    workdir = os.environ.get("LOCALAPPDATA") or None
    if endpoint.id == "gemini-desktop":
        exe = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        try:
            text = read_cli_output([exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _GEMINI_PANEL],
                                   timeout=TIMEOUT, workdir=workdir)
            if len(text) > 4096:
                raise ValueError
            return json.loads(text)
        except (RuntimeError, ValueError):
            raise QuotaUnavailable("请打开 Gemini 桌面设置中的“用量限额”页，再刷新。") from None
    if endpoint.id in ("codex-cli", "grok-cli"):
        options = {"shell": False, "cwd": workdir, "env": env, "stderr": subprocess.DEVNULL,
                   "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        return _rpc(endpoint.launch_target, endpoint.id == "codex-cli", options)
    args = ["usage", "--json"]
    if endpoint.id == "claude-cli":
        env.update(TZ="UTC", LC_ALL="en_US.UTF-8")
        args = ["--safe-mode", "-p", "--no-session-persistence", "--strict-mcp-config", "--tools", "",
                "--permission-mode", "dontAsk", "--output-format", "json", "--", "/usage"]
    started = time.monotonic()
    try:
        text = read_cli_output([endpoint.launch_target, *args], timeout=TIMEOUT, workdir=workdir, env=env)
    except RuntimeError:
        if endpoint.id == "hermes-cli":
            raise QuotaUnavailable("Hermes 当前配置的供应商未返回账户限额，可在该供应商的账户页核对。") from None
        raise QuotaUnavailable("CLI 未返回账户额度。可在对应客户端查看。") from None
    if len(text) > MAX_BYTES:
        raise QuotaUnavailable("CLI 返回的额度报告过长。")
    report = json.loads(text)
    if endpoint.id == "claude-cli" and isinstance(report, dict):
        report.pop("_modelrelay_selected_model", None)
        scoped = any(m[2] and m[2].casefold() != "all models" for m in _claude_lines(report))
        remaining = TIMEOUT - (time.monotonic() - started)
        if scoped and remaining > 0:
            # '/model' with no argument is a local, read-only display command;
            # passing a model argument here would change the user's selection.
            try:
                raw = read_cli_output([endpoint.launch_target, *args[:-1], "/model"], timeout=remaining,
                                      workdir=workdir, env=env)
                result = _object(json.loads(raw))
                if result.get("is_error") is False and type(result.get("num_turns")) is int and result["num_turns"] == 0:
                    match = _CLAUDE_MODEL.search(str(result.get("result") or ""))
                    if match and _claude_family(match[1]):
                        report["_modelrelay_selected_model"] = match[1]
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass  # Shared window details still have independent provenance.
    return report


def read(endpoints: list[Endpoint]) -> dict[str, Quota]:
    """Return one fresh reading per available adapter; model siblings share one API call."""
    models = [e for e in endpoints if e.available and e.id.startswith("antigravity-cli:")]
    def capture(endpoint):
        # Only model entries dispatched by this CLI can share its protocol result.
        siblings = []
        if endpoint.id == "antigravity-cli":
            target = os.path.normcase(endpoint.launch_target)
            siblings = [e for e in models if os.path.normcase(e.launch_target) == target]
        try:
            data = _fetch(endpoint)
            now = datetime.now(UTC)
            readings = {endpoint.id: parse_quota(endpoint.id, data, now, panel_clock=_GEMINI_CLOCK)}
            if siblings:
                from providers import antigravity_quota_label
                for model in siblings:
                    name = antigravity_quota_label(model)
                    if name:
                        readings[model.id] = parse_quota(endpoint.id, data, now, name)
            return readings
        except (TimeoutError, subprocess.TimeoutExpired):
            detail = "额度查询超时，可稍后刷新。"
        except QuotaUnavailable as exc:
            detail = str(exc)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, subprocess.SubprocessError):
            detail = "CLI 未返回可核实的账户额度，请在对应客户端查看。"
        # Explicit failure evidence allows the router to retain a previously
        # verified model-specific zero until its original expiry or reset.
        return {e.id: Quota(source=SOURCES[endpoint.id], detail=detail) for e in (endpoint, *siblings)}
    available = [e for e in endpoints if e.available and e.id in SOURCES]
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        return {key: quota for readings in pool.map(capture, available) for key, quota in readings.items()}
