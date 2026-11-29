"""Общие операции над экранами бота (SPEC.md, §7.2).

Ответ Telegram `Bad Request: message is not modified` означает, что новая
версия сообщения совпадает с текущей, — это повторный тап по уже показанной
кнопке, а не сбой. Раньше такая ошибка уходила в `on_error` алертом
«Что-то пошло не так…» и выглядела как «кнопка не работает» (найдено
2026-11-29: «в Telegram на Android кнопки иногда не реагируют»).

Обёртки ниже принимают только этот ответ; остальные `TelegramBadRequest`
пробрасываются и обрабатываются как прежде (алертом или своим фолбэком).
"""
from __future__ import annotations

from typing import Any, Awaitable

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message

#: Текст ответа Telegram, означающий «экран не изменился».
NOT_MODIFIED = "message is not modified"


async def _swallow_not_modified(operation: Awaitable[Any]) -> None:
    """Дождаться операции, проглотив только «message is not modified»."""
    try:
        await operation
    except TelegramBadRequest as error:
        if NOT_MODIFIED not in str(error):
            raise


async def safe_edit_text(message: Message, text: str, **kwargs: Any) -> None:
    """`edit_text`, где «message is not modified» — не ошибка (§7.2)."""
    await _swallow_not_modified(message.edit_text(text, **kwargs))


async def safe_edit_markup(message: Message, **kwargs: Any) -> None:
    """`edit_reply_markup`, где «message is not modified» — не ошибка (§7.2)."""
    await _swallow_not_modified(message.edit_reply_markup(**kwargs))


async def safe_edit_caption(message: Message, caption: str, **kwargs: Any) -> None:
    """`edit_caption`, где «message is not modified» — не ошибка (§7.2)."""
    await _swallow_not_modified(message.edit_caption(caption, **kwargs))
