"""Default capability profiles for routing.

Each known model family gets a 0-100 fit score per task category, in the order of
``domain.KEYS``. These are starting points drawn from each family's general reputation,
not measurements. The strengths a user saves for an endpoint replace its profile, and
recorded outcomes on this computer adjust the ranking over time.
"""

import domain

# 编程, 推理, 写作, 研究, 长文档, 通用
_FAMILIES = {
    "claude-opus": (95, 92, 95, 82, 93, 90),
    "claude": (93, 90, 94, 80, 91, 89),
    "claude-sonnet": (90, 86, 90, 78, 88, 86),
    "codex": (96, 90, 70, 72, 78, 78),
    "gpt": (88, 90, 86, 82, 82, 88),
    "gemini": (84, 88, 80, 92, 95, 86),
    "gemini-orchestrator": (88, 88, 78, 90, 90, 88),
    "antigravity": (90, 86, 76, 86, 88, 84),
    "grok": (78, 88, 76, 90, 76, 82),
    "hermes": (74, 78, 78, 82, 74, 86),
    "copilot": (90, 76, 62, 62, 66, 70),
    "kiro": (88, 74, 60, 62, 66, 68),
    "assistant": (68, 70, 80, 72, 70, 82),
    "local": (60, 58, 62, 50, 55, 66),
}
_ENTRY_FAMILY = {
    "codex": "codex", "chatgpt": "gpt", "claude": "claude", "gemini": "gemini", "antigravity": "antigravity",
    "hermes": "hermes", "copilot": "copilot", "mscopilot": "assistant", "grok": "grok", "grokbot": "grok",
    "kiro": "kiro", "amazonq": "kiro", "doubao": "assistant", "trae": "copilot", "ollama": "local",
}
CUSTOM_FIT, CUSTOM_OTHER = 88, 50
STRONG = 88


def family(endpoint) -> str | None:
    """Return the profile family for a discovered endpoint, or None for an unknown entry."""
    base = endpoint.id.split(":", 1)[0]
    entry = base.rsplit("-", 1)[0] if base.endswith(("-cli", "-desktop", "-web")) else ""
    if entry == "ollama":
        return "local"
    model = (endpoint.model or "").casefold()
    if model and entry in ("antigravity", "codex", "claude", "gemini", "grok", "hermes", "copilot"):
        if "opus" in model:
            return "claude-opus"
        if "sonnet" in model:
            return "claude-sonnet"
        if model.startswith("claude"):
            return "claude"
        if "orchestrator" in model:
            return "gemini-orchestrator"
        if model.startswith(("gemini", "gemma")):
            return "gemini"
        if "codex" in model:
            return "codex"
        if model.startswith(("gpt", "o3", "o4")):
            return "gpt"
        if model.startswith("grok"):
            return "grok"
    return _ENTRY_FAMILY.get(entry)


def fit(endpoint, topic: str, custom=None) -> int:
    """Fit score 0-100 for one task category. Saved strengths take precedence over the profile."""
    if custom is not None:
        return CUSTOM_FIT if topic in custom else CUSTOM_OTHER
    name = family(endpoint)
    if name is None:
        return CUSTOM_FIT if topic in endpoint.strengths else CUSTOM_OTHER
    return _FAMILIES[name][domain.KEYS.index(topic)]


def default_strengths(endpoint) -> tuple[str, ...]:
    """The categories a profile rates near its best, for display and as editing defaults."""
    name = family(endpoint)
    if name is None:
        return tuple(endpoint.strengths)
    scores = _FAMILIES[name]
    best = max(scores)
    ranked = sorted(range(len(scores)), key=lambda i: (-scores[i], i))
    return tuple(domain.KEYS[i] for i in ranked if scores[i] >= best - 6)[:3]
