"""Local routing and per-entry preferences. Task text is never persisted here."""
import json
import math
import os
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock, RLock

import domain
import profiles
from models import Choice, Endpoint, Quota, percent_text

# Saved routing options. Unknown or malformed values fall back to these defaults.
DEFAULT_SETTINGS = {"direct_only": True, "auto_fallback": True, "save_history": True, "workdir": ""}


class Router:
    def __init__(self, settings_path=None, clock=None, discover=None, read_quotas=None):
        self._path = Path(settings_path) if settings_path is not None else (
            Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ZXO" / "ModelRelay" / "preferences.json"
        )
        self._now = clock or (lambda: datetime.now(UTC))
        self._discover = discover
        self._read_quotas = read_quotas
        self._gate = RLock()
        self._refresh_gate = Lock()
        self._found: dict[str, Endpoint] = {}
        self._quotas: dict[str, Quota] = {}
        self._failures: dict[str, datetime] = {}
        self._manual = {}
        self._strengths = {}
        self._stats = {}
        self._settings = dict(DEFAULT_SETTINGS)
        self._language = "en"
        self._load()

    @property
    def data_dir(self) -> Path:
        return self._path.parent

    @property
    def language(self) -> str:
        with self._gate:
            return self._language

    def set_language(self, language: str):
        if language not in ("en", "zh"):
            raise ValueError("Unsupported interface language.")
        with self._gate:
            if language != self._language:
                self._save(self._manual, self._strengths, language)

    @property
    def endpoints(self) -> list[Endpoint]:
        with self._gate:
            return [self._profile(e) for e in self._found.values()]

    def refresh(self):
        # Provider calls run outside the state lock so the GUI can continue to display its last snapshot.
        import providers
        import quota_reader
        with self._refresh_gate:
            endpoints = (self._discover or providers.discover)()
            readings = (self._read_quotas or quota_reader.read)(endpoints)
            with self._gate:
                now = self._now()
                for e in endpoints:
                    latest = readings.get(e.id)
                    previous = self._quotas.get(e.id)
                    old_entry = self._found.get(e.id)
                    if (not e.available or old_entry is None or old_entry.launch_target != e.launch_target
                            or previous is None or previous.remaining_percent != 0 or latest is None
                            or latest.remaining_percent is not None or latest.observed_utc is not None):
                        continue
                    if previous.expires_utc and previous.expires_utc > now and (
                            previous.reset_utc is None or previous.reset_utc > now):
                        # A probe failure cannot undo a still-valid zero or extend its original lifetime.
                        readings[e.id] = replace(previous, detail="本次刷新未取得新读数，沿用上次核实的零额度。\n"
                                                 + latest.detail)
                self._found = {e.id: e for e in endpoints}
                self._quotas = readings

    def _profile(self, e: Endpoint) -> Endpoint:
        return replace(e, strengths=self._strengths.get(e.id) or profiles.default_strengths(e))

    def setting(self, name: str):
        with self._gate:
            return self._settings[name]

    def set_setting(self, name: str, value):
        if name not in DEFAULT_SETTINGS or type(value) is not type(DEFAULT_SETTINGS[name]):
            raise ValueError("无效的设置。")
        with self._gate:
            if self._settings[name] != value:
                self._save(self._manual, self._strengths, settings={**self._settings, name: value})

    def record_outcome(self, id: str, succeeded: bool, seconds: float | None = None):
        """Learn from one finished attempt. Only counts and durations are kept, never task text."""
        if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
            seconds = None
        with self._gate:
            old = self._stats.get(id, {})
            entry = {**({"hold": old["hold"]} if "hold" in old and not succeeded else {}),
                "ok": round(old.get("ok", 0.0) * 0.85 + (1 if succeeded else 0), 4),
                "fail": round(old.get("fail", 0.0) * 0.85 + (0 if succeeded else 1), 4),
                "runs": old.get("runs", 0) + 1,
                "last": self._now().isoformat(),
            }
            secs = old.get("secs")
            if succeeded and seconds is not None:
                secs = seconds if secs is None else secs * 0.7 + seconds * 0.3
            if secs is not None:
                entry["secs"] = round(secs, 1)
            if succeeded:
                self._failures.pop(id, None)  # It works again, so any hold or recent-failure penalty ends.
            stats = dict(self._stats)
            stats[id] = entry
            if len(stats) > 300:
                for stale in sorted(stats, key=lambda k: stats[k].get("last", ""))[:len(stats) - 300]:
                    stats.pop(stale)
            self._save(self._manual, self._strengths, stats=stats)

    def stats(self, id: str) -> dict:
        with self._gate:
            return dict(self._stats.get(id, {}))

    def has_manual(self, id: str) -> bool:
        with self._gate:
            return id in self._manual

    def get_strengths(self, id: str) -> tuple[str, ...]:
        with self._gate:
            return self._profile(self._found[id]).strengths

    def set_strengths(self, id: str, strengths):
        with self._gate:
            if id not in self._found:
                raise ValueError("该入口已不存在，请刷新。")
            updated = dict(self._strengths)
            if strengths is not None and not tuple(strengths):
                raise ValueError("请至少选择一个擅长领域。")
            if strengths is None:
                updated.pop(id, None)
            else:
                values = tuple(dict.fromkeys(strengths))
                if any(s not in domain.KEYS for s in values):
                    raise ValueError("未知任务领域。")
                updated[id] = values
            self._save(self._manual, updated)

    def set_manual(self, id: str, percent: float, valid_hours: int):
        if not isinstance(percent, (float, int)) or not math.isfinite(percent) or not 0 <= percent <= 100:
            raise ValueError("剩余百分比必须在 0 到 100 之间。")
        if not isinstance(valid_hours, int) or not 1 <= valid_hours <= 168:
            raise ValueError("有效期必须为 1 到 168 个小时。")
        with self._gate:
            if id not in self._found:
                raise ValueError("该入口已不存在，请刷新。")
            now = self._now()
            updated = self._manual.copy()
            updated[id] = {"remaining": percent, "observed": now.isoformat(),
                           "expires": (now + timedelta(hours=valid_hours)).isoformat()}
            self._save(updated, self._strengths)

    def clear_manual(self, id: str):
        with self._gate:
            if id in self._manual:
                updated = self._manual.copy()
                updated.pop(id)
                self._save(updated, self._strengths)

    def _load(self):
        try:
            if self._path.stat().st_size > 512 * 1024:
                return
            data = json.loads(self._path.read_text("utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1:
                return
            if data.get("language") in ("en", "zh"):
                self._language = data["language"]
            for key, entry in data.get("manual", {}).items():
                try:
                    self._parse_manual(entry)
                    self._manual[key] = entry
                except (ValueError, TypeError, KeyError, OverflowError):
                    continue
            self._strengths = {k: tuple(dict.fromkeys(v)) for k, v in data.get("strengths", {}).items()
                               if isinstance(v, list) and v and all(s in domain.KEYS for s in v)}
            settings = data.get("settings", {})
            if isinstance(settings, dict):
                for key, default in DEFAULT_SETTINGS.items():
                    if type(settings.get(key)) is type(default):
                        self._settings[key] = settings[key]
            stats = data.get("stats", {})
            if isinstance(stats, dict):
                for key, entry in list(stats.items())[:300]:
                    if (isinstance(entry, dict) and all(isinstance(entry.get(n, 0), (int, float))
                                                        and math.isfinite(entry.get(n, 0)) and entry.get(n, 0) >= 0
                                                        for n in ("ok", "fail", "runs", "secs"))):
                        self._stats[key] = {n: entry[n] for n in ("ok", "fail", "runs", "secs", "last", "hold")
                                            if n in entry}
                        try:
                            hold = datetime.fromisoformat(entry.get("hold", ""))
                            if hold.tzinfo is not None:
                                self._failures[key] = hold
                        except (TypeError, ValueError):
                            pass
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            pass

    def _save(self, manual, strengths, language=None, *, settings=None, stats=None):
        language = self._language if language is None else language
        settings = self._settings if settings is None else settings
        stats = self._stats if stats is None else stats
        # Version 1 readers ignore the added keys, so the file stays readable by 1.2.0.
        payload = {"version": 1, "manual": manual, "strengths": strengths, "language": language,
                   "settings": settings, "stats": stats}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        stage = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False, dir=self._path.parent) as stream:
                stage = Path(stream.name)
                json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stage, self._path)
            self._manual, self._strengths, self._language = manual, strengths, language
            self._settings, self._stats = settings, stats
        finally:
            if stage is not None:
                stage.unlink(missing_ok=True)

    @staticmethod
    def _parse_manual(entry) -> Quota:
        n = float(entry["remaining"])
        observed = datetime.fromisoformat(entry["observed"])
        expires = datetime.fromisoformat(entry["expires"])
        if not (0 <= n <= 100 and observed.tzinfo and expires.tzinfo and
                observed < expires <= observed + timedelta(hours=168)):
            raise ValueError("无效的手工记录。")
        return Quota(remaining_percent=n, source="手工记录", observed_utc=observed, expires_utc=expires,
                     detail="针对该入口手工填写；切换服务账号后需重新核对。")

    def _effective(self, id, now):
        official = self._quotas.get(id)
        manual = self._parse_manual(self._manual[id]) if id in self._manual else None
        for q in (official, manual):
            if q is None or q.remaining_percent is None or not 0 <= q.remaining_percent <= 100:
                continue
            observed = q.observed_utc
            if observed is not None and (observed.tzinfo is None or observed - now > timedelta(seconds=30)):
                continue
            if any(ts is not None and (ts.tzinfo is None or ts <= now) for ts in (q.expires_utc, q.reset_utc)):
                continue
            return q
        q = official or manual
        if q is None:
            return Quota(detail="暂无此入口的可核实读数，可手工记录。")
        if q.remaining_percent is None:
            return q
        return replace(q, remaining_percent=None, detail="读数不在当前有效时间内，请刷新或重新记录。")

    def get_quota(self, id: str) -> Quota:
        with self._gate:
            return self._effective(id, self._now())

    def report_failure(self, id: str, minutes: int = 5):
        """Lower an endpoint for a while. Holds longer than an hour, such as a retired account, persist."""
        with self._gate:
            until = self._now() + timedelta(minutes=minutes)
            self._failures[id] = max(until, self._failures.get(id, until))
            if minutes > 60:
                stats = dict(self._stats)
                stats[id] = {**stats.get(id, {}), "hold": self._failures[id].isoformat()}
                self._save(self._manual, self._strengths, stats=stats)

    def rank(self, selected_domain=None, prompt="", *, direct_first=False, execute=False) -> list[Choice]:
        """Rank every endpoint for one task. Each choice carries its score breakdown.

        direct_first keeps endpoints that answer inside ModelRelay ahead of manual handoffs.
        execute limits eligibility to agents that can edit files and run commands in a folder.
        """
        topic = selected_domain if selected_domain in domain.KEYS else domain.detect(prompt)
        with self._gate:
            choices = []
            now = self._now()
            for original in self._found.values():
                e = self._profile(original)
                q = self._effective(e.id, now)
                fit = profiles.fit(original, topic, self._strengths.get(e.id))
                parts = [("擅长度", round(fit * 0.5))]
                reason = ["适合" + topic if fit >= profiles.STRONG else "可承接" + topic + "任务"]
                n = q.remaining_percent
                if n is None:
                    reason.append("额度未知")
                    parts.append(("额度未知", 6))
                else:
                    reason.append("剩余 " + percent_text(n))
                    if n < 10:
                        parts.append(("额度将尽", -20))
                    else:
                        parts.append(("剩余额度", round(n * 0.2)))
                        if q.reset_utc is not None and q.reset_utc > now:
                            # Quota that resets soon with plenty left would otherwise go unused.
                            days = (q.reset_utc - now).total_seconds() / 86400
                            bonus = min(10, round(max(0.0, n / max(days, 0.25) - 15) / 3))
                            if bonus:
                                parts.append(("临近重置", bonus))
                                reason.append("临近重置")
                if e.can_execute:
                    parts.append(("可直接运行", 10))
                    reason.append("可直接运行")
                else:
                    reason.append("手动转交")
                st = self._stats.get(e.id)
                if st and st.get("runs", 0) >= 2:
                    ok, fail = st.get("ok", 0.0), st.get("fail", 0.0)
                    rate = (ok + 1) / (ok + fail + 2)
                    points = round((rate - 0.5) * 30)
                    if points:
                        parts.append(("成功率", points))
                    reason.append("成功率 " + percent_text(round(ok / max(ok + fail, 1e-9) * 100)))
                    secs = st.get("secs")
                    if secs is not None and (secs < 25 or secs > 240):
                        parts.append(("响应快" if secs < 25 else "响应慢", 3 if secs < 25 else -3))
                        reason.append("响应快" if secs < 25 else "响应慢")
                held = self._failures.get(e.id, now)
                if held > now + timedelta(hours=1):
                    parts.append(("账号不可用", -90))
                    reason.append("账号或客户端暂不可用，暂停推荐")
                elif held > now:
                    parts.append(("近期失败", -90))
                    reason.append("近期调用失败，已降低优先级")
                eligible = e.available and n != 0
                if not e.available:
                    reason.insert(0, "入口不可用")
                elif n == 0:
                    reason.insert(0, "额度已用完")
                elif execute and not (e.can_execute and e.can_act):
                    eligible = False
                    reason.insert(0, "不支持执行模式")
                choices.append(Choice(endpoint=e, quota=q, score=sum(p for _, p in parts), eligible=eligible,
                                      reason=" · ".join(reason), breakdown=tuple(parts)))
            return sorted(choices, key=lambda c: (not c.eligible, direct_first and not c.endpoint.can_execute,
                                                  -c.score, not c.endpoint.can_execute, c.endpoint.id))
