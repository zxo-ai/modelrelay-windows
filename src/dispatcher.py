"""Hand a task to ranked agents in turn until one of them answers."""

import time
from dataclasses import asdict, dataclass

MAX_ATTEMPTS = 3


@dataclass
class Attempt:
    endpoint_id: str
    name: str
    model: str = ""
    state: str = "执行中"
    detail: str = ""
    seconds: float = 0.0
    conversation_id: str = ""

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        fields = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        fields["seconds"] = float(fields.get("seconds") or 0)
        return cls(**{k: v if k == "seconds" else str(v) for k, v in fields.items()})


def handoff_note(previous: Attempt) -> str:
    """Context for the next agent in execute mode: the folder may already hold partial changes."""
    reason = (previous.detail or "").strip().splitlines()
    reason = reason[0][:300] if reason else "未返回结果"
    return ("[ModelRelay] 上一位智能体（" + previous.name + "）没有完成这个任务：" + reason +
            "。它可能已经修改了当前文件夹里的部分文件。请先检查文件夹的当前状态，再完成下面的任务。\n\n")


def relay(candidates, run, prompt, cancel, *, execute=False, max_attempts=MAX_ATTEMPTS,
          on_attempt=None, on_outcome=None, clock=time.monotonic):
    """Try candidates in order. Returns (answer or None, attempts, last exception or None).

    run(endpoint, text, cancel) performs one attempt. Cancellation stops the relay at once.
    on_attempt(endpoint, index) is called before each attempt and on_outcome(attempt) after it.
    """
    attempts, error = [], None
    for index, endpoint in enumerate(candidates[:max(1, max_attempts)]):
        if cancel.is_set():
            break
        if on_attempt:
            on_attempt(endpoint, index)
        text = prompt
        if execute and attempts:
            text = handoff_note(attempts[-1]) + prompt
        attempt = Attempt(endpoint.id, endpoint.name, endpoint.model)
        started = clock()
        try:
            answer = run(endpoint, text, cancel)
        except Exception as exc:  # Each vendor failure is recorded; the next agent may still succeed.
            attempt.seconds = round(clock() - started, 1)
            error = exc
            if cancel.is_set():
                attempt.state = "已取消"
                attempts.append(attempt)
                break
            attempt.state = "失败"
            attempt.detail = str(exc) or type(exc).__name__
            attempt.conversation_id = getattr(exc, "conversation_id", "") or ""
            attempts.append(attempt)
            if on_outcome:
                on_outcome(attempt)
            continue
        attempt.seconds = round(clock() - started, 1)
        if cancel.is_set():
            attempt.state = "已取消"
            attempts.append(attempt)
            break
        attempt.state = "已完成"
        attempts.append(attempt)
        if on_outcome:
            on_outcome(attempt)
        return answer, attempts, None
    return None, attempts, error
