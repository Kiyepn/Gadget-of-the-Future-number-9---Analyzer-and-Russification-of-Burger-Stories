# brain/translation_result.py
"""Отделение ошибки перевода от успешного текста (v1.7.0).

``llm_engine.translate`` исторически возвращает строку в обоих случаях: при
успехе — перевод, при ошибке — сообщение вида ``[Ошибка: ...]``. Это удобно
для старых вызовов, но заставляет main/лог/оверлей угадывать, что перед ними.
Здесь вводится ``TranslationError`` — подкласс ``str`` (поэтому все прежние
сравнения и тесты ``==`` работают), который явно помечает ошибку. Для
переводов-строк из внешних/тестовых ``translate`` дополнительно есть
``is_translation_error`` по префиксам.
"""

from __future__ import annotations

#: Префиксы сообщений об ошибках, которые возвращает llm_engine.translate.
ERROR_PREFIXES = ("[Ошибка", "[Модель не смогла")


class TranslationError(str):
    """Строка с ошибкой перевода; ``is_translation_error`` истинно."""

    is_translation_error = True


def is_translation_error(value):
    """True, если ``value`` — ошибка перевода, а не текст перевода."""
    if isinstance(value, TranslationError) or getattr(
        value, "is_translation_error", False
    ):
        return True
    if value is None:
        return False
    try:
        text = str(value).lstrip()
    except Exception:
        return False
    return text.startswith(ERROR_PREFIXES)
