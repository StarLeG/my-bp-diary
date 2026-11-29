"""Тесты общих обёрток экранов (bot/handlers/common.py, SPEC.md §7.2).

«message is not modified» — повторный тап по уже показанной кнопке, а не сбой
(найдено 2026-11-29: «в Telegram на Android кнопки иногда не реагируют»).
Остальные `TelegramBadRequest` обёртки пропускают наружу без изменений.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat, Message

from bot.handlers import common


def make_message() -> Message:
    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=1, type="private"),
    )


def bad_request(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method="editMessageText", message=text)


NOT_MODIFIED = "Bad Request: message is not modified: specified new message content is the same"
OTHER_ERROR = "Bad Request: message to edit not found"


class TestSafeEditText:
    async def test_passes_text_and_kwargs(self, mocker) -> None:
        edit = mocker.patch.object(Message, "edit_text", new_callable=mocker.AsyncMock)
        markup = object()
        await common.safe_edit_text(
            make_message(), "текст", reply_markup=markup, parse_mode="HTML"
        )
        edit.assert_awaited_once_with("текст", reply_markup=markup, parse_mode="HTML")

    async def test_not_modified_swallowed(self, mocker) -> None:
        mocker.patch.object(
            Message,
            "edit_text",
            new_callable=mocker.AsyncMock,
            side_effect=bad_request(NOT_MODIFIED),
        )
        await common.safe_edit_text(make_message(), "тот же экран")  # не бросает

    async def test_other_bad_request_raises(self, mocker) -> None:
        mocker.patch.object(
            Message,
            "edit_text",
            new_callable=mocker.AsyncMock,
            side_effect=bad_request(OTHER_ERROR),
        )
        with pytest.raises(TelegramBadRequest):
            await common.safe_edit_text(make_message(), "экран")


class TestSafeEditMarkup:
    async def test_swallows_not_modified(self, mocker) -> None:
        mocker.patch.object(
            Message,
            "edit_reply_markup",
            new_callable=mocker.AsyncMock,
            side_effect=bad_request(NOT_MODIFIED),
        )
        await common.safe_edit_markup(make_message(), reply_markup=None)

    async def test_other_bad_request_raises(self, mocker) -> None:
        mocker.patch.object(
            Message,
            "edit_reply_markup",
            new_callable=mocker.AsyncMock,
            side_effect=bad_request(OTHER_ERROR),
        )
        with pytest.raises(TelegramBadRequest):
            await common.safe_edit_markup(make_message(), reply_markup=None)


class TestSafeEditCaption:
    async def test_passes_caption_and_kwargs(self, mocker) -> None:
        edit = mocker.patch.object(Message, "edit_caption", new_callable=mocker.AsyncMock)
        await common.safe_edit_caption(make_message(), "подпись", parse_mode="HTML")
        edit.assert_awaited_once_with("подпись", parse_mode="HTML")

    async def test_swallows_not_modified(self, mocker) -> None:
        mocker.patch.object(
            Message,
            "edit_caption",
            new_callable=mocker.AsyncMock,
            side_effect=bad_request(NOT_MODIFIED),
        )
        await common.safe_edit_caption(make_message(), "подпись")

    async def test_other_bad_request_raises(self, mocker) -> None:
        mocker.patch.object(
            Message,
            "edit_caption",
            new_callable=mocker.AsyncMock,
            side_effect=bad_request(OTHER_ERROR),
        )
        with pytest.raises(TelegramBadRequest):
            await common.safe_edit_caption(make_message(), "подпись")
