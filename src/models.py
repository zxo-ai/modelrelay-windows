"""Values shared by discovery, routing and the desktop window."""
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Endpoint:
    id: str
    name: str = ""
    vendor: str = ""
    channel: str = ""
    description: str = ""
    launch_target: str = ""
    strengths: tuple[str, ...] = ()
    available: bool = False
    can_execute: bool = False
    model: str = ""
    can_act: bool = False  # Supports execute mode: edits files and runs commands in a chosen folder.


@dataclass
class Quota:
    remaining_percent: float | None = None
    source: str = "暂无数据"
    detail: str = ""
    observed_utc: datetime | None = None
    reset_utc: datetime | None = None
    expires_utc: datetime | None = None


@dataclass
class Choice:
    endpoint: Endpoint
    quota: Quota = field(default_factory=Quota)
    reason: str = ""
    eligible: bool = True
    score: int = 0
    breakdown: tuple[tuple[str, int], ...] = ()


def percent_text(value: float | None) -> str:
    if value is None:
        return "未知"
    if 0 < value < 0.1:
        return "<0.1%"
    if 99.9 < value < 100:
        return ">99.9%"
    return f"{value:.1f}".rstrip("0").rstrip(".") + "%"
