"""Offline translation adapter using locally installed Argos packages."""
from __future__ import annotations


class TranslationUnavailable(RuntimeError):
    pass


def available_languages() -> list[str]:
    try:
        import argostranslate.translate as translate
        return sorted({language.code for language in translate.get_installed_languages()})
    except ImportError:
        return []


def translate_text(text: str, source: str, target: str) -> str:
    if not text.strip():
        return ""
    try:
        import argostranslate.translate as translate
    except ImportError as exc:
        raise TranslationUnavailable(
            "Offline translation engine is not installed. Install the optional Argos Translate package."
        ) from exc
    languages = {language.code: language for language in translate.get_installed_languages()}
    if source not in languages or target not in languages:
        raise TranslationUnavailable(
            f"Language pair {source} → {target} is not installed. Download the language packages while online."
        )
    try:
        return languages[source].get_translation(languages[target]).translate(text)
    except Exception as exc:
        raise TranslationUnavailable(f"No installed translation route for {source} → {target}: {exc}") from exc
