"""Middleware: сессия БД на апдейт, debounce и throttle (SPEC.md, §7.1–7.2).

- `DbSessionMiddleware` — сессия SQLAlchemy живёт в рамках одного апдейта
  и передаётся хендлерам в `data["session"]`; закрывается всегда (finally).
- `DebounceMiddleware` — 1.5 с на callback-кнопки флоу записи давления (`m:`):
  повторный тап той же кнопки игнорируется, ответ «Уже записываю…». Правка
  буфера калькулятора (цифры, «⌫», «C») и чекбоксы мультивыбора лекарств
  дебаунсом не защищаются — экран редактируется на каждое нажатие (§6.3).
- `ThrottleMiddleware` — не более одного действия в секунду на остальные
  callback'и: быстрые повторы игнорируются молча (снятие «часиков»).
- Каждый отброшенный тап и каждый ответ на callback, отклонённый Telegram
  («запрос устарел»), пишутся в лог с id пользователя и `callback_data`:
  без этого не понять, почему на телефоне «кнопка не реагирует» (2026-11-29).
- `DoctorUsernameMiddleware` — на каждое сообщение врача обновляет его
  `doctors.telegram_username`, если он сменился (§21, T10): по нему врача
  находят пациенты.

Время берётся из инжектируемого `clock` (по умолчанию `time.monotonic`) —
тесты управляют временем без sleep. Служебные словари живут в одном процессе
и используются только для защиты от двойных нажатий; записи старше окна
периодически выбрасываются (память не растёт).
"""
from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable, Optional

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message, TelegramObject
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot import texts

logger = logging.getLogger(__name__)


async def _safe_answer(event: CallbackQuery, text: Optional[str] = None) -> None:
    """Ответить на callback, не роняя диспетчер на устаревшем запросе.

    Ответ на callback живёт ~30 с: при запоздавшей обработке Telegram
    отклоняет его («query is too old») — это не ошибка сценария, а
    особенность протокола (найдено 2026-11-18: «бот в телефоне не
    отвечает»). Текст — по подсказке; без текста — только снять «часики».
    """
    try:
        if text:
            await event.answer(text)
        else:
            await event.answer()
    except TelegramBadRequest as error:
        # Диагностика «кнопка не реагирует»: ответ уже не примут (2026-11-29).
        logger.info(
            "Ответ на callback отклонён: user=%s data=%s (%s)",
            event.from_user.id,
            event.data,
            error,
        )

#: Окно debounce для кнопок флоу записи давления (секунды).
DEBOUNCE_SECONDS = 1.5

#: Окно общего throttle для остальных callback'ов (секунды).
THROTTLE_SECONDS = 1.0

#: Как часто чистить служебные словари от записей старше окна (секунды).
CLEANUP_INTERVAL = 60.0

#: Callback-префикс флоу записи давления (`m:key:5`, `m:cancel`, …).
FLOW_PREFIX = "m:"

#: Callback'и, пишущие в БД: debounce 1.5 с (§7.2; план 0.6.0, V2/V4/V5).
DEBOUNCE_EXACT = frozenset(
    {
        "m:key:ok",
        "m:fact:done",
        "m:med:done",
        "med:slots:done",
        "m:med:yes",
        "m:med:no",
        "add:time:now",
        "add:food:done",
    }
)
DEBOUNCE_PREFIXES = ("m:noremeasure:", "ev:save:", "add:sleep:", "d:pd:")

#: Правка буфера и чекбоксы — каждое нажатие (exempt, §6.3).
EXEMPT_PREFIXES = (
    "m:fact:pick:",
    "m:med:pick:",
    "med:slot:",
    "add:food:pick:",
    "d:pt:",
    "d:filt:",
)
#: Чтение (без записи в БД) — каждое нажатие.
EXEMPT_KEYS = frozenset({"ev:open", "ev:back"})


def callback_class(data: str) -> str:
    """Класс callback'а (§7.2, V2/V4/V5): `debounce` / `exempt` / `pass`.

    - `debounce` — пишущие в БД: повторный тап в окне 1.5 с игнорируется;
    - `exempt` — каждое нажатие (буфер калькулятора, чекбоксы, чтение);
    - `pass` — всё остальное, общий throttle 1 с.
    """
    if data in DEBOUNCE_EXACT or data.startswith(DEBOUNCE_PREFIXES):
        return "debounce"
    if data.startswith("ev:del:"):
        return "debounce" if data.endswith(":ok") else "exempt"
    if data.startswith("m:key:"):
        action = data[len("m:key:") :]
        return "exempt" if action.isdigit() or action in {"bksp", "clear"} else "pass"
    if data in EXEMPT_KEYS or data.startswith(EXEMPT_PREFIXES):
        return "exempt"
    return "pass"


#: Ключ сессии БД в data хендлеров.
SESSION_KEY = "session"

Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]


def _drop_stale(seen: dict[Any, float], now: float, ttl: float) -> None:
    """Выбросить записи старше `ttl`: они уже не подавят повтор.

    Вызывается не чаще `CLEANUP_INTERVAL` (см. классы ниже), между чистками
    словарь живёт без изменений.
    """
    cutoff = now - ttl
    for key in [key for key, stamp in seen.items() if stamp < cutoff]:
        del seen[key]


class DbSessionMiddleware(BaseMiddleware):
    """Сессия БД на каждый апдейт (SPEC.md, §7.1): одна сессия — один апдейт."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def __call__(
        self, handler: Handler, event: TelegramObject, data: dict[str, Any]
    ) -> Any:
        async with self._session_factory() as session:
            data[SESSION_KEY] = session
            return await handler(event, data)


def _debounce_exempt(callback_data: str) -> bool:
    """Действия без записи в БД: правка буфера, чекбоксы, чтение (§6.3, V2/V4/V5).

    Они обязаны срабатывать на каждое нажатие, поэтому из-под дебаунса выведены;
    защита от двойного нажатия нужна только действиям, которые сохраняют
    данные («Готово», «Сейчас», «Удалить», …).
    """
    return callback_class(callback_data) == "exempt"


class DebounceMiddleware(BaseMiddleware):
    """Защита от двойных тапов в флоу записи давления (SPEC.md, §7.2, п. 4).

    Окно считается по паре (пользователь, callback_data): игнорируется именно
    повторный тап той же кнопки, нажатия разных кнопок флоу не задерживаются.
    """

    def __init__(
        self,
        seconds: float = DEBOUNCE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._seconds = seconds
        self._clock = clock
        self._last_seen: dict[tuple[int, str], float] = {}
        self._last_cleanup = clock()

    async def __call__(
        self, handler: Handler, event: TelegramObject, data: dict[str, Any]
    ) -> Any:
        if (
            not isinstance(event, CallbackQuery)
            or not event.data
            or callback_class(event.data) != "debounce"
        ):
            return await handler(event, data)
        key = (event.from_user.id, event.data)
        now = self._clock()
        last = self._last_seen.get(key)
        if last is not None and now - last < self._seconds:
            logger.info(
                "Тап отброшен (debounce): user=%s data=%s", event.from_user.id, event.data
            )
            await _safe_answer(event, texts.DEBOUNCE_NOTICE)
            return None
        self._last_seen[key] = now
        if now - self._last_cleanup >= CLEANUP_INTERVAL:
            self._last_cleanup = now
            _drop_stale(self._last_seen, now, self._seconds)
        return await handler(event, data)


class ThrottleMiddleware(BaseMiddleware):
    """Общий throttle: не более одного действия в секунду на callback'и (§7.2).

    Превысившему лимит — видимая подсказка «Слишком часто…», не тишина:
    молчаливо съеденный тап на телефоне выглядит как «бот не отвечает»
    (найдено 2026-11-18).
    """

    def __init__(
        self,
        seconds: float = THROTTLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._seconds = seconds
        self._clock = clock
        self._last_seen: dict[int, float] = {}
        self._last_cleanup = clock()

    async def __call__(
        self, handler: Handler, event: TelegramObject, data: dict[str, Any]
    ) -> Any:
        if (
            not isinstance(event, CallbackQuery)
            or not event.data
            or callback_class(event.data) != "pass"
        ):
            return await handler(event, data)
        now = self._clock()
        last = self._last_seen.get(event.from_user.id)
        if last is not None and now - last < self._seconds:
            logger.info(
                "Тап отброшен (throttle): user=%s data=%s", event.from_user.id, event.data
            )
            await _safe_answer(event, texts.THROTTLE_NOTICE)  # «часики» + подсказка
            return None
        self._last_seen[event.from_user.id] = now
        if now - self._last_cleanup >= CLEANUP_INTERVAL:
            self._last_cleanup = now
            _drop_stale(self._last_seen, now, self._seconds)
        return await handler(event, data)


class DoctorUsernameMiddleware(BaseMiddleware):
    """Обновить username врача при каждом его сообщении (SPEC.md, §21, T10).

    Сначала чтение (врач ли это и сменился ли username) — запись только при
    расхождении, так что обычные сообщения пациентов БД не нагружают.
    Ошибка обновления не мешает обработке сообщения.
    """

    async def __call__(
        self, handler: Handler, event: TelegramObject, data: dict[str, Any]
    ) -> Any:
        session = data.get(SESSION_KEY)
        if isinstance(event, Message) and event.from_user is not None and session is not None:
            from bot.services import doctor as doctor_service

            try:
                await doctor_service.touch_username(
                    session, event.from_user.id, event.from_user.username
                )
            except Exception:  # noqa: BLE001 — сообщение важнее username
                await session.rollback()
        return await handler(event, data)


#: Команды, которые проверка согласия пропускает (§6.11): `/start` сам
#: показывает Б1, сторона врача и админка — со своими правилами.
_CONSENT_EXEMPT_COMMANDS = ("/start", "/iamdoctor", "/admin")

#: Callback'и, доступные без согласия: экран согласия, удаление аккаунта,
#: сторона врача (`doc:*`), админка (`adm:*`).
_CONSENT_EXEMPT_CALLBACKS = ("cons:", "doc:", "adm:")
_CONSENT_EXEMPT_EXACT = frozenset({"set:delete", "set:delete:ok"})


def _consent_exempt(event: TelegramObject) -> bool:
    """Апдейт, который проверка согласия пропускает без вопросов (§6.11)."""
    if isinstance(event, Message):
        command = (event.text or "").split(maxsplit=1)[0].split("@", 1)[0] if event.text else ""
        return command in _CONSENT_EXEMPT_COMMANDS
    if isinstance(event, CallbackQuery):
        data = event.data or ""
        return data in _CONSENT_EXEMPT_EXACT or data.startswith(_CONSENT_EXEMPT_CALLBACKS)
    return True


class ConsentMiddleware(BaseMiddleware):
    """Без действующего согласия пациент видит только экран согласия (§6.11).

    Блокирует апдейт, только если у отправителя есть строка `users` с
    `onboarded=1` и нет действующего основного согласия: новые пользователи
    и врачи без дневника обрабатываются `/start`. Согласие есть, но есть
    связи с врачом без согласия на этого врача (до 0.5.0) — экран Д4.
    На кнопку — всплывающая подсказка и экран новым сообщением, на
    сообщение — сразу экран.
    """

    async def __call__(
        self, handler: Handler, event: TelegramObject, data: dict[str, Any]
    ) -> Any:
        session = data.get(SESSION_KEY)
        from_user = getattr(event, "from_user", None)
        if session is None or from_user is None or _consent_exempt(event):
            return await handler(event, data)
        from bot.handlers import consent as consent_handlers
        from bot.services import consent as consent_service
        from bot.services import measurements as measurements_service

        user = await measurements_service.get_user(session, from_user.id)
        if user is None or not user.onboarded:
            return await handler(event, data)
        if not await consent_service.has_processing(session, user.id):
            screen = consent_handlers.consent_screen(existing=True)
            toast = texts.CONSENT_REQUIRED
        else:
            confirm = await consent_handlers.next_confirm(session, user.id)
            if confirm is None:
                return await self._with_prompt(handler, event, data, session, user.id)
            screen, toast = confirm, None
        state = data.get("state")
        if state is not None:
            await state.clear()
        text, markup = screen
        if isinstance(event, CallbackQuery):
            await event.answer(toast)
            if event.message is not None:
                await event.message.answer(
                    text, reply_markup=markup, link_preview_options=_no_preview()
                )
        else:
            await event.answer(text, reply_markup=markup, link_preview_options=_no_preview())  # type: ignore[union-attr]
        return None

    @staticmethod
    async def _with_prompt(
        handler: Handler, event: TelegramObject, data: dict[str, Any], session, user_id: int
    ) -> Any:
        """Действие выполняется как обычно; П7 (§6.12) — один раз, следом.

        Кнопки «Мои данные» (`prof:*`, `set:profile`) П7 не вызывают: человек
        уже занят своими данными.
        """
        from bot.handlers import consent as consent_handlers

        callback_data = event.data if isinstance(event, CallbackQuery) else ""
        if callback_data and (callback_data.startswith("prof:") or callback_data == "set:profile"):
            return await handler(event, data)
        prompt = await consent_handlers.take_prompt(session, user_id)
        result = await handler(event, data)
        if prompt is not None:
            await _send_prompt(event, prompt)
        return result


class TelegramNameMiddleware(BaseMiddleware):
    """Имя пациента из Telegram — врачу, пока данные не заполнены (§6.12, P7).

    Сначала чтение, запись — только у существующего пациента и только если
    имя сменилось. Ошибка не мешает обработке апдейта.
    """

    async def __call__(
        self, handler: Handler, event: TelegramObject, data: dict[str, Any]
    ) -> Any:
        session = data.get(SESSION_KEY)
        from_user = getattr(event, "from_user", None)
        if session is not None and from_user is not None:
            from bot.services import profile as profile_service

            try:
                await profile_service.touch_telegram_name(
                    session, from_user.id, from_user.first_name, from_user.last_name
                )
            except Exception:  # noqa: BLE001 — апдейт важнее имени
                await session.rollback()
        return await handler(event, data)


async def _send_prompt(event: TelegramObject, screen) -> None:
    """П7 не блокирует действие (§6.12): экран — отдельным сообщением после."""
    text, markup = screen
    target = event.message if isinstance(event, CallbackQuery) else event
    if target is not None:
        await target.answer(text, reply_markup=markup)  # type: ignore[union-attr]


def _no_preview():
    """Без превью ссылки на политику (экран согласия короткий)."""
    from bot.keyboards import NO_LINK_PREVIEW

    return NO_LINK_PREVIEW
