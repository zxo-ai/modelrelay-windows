"""Task records and the optional on-disk history of recent tasks."""

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from dispatcher import Attempt
from providers import TruncatedResponse

LIMIT = 200
_TEXT_CAP = 400_000
_FILE_CAP = 64 * 1024 * 1024


@dataclass
class Record:
    name: str
    target_id: str
    channel: str
    task: str
    domain: str
    when: str
    state: str
    result: str = ""
    copied: bool = False
    conversation_id: str = ""
    model: str = ""
    reason: str = ""
    manual: bool = False
    quota_source: str = ""
    quota_time: str = ""
    date: str = ""
    mode: str = "问答"
    workdir: str = ""
    attempts: list = field(default_factory=list)

    def to_dict(self):
        data = {k: getattr(self, k) for k in self.__dataclass_fields__ if k not in ("result", "attempts")}
        result = self.result or ""
        data["truncated"] = isinstance(result, TruncatedResponse)
        if data["truncated"]:
            result = str(result)[:-len(TruncatedResponse.notice) - 1]
        data["task"] = self.task[:_TEXT_CAP]
        data["result"] = str(result)[:_TEXT_CAP]
        data["attempts"] = [a.to_dict() for a in self.attempts]
        return data

    @classmethod
    def from_dict(cls, data):
        text = {k: str(data.get(k, "")) for k in ("name", "target_id", "channel", "task", "domain", "when", "state",
                                                  "conversation_id", "model", "reason", "quota_source",
                                                  "quota_time", "date", "mode", "workdir")}
        if not text["task"] or not text["name"]:
            raise ValueError("incomplete record")
        if text["state"] in ("执行中", "正在打开"):
            text["state"] = "已中断"
        result = str(data.get("result", ""))
        record = cls(**text, result=TruncatedResponse(result) if data.get("truncated") else result,
                     copied=bool(data.get("copied")), manual=bool(data.get("manual")))
        record.mode = record.mode if record.mode in ("问答", "执行") else "问答"
        record.attempts = [Attempt.from_dict(a) for a in data.get("attempts", []) if isinstance(a, dict)][:10]
        return record


class HistoryStore:
    """Recent tasks kept on this computer only. Writes replace the file atomically."""

    def __init__(self, path):
        self.path = Path(path)

    def load(self) -> list[Record]:
        try:
            if self.path.stat().st_size > _FILE_CAP:
                return []
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError, RecursionError):
            return []
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("tasks"), list):
            return []
        records = []
        for item in data["tasks"][-LIMIT:]:
            try:
                records.append(Record.from_dict(item))
            except (ValueError, TypeError, AttributeError, KeyError):
                continue
        return records

    def save(self, records):
        payload = {"version": 1, "tasks": [r.to_dict() for r in records[-LIMIT:]]}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stage = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False, dir=self.path.parent,
                                             prefix="history-", suffix=".tmp") as stream:
                stage = Path(stream.name)
                json.dump(payload, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stage, self.path)
            stage = None
        finally:
            if stage is not None:
                stage.unlink(missing_ok=True)

    def clear(self):
        self.path.unlink(missing_ok=True)
