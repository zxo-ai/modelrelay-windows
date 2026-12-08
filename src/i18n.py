"""Translate interface labels and application-generated diagnostics for display."""
import provider_text
import quota_text
import ui_text


def tr(text: str, language: str) -> str:
    if language == "zh" or not text:
        return text
    for translate in (ui_text.translate, provider_text.translate, quota_text.translate):
        translated = translate(text)
        if translated is not None:
            return translated
    # A diagnostic can contain separate lines produced by different adapters.
    if "\n" in text:
        return "\n".join(tr(line, language) for line in text.split("\n"))
    return text
