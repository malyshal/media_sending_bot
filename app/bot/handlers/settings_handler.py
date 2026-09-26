from aiogram import Router, types, F, Bot
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery
from aiogram.types import CallbackQuery, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
import asyncio
import structlog

from app.db.session import async_session
from app.db.repositories.chat_repository import ChatRepository
from app.db.repositories.user_repository import UserRepository
from app.db.repositories.post_repository import PostRepository
from app.queue.api_queue import APIQueue
from app.joyreactor.client import JoyReactorClient
from app.bot.states import ChatSettingsStates
from app.services.scheduler_service import VALID_MODES
from app.bot.menu import home_back_button, md_escape
from app.bot.console import (render_callback, render_message, prompt_input, delete_user_message,
                            reset_state_keep_console, send_ephemeral)

logger = structlog.get_logger()
router = Router()

from app.bot.timezones import TIMEZONES, PAGE_SIZE


def _safe_schedule(schedule: str) -> str:
    # hourly modes store "*:MM" — a raw "*" breaks Telegram Markdown entities
    return schedule.replace("*", "") if schedule else schedule


def _tz_button_label(tz: str, current: str) -> str:
    marker = "✅ " if tz == current else ""
    return f"{marker}{tz}"


@router.message(Command("settings"))
async def cmd_settings(message: types.Message, state: FSMContext, bot: Bot):
    await reset_state_keep_console(state)
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(message.chat.id)
        await render_message(bot, message, state, build_settings_text(config), build_settings_keyboard(config).as_markup())


async def open_settings(callback: types.CallbackQuery, state: FSMContext):
    """Renders the settings screen into the console."""
    await reset_state_keep_console(state)
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)
    await render_callback(callback, state, build_settings_text(config), build_settings_keyboard(config).as_markup())


def build_settings_text(config) -> str:
    if config.auto_send and config.schedule:
        schedule_line = f"🕒 Расписание: ежедневно в {_safe_schedule(config.schedule)} ({config.timezone}) — вкл"
    elif config.schedule:
        schedule_line = f"🕒 Расписание: {_safe_schedule(config.schedule)} ({config.timezone}) — выкл"
    else:
        schedule_line = f"🕒 Расписание: не задано ({config.timezone}) — выкл"

    links_line = "🔗 Ссылки на посты: вкл" if config.show_post_links else "🔗 Ссылки на посты: выкл"
    return (
        f"⚙️ *Настройки JoyBot*\n\n"
        f"{schedule_line}\n"
        f"📦 Лимит (Регламент): {config.schedule_max_posts} постов\n"
        f"📩 Лимит (/next): {config.next_max_posts} постов\n"
        f"{links_line}\n"
        f"📥 Include: {', '.join(md_escape(t) for t in config.include_tags) if config.include_tags else 'все'}\n"
        f"🚫 Exclude: {', '.join(md_escape(t) for t in config.exclude_tags) if config.exclude_tags else 'нет'}"
    )


def build_settings_keyboard(config=None) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    kb.button(text="🏷 Управление тегами", callback_data="open_tag_menu")
    kb.button(text="⏰ Расписание (время / вкл-выкл)", callback_data="open_schedule")
    kb.button(text="🌍 Часовой пояс", callback_data="set_timezone")
    kb.button(text="📦 Лимит (Регламент)", callback_data="set_schedule_max_posts")
    kb.button(text="📩 Лимит (/next)", callback_data="set_next_max_posts")
    show_links = getattr(config, "show_post_links", False) if config else False
    kb.button(
        text=("🔗 Ссылки на посты: выключить" if show_links else "🔗 Ссылки на посты: включить"),
        callback_data="toggle_post_links",
    )
    kb.button(text="🗑 Удалить мои данные", callback_data="delete_my_data")
    kb.button(text="⬅️ В меню", callback_data="home")
    kb.adjust(1)
    return kb


# ---------------------------------------------------------------- tag menu

def build_tag_menu_text(config) -> str:
    inc_n = len(config.include_tags or [])
    exc_n = len(config.exclude_tags or [])
    return (
        f"🏷 *Управление тегами*\n\n"
        f"📥 Include: {inc_n}\n"
        f"🚫 Exclude: {exc_n}"
    )


def build_tag_menu_keyboard(config) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    kb.button(text="📥 Include", callback_data="tag_menu_inc")
    kb.button(text="🚫 Exclude", callback_data="tag_menu_exc")
    kb.button(text="🔍 Добавить тег", callback_data="tag_start_search")
    kb.button(text="⬅️ Назад", callback_data="home_settings")
    kb.adjust(1)
    return kb


def build_tag_list_text(config, kind: str, page: int = 0) -> str:
    if kind == "inc":
        title, tags = "Include", config.include_tags or []
    else:
        title, tags = "Exclude", config.exclude_tags or []
    page_size = 10
    total_pages = max(1, (len(tags) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    visible = tags[page * page_size:(page + 1) * page_size]
    if visible:
        lines = "\n".join(f"  • {md_escape(t)}" for t in visible)
        page_line = f"\n_Страница {page + 1} / {total_pages}_" if total_pages > 1 else ""
    else:
        lines = "  (пусто)"
        page_line = ""
    return (
        f"{'📥' if kind == 'inc' else '🚫'} *Теги {title}*"
        f"{page_line}\n\n"
        f"{lines}\n\n"
        f"Нажмите на тег, чтобы удалить его."
    )


def build_tag_list_keyboard(kind: str, page: int, total: int, tags: list[str]) -> InlineKeyboardBuilder:
    """Index-based tag list (full tag names live in FSM under `tag_list:<kind>`).
    Cyrillic tags easily exceed Telegram's 64-byte callback_data limit, so we
    pass the global index and resolve the tag by its position in the FSM list.
    """
    page_size = 10
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    kb = InlineKeyboardBuilder()
    if total > 0:
        kb.button(
            text="◀️",
            callback_data=f"tag_list_{kind}:{page - 1}" if page > 0 else "noop",
        )
        kb.button(text=f"· {page + 1} / {total_pages} ·", callback_data="noop")
        kb.button(
            text="▶️",
            callback_data=f"tag_list_{kind}:{page + 1}" if page < total_pages - 1 else "noop",
        )
        kb.adjust(3)
        start = page * page_size
        for i in range(start, min(start + page_size, total)):
            kb.button(text=f"➖ {tags[i]}", callback_data=f"tag_rm_{kind}:{i}")
        kb.adjust(3, *[1] * page_size)
    kb.button(text="⬅️ Назад", callback_data="open_tag_menu")
    kb.adjust(1)
    return kb


async def open_tag_menu(callback: types.CallbackQuery, state: FSMContext):
    await reset_state_keep_console(state)
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)
    await render_callback(
        callback, state,
        build_tag_menu_text(config),
        build_tag_menu_keyboard(config).as_markup(),
    )


@router.callback_query(F.data == "open_tag_menu")
async def cb_open_tag_menu(callback: types.CallbackQuery, state: FSMContext):
    await open_tag_menu(callback, state)


async def _open_tag_list(callback: types.CallbackQuery, state: FSMContext, kind: str, page: int = 0):
    """Render the Include/Exclude tag list at the given page and stash the
    full tag list in FSM so callbacks can resolve tag indices."""
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)
    tags = list(config.include_tags or []) if kind == "inc" else list(config.exclude_tags or [])
    await state.update_data(**{f"tag_list:{kind}": tags})
    page = max(0, page)
    await render_callback(
        callback, state,
        build_tag_list_text(config, kind, page=page),
        build_tag_list_keyboard(kind, page, len(tags), tags).as_markup(),
    )


@router.callback_query(F.data == "tag_menu_inc")
async def cb_tag_menu_inc(callback: types.CallbackQuery, state: FSMContext):
    await reset_state_keep_console(state)
    await _open_tag_list(callback, state, "inc", page=0)


@router.callback_query(F.data == "tag_menu_exc")
async def cb_tag_menu_exc(callback: types.CallbackQuery, state: FSMContext):
    await reset_state_keep_console(state)
    await _open_tag_list(callback, state, "exc", page=0)


@router.callback_query(F.data.startswith("tag_list_inc:"))
async def cb_tag_list_inc(callback: types.CallbackQuery, state: FSMContext):
    try:
        page = int(callback.data.split(":", 1)[1])
    except ValueError:
        page = 0
    await _open_tag_list(callback, state, "inc", page=page)


@router.callback_query(F.data.startswith("tag_list_exc:"))
async def cb_tag_list_exc(callback: types.CallbackQuery, state: FSMContext):
    try:
        page = int(callback.data.split(":", 1)[1])
    except ValueError:
        page = 0
    await _open_tag_list(callback, state, "exc", page=page)


async def _remove_tag_at(callback: types.CallbackQuery, state: FSMContext, kind: str, idx: int):
    """Remove the tag at FSM index `idx` and re-render the same page."""
    chat_id = callback.message.chat.id
    data = await state.get_data()
    cached = data.get(f"tag_list:{kind}") or []
    if not (0 <= idx < len(cached)):
        await callback.answer("Тег не найден", show_alert=True)
        return
    tag = cached[idx]

    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(chat_id)
        if kind == "inc":
            new_inc = [t for t in config.include_tags if t != tag]
            new_exc = [t for t in config.exclude_tags if t != tag]
            await chat_repo.update_tags(chat_id, new_inc, new_exc)
            config = await chat_repo.get_config(chat_id)
        else:
            new_exc = [t for t in config.exclude_tags if t != tag]
            new_inc = [t for t in config.include_tags if t != tag]
            await chat_repo.update_tags(chat_id, new_inc, new_exc)
            config = await chat_repo.get_config(chat_id)

    tags = list(config.include_tags or []) if kind == "inc" else list(config.exclude_tags or [])
    page_size = 10
    total = len(tags)
    page = idx // page_size if total else 0
    if total:
        page = min(page, max(0, (total - 1) // page_size))
    await state.update_data(**{f"tag_list:{kind}": tags})
    await callback.answer(f"«{tag}» удалён")
    await render_callback(
        callback, state,
        build_tag_list_text(config, kind, page=page),
        build_tag_list_keyboard(kind, page, total, tags).as_markup(),
    )


@router.callback_query(F.data.startswith("tag_rm_inc:"))
async def cb_tag_rm_inc(callback: types.CallbackQuery, state: FSMContext):
    try:
        idx = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    await _remove_tag_at(callback, state, "inc", idx)


@router.callback_query(F.data.startswith("tag_rm_exc:"))
async def cb_tag_rm_exc(callback: types.CallbackQuery, state: FSMContext):
    try:
        idx = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    await _remove_tag_at(callback, state, "exc", idx)


@router.callback_query(F.data == "tag_start_search")
async def cb_tag_start_search(callback: types.CallbackQuery, state: FSMContext):
    await prompt_input(callback, state, "Введите название тега для поиска:")
    await state.set_state(ChatSettingsStates.waiting_for_tag_search)


async def _tag_autocomplete(message: types.Message, query: str, state: FSMContext, bot: Bot, api_queue: 'APIQueue', jr_client: 'JoyReactorClient'):
    """TS #56: search local cache first (case-insensitive, aggregated),
    fall back to JoyReactor API only when local results are empty."""
    async with async_session() as session:
        repo = PostRepository(session)
        local = await repo.search_local_tags(query, limit=8)

    if local:
        kb = InlineKeyboardBuilder()
        for tag in local:
            kb.button(text=tag, callback_data=f"tag_select:{tag}")
        kb.adjust(1)
        kb.button(text="⬅️ Назад", callback_data="open_tag_menu")
        await render_message(
            bot, message, state,
            f"Найдено в кэше по запросу «{query}»:",
            kb.as_markup(),
            parse_mode=None,
        )
        return

    # local cache empty -> JoyReactor API (through APIQueue, TS #22)
    try:
        tags = await api_queue.enqueue(jr_client.search_tags, query, priority=1)
        if not tags:
            await render_message(
                bot, message, state,
                f"По запросу «{query}» теги не найдены 😕 Попробуйте другой запрос.",
                None,
                parse_mode=None,
            )
            return

        kb = InlineKeyboardBuilder()
        for tag in tags[:8]:
            kb.button(text=tag.name, callback_data=f"tag_select:{tag.name}")
        kb.adjust(1)
        kb.button(text="⬅️ Назад", callback_data="open_tag_menu")

        await render_message(
            bot, message, state,
            f"Результаты API по запросу «{query}»:",
            kb.as_markup(),
            parse_mode=None,
        )
    except Exception as e:
        logger.error("tag_search_failed", error=str(e))
        await send_ephemeral(
            bot, message.chat.id, state,
            "Произошла ошибка при поиске тегов. Попробуйте позже.",
        )


@router.message(~F.text.startswith("/"), ChatSettingsStates.waiting_for_tag_search)
async def proc_tag_search_from_menu(message: types.Message, state: FSMContext, bot: Bot, api_queue: 'APIQueue', jr_client: 'JoyReactorClient'):
    query = (message.text or "").strip()
    if not query:
        await render_message(
            bot, message, state,
            "Введите текст запроса.",
            None,
            parse_mode=None,
        )
        return
    await _tag_autocomplete(message, query, state, bot, api_queue, jr_client)


@router.callback_query(F.data.startswith("tag_select:"))
async def cb_tag_selected(callback: types.CallbackQuery, state: FSMContext):
    tag_name = callback.data.split(":", 1)[1]
    await state.update_data(selected_tag=tag_name)
    await state.set_state(ChatSettingsStates.confirming_tag_action)

    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить в INCLUDE", callback_data="tag_add_inc")
    kb.button(text="🚫 Добавить в EXCLUDE", callback_data="tag_add_exc")
    kb.button(text="❌ Отмена", callback_data="tag_cancel")
    kb.adjust(1)

    await render_callback(
        callback, state,
        f"Что сделать с тегом *{md_escape(tag_name)}*?",
        kb.as_markup(),
    )


@router.callback_query(F.data == "tag_add_inc")
async def cb_tag_inc(callback: types.CallbackQuery, state: FSMContext, api_queue: 'APIQueue', jr_client: 'JoyReactorClient'):
    data = await state.get_data()
    tag = data.get("selected_tag")
    chat_id = callback.message.chat.id

    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(chat_id)

        # If the resolver has already confirmed this query has no real tag on
        # JoyReactor, refuse to add it (would just make /next hang on retries).
        from app.db.repositories.tag_alias_repository import TagAliasRepository
        alias_repo = TagAliasRepository(session)
        known = await alias_repo.get(tag)
        if known and known.resolved and not known.canonical:
            await callback.answer(
                f"«{tag}» — не найден на JoyReactor. Попробуйте другое название.",
                show_alert=True,
            )
            return

        # If the resolver already mapped the query to a canonical name, store
        # the canonical name (not the raw query) so /next hits a real tag.
        stored_tag = (known.canonical if known and known.resolved and known.canonical else tag)

        new_inc = list(set(config.include_tags + [stored_tag]))
        new_exc = [t for t in config.exclude_tags if t != stored_tag]

        await chat_repo.update_tags(chat_id, new_inc, new_exc)
        config = await chat_repo.get_config(chat_id)

        # Canonical name resolution: if this query isn't a known API tag yet,
        # queue it for the resolver worker (TS #24 rate limits apply).
        if not known or not known.resolved:
            await alias_repo.ensure_pending(stored_tag)
            from app.services.tag_resolver import TagResolverService
            resolver = TagResolverService(None, api_queue, jr_client, None)
            asyncio.create_task(resolver.resolve_pending(limit=1))
            await callback.answer(f"Тег «{tag}» добавлен. Уточняю каноничное имя…")
        else:
            await callback.answer(f"Тег «{stored_tag}» добавлен ✅")

    await reset_state_keep_console(state)
    await render_callback(
        callback, state,
        build_tag_menu_text(config),
        build_tag_menu_keyboard(config).as_markup(),
    )


@router.callback_query(F.data == "tag_add_exc")
async def cb_tag_exc(callback: types.CallbackQuery, state: FSMContext, api_queue: 'APIQueue', jr_client: 'JoyReactorClient'):
    data = await state.get_data()
    tag = data.get("selected_tag")
    chat_id = callback.message.chat.id

    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(chat_id)

        from app.db.repositories.tag_alias_repository import TagAliasRepository
        alias_repo = TagAliasRepository(session)
        known = await alias_repo.get(tag)
        if known and known.resolved and not known.canonical:
            await callback.answer(
                f"«{tag}» — не найден на JoyReactor. Нечего исключать.",
                show_alert=True,
            )
            return

        stored_tag = (known.canonical if known and known.resolved and known.canonical else tag)

        new_exc = list(set(config.exclude_tags + [stored_tag]))
        new_inc = [t for t in config.include_tags if t != stored_tag]

        await chat_repo.update_tags(chat_id, new_inc, new_exc)
        config = await chat_repo.get_config(chat_id)

        if not known or not known.resolved:
            await alias_repo.ensure_pending(stored_tag)
            from app.services.tag_resolver import TagResolverService
            resolver = TagResolverService(None, api_queue, jr_client, None)
            asyncio.create_task(resolver.resolve_pending(limit=1))
            await callback.answer(f"Тег «{tag}» добавлен в exclude. Уточняю каноничное имя…")
        else:
            await callback.answer(f"Тег «{stored_tag}» добавлен в exclude 🚫")

    await reset_state_keep_console(state)
    await render_callback(
        callback, state,
        build_tag_menu_text(config),
        build_tag_menu_keyboard(config).as_markup(),
    )


@router.callback_query(F.data == "tag_cancel")
async def cb_tag_cancel(callback: types.CallbackQuery, state: FSMContext):
    await reset_state_keep_console(state)
    await callback.answer("Действие отменено")
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)
    await render_callback(
        callback, state,
        build_tag_menu_text(config),
        build_tag_menu_keyboard(config).as_markup(),
    )


# ---------------------------------------------------------------- schedule menu

SCHEDULE_MODES = [
    ("daily", "Каждый день"),
    ("weekly", "Раз в неделю"),
    ("every_n_days", "Раз в N дней"),
    ("every_n_hours", "Раз в N часов"),
    ("hourly", "Каждый час"),
]
MODE_LABEL = dict(SCHEDULE_MODES)
WEEKDAY_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def _schedule_mode_line(config) -> str:
    mode = config.schedule_mode or "daily"
    interval = config.schedule_interval or 1
    time_line = config.schedule or "не задано"
    if mode == "daily":
        return f"Каждый день в {time_line}"
    if mode == "weekly":
        day = WEEKDAY_NAMES[interval] if 0 <= interval <= 6 else "?"
        return f"Раз в неделю ({day}) в {time_line}"
    if mode == "every_n_days":
        return f"Раз в {interval} дн. в {time_line}"
    if mode == "every_n_hours":
        return f"Раз в {interval} ч. (мин. {config.schedule[3:] if config.schedule else '00'})"
    if mode == "hourly":
        return f"Каждый час в мин. {config.schedule[3:] if config.schedule else '00'}"
    return time_line


def build_schedule_text(config) -> str:
    if config.auto_send:
        state_line = "🟢 Вкл"
        if not config.schedule:
            state_line += " (время не задано — включите после установки)"
    else:
        state_line = "🔴 Выкл"
    return (
        f"⏰ *Расписание автоотправки*\n\n"
        f"Состояние: {state_line}\n"
        f"Режим: {_schedule_mode_line(config)}\n"
        f"Часовой пояс: {config.timezone}\n"
        f"Лимит за раз: {config.schedule_max_posts} постов"
    )


def build_schedule_keyboard(config) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    kb.button(
        text=("🔴 Выключить" if config.auto_send else "🟢 Включить"),
        callback_data="schedule_toggle",
    )
    kb.button(text="📅 Режим расписания", callback_data="schedule_mode")
    kb.button(text="⏰ Изменить время (HH:MM)", callback_data="set_schedule_time")
    kb.button(text="⬅️ В меню", callback_data="home")
    kb.adjust(1)
    return kb


async def open_schedule_menu(callback: types.CallbackQuery, state: FSMContext):
    await reset_state_keep_console(state)
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)
    await render_callback(
        callback, state,
        build_schedule_text(config),
        build_schedule_keyboard(config).as_markup(),
    )


@router.callback_query(F.data == "open_schedule")
async def cb_open_schedule(callback: types.CallbackQuery, state: FSMContext):
    await open_schedule_menu(callback, state)


@router.callback_query(F.data == "schedule_toggle")
async def cb_schedule_toggle(callback: types.CallbackQuery, state: FSMContext):
    chat_id = callback.message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(chat_id)

        if not config.auto_send and not config.schedule:
            await callback.answer("Сначала задайте время отправки!", show_alert=True)
            return

        new_state = not config.auto_send
        config = await chat_repo.set_auto_send(chat_id, new_state)

    await callback.answer("Расписание включено 🟢" if new_state else "Расписание выключено 🔴")
    await render_callback(
        callback, state,
        build_schedule_text(config),
        build_schedule_keyboard(config).as_markup(),
    )


@router.callback_query(F.data == "schedule_mode")
async def cb_schedule_mode(callback: types.CallbackQuery, state: FSMContext):
    """Mode selection screen: pick mode, then interval if needed."""
    await callback.answer()
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)

    kb = InlineKeyboardBuilder()
    for mode, label in SCHEDULE_MODES:
        marker = "✅ " if mode == (config.schedule_mode or "daily") else ""
        kb.button(text=f"{marker}{label}", callback_data=f"smode:{mode}")
    kb.adjust(1)
    kb.row(home_back_button())
    await render_callback(
        callback, state,
        "📅 *Режим расписания*\nВыберите периодичность:",
        kb.as_markup(),
    )


@router.callback_query(F.data.startswith("smode:"))
async def cb_smode(callback: types.CallbackQuery, state: FSMContext):
    mode = callback.data.split(":", 1)[1]
    if mode not in VALID_MODES:
        await callback.answer("Неизвестный режим", show_alert=True)
        return
    chat_id = callback.message.chat.id

    if mode in ("hourly", "every_n_hours"):
        # hourly modes: schedule holds only the minute as "*:MM"
        async with async_session() as session:
            chat_repo = ChatRepository(session)
            cfg = await chat_repo.get_config(chat_id)
            interval = cfg.schedule_interval or 1
            minute = cfg.schedule.split(":")[1] if cfg.schedule and ":" in cfg.schedule else "00"
            schedule = f"*:{minute}"
            await chat_repo.update_schedule(chat_id, schedule, cfg.timezone, mode, interval)
            config = await chat_repo.get_config(chat_id)
        kb = InlineKeyboardBuilder()
        kb.button(text="⏱ Изменить интервал (N)", callback_data="set_schedule_interval")
        kb.button(text="⏰ Изменить время (минуты HH:MM)", callback_data="set_schedule_time")
        kb.button(text="⬅️ К расписанию", callback_data="open_schedule")
        kb.adjust(1)
        await render_callback(
            callback, state,
            build_schedule_text(config),
            kb.as_markup(),
        )
        return

    if mode == "weekly":
        # weekday selection
        kb = InlineKeyboardBuilder()
        for i, day in enumerate(WEEKDAY_NAMES):
            kb.button(text=day, callback_data=f"swday:{i}")
        kb.adjust(7)
        kb.row(home_back_button())
        await state.update_data(pending_mode=mode)
        await render_callback(
            callback, state,
            "📅 Выберите день недели:",
            kb.as_markup(),
        )
        return

    # daily / every_n_days
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        cfg = await chat_repo.get_config(chat_id)
        schedule = cfg.schedule or "12:00"
        interval = cfg.schedule_interval or 1
        tz = cfg.timezone
        await chat_repo.update_schedule(chat_id, schedule, tz, mode, interval)
        config = await chat_repo.get_config(chat_id)
    await callback.answer("Режим установлен ✅")
    await render_callback(
        callback, state,
        build_schedule_text(config),
        build_schedule_keyboard(config).as_markup(),
    )


@router.callback_query(F.data.startswith("swday:"))
async def cb_sweekday(callback: types.CallbackQuery, state: FSMContext):
    weekday = int(callback.data.split(":", 1)[1])
    chat_id = callback.message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        cfg = await chat_repo.get_config(chat_id)
        schedule = cfg.schedule or "12:00"
        tz = cfg.timezone
        await chat_repo.update_schedule(chat_id, schedule, tz, "weekly", weekday)
        config = await chat_repo.get_config(chat_id)
    await callback.answer(f"День: {WEEKDAY_NAMES[weekday]}")
    await render_callback(
        callback, state,
        build_schedule_text(config),
        build_schedule_keyboard(config).as_markup(),
    )


@router.callback_query(F.data == "set_schedule_interval")
async def cb_set_schedule_interval(callback: types.CallbackQuery, state: FSMContext):
    await prompt_input(callback, state, "Введите N (целое число от 1 до 365):", parse_mode=None)
    await state.set_state(ChatSettingsStates.setting_schedule_interval)


@router.message(~F.text.startswith("/"), ChatSettingsStates.setting_schedule_interval)
async def proc_set_schedule_interval(message: types.Message, state: FSMContext, bot: Bot):
    text = (message.text or "").strip()
    if not text.isdigit() or not (1 <= int(text) <= 365):
        kb = InlineKeyboardBuilder()
        kb.button(text="❌ Отмена", callback_data="open_schedule")
        await render_message(
            bot, message, state,
            "Неверное значение! Введите целое число от 1 до 365, либо отмените.",
            kb.as_markup(),
            parse_mode=None,
        )
        return
    interval = int(text)
    chat_id = message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        cfg = await chat_repo.get_config(chat_id)
        mode = cfg.schedule_mode or "every_n_days"
        if mode not in ("every_n_days", "every_n_hours"):
            mode = "every_n_days"
        schedule = cfg.schedule or ("12:00" if mode == "every_n_days" else "12:00")
        await chat_repo.update_schedule(chat_id, schedule, cfg.timezone, mode, interval)
        config = await chat_repo.get_config(chat_id)

    await state.clear()
    await render_message(
        bot, message, state,
        f"✅ Интервал установлен: {interval}\n\n" + build_schedule_text(config),
        build_schedule_keyboard(config).as_markup(),
        parse_mode=None,
    )


@router.callback_query(F.data == "set_schedule_time")
async def cb_set_schedule_time(callback: types.CallbackQuery, state: FSMContext):
    await prompt_input(callback, state, "Введите время в формате HH:MM (например, 10:00):")
    await state.set_state(ChatSettingsStates.setting_schedule)


@router.message(~F.text.startswith("/"), ChatSettingsStates.setting_schedule)
async def proc_set_schedule(message: types.Message, state: FSMContext, bot: Bot):
    import re
    time_pattern = r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    if not message.text or not re.match(time_pattern, message.text.strip()):
        kb = InlineKeyboardBuilder()
        kb.button(text="❌ Отмена", callback_data="open_schedule")
        await render_message(
            bot, message, state,
            "Неверный формат! Введите время как HH:MM (например, 18:30), либо отмените.",
            kb.as_markup(),
            parse_mode=None,
        )
        return

    chat_id = message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(chat_id)
        new_schedule = message.text.strip()
        mode = config.schedule_mode or "daily"
        interval = config.schedule_interval or 1
        # hourly modes store only the minute part
        if mode in ("hourly", "every_n_hours"):
            new_schedule = f"*:{new_schedule.split(':')[1]}"
        await chat_repo.update_schedule(chat_id, new_schedule, config.timezone, mode, interval)
        config = await chat_repo.get_config(chat_id)

    await reset_state_keep_console(state)
    await render_message(
        bot, message, state,
        f"✅ Время установлено: {config.schedule} ({config.timezone})\n\n" + build_schedule_text(config),
        build_schedule_keyboard(config).as_markup(),
    )


# ---------------------------------------------------------------- timezone presets

def _tz_page_keyboard(page: int, current: str) -> InlineKeyboardBuilder:
    """Paginated timezone list: PAGE_SIZE buttons per page."""
    kb = InlineKeyboardBuilder()
    start = page * PAGE_SIZE
    chunk = TIMEZONES[start:start + PAGE_SIZE]
    for tz in chunk:
        kb.button(text=_tz_button_label(tz, current), callback_data=f"tz_select:{tz}")
    kb.adjust(1)
    nav = []
    total_pages = (len(TIMEZONES) + PAGE_SIZE - 1) // PAGE_SIZE
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"tz_page:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"tz_page:{page + 1}"))
    kb.row(*nav)
    kb.row(home_back_button())
    return kb


@router.callback_query(F.data == "set_timezone")
async def cb_set_timezone(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)

    kb = InlineKeyboardBuilder()
    kb.button(text="🕐 Указать своё текущее время", callback_data="tz_auto")
    kb.button(text="🌍 Выбрать из списка", callback_data="tz_list")
    kb.adjust(1)
    kb.row(home_back_button())
    await render_callback(
        callback, state,
        f"🌍 Текущий часовой пояс: *{config.timezone}*\n\n"
        f"Как определить зону?\n"
        f"• 🕐 Указать время — отправьте текущее локальное время (HH:MM), "
        f"бот сам определит ваш часовой пояс;\n"
        f"• 🌍 Список — выбрать зону вручную (России и Европы).",
        kb.as_markup(),
    )


@router.callback_query(F.data == "tz_list")
async def cb_tz_list(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)
    kb = _tz_page_keyboard(0, config.timezone)
    await render_callback(
        callback, state,
        f"🌍 Все зоны России и Европы:",
        kb.as_markup(),
    )


@router.callback_query(F.data == "tz_auto")
async def cb_tz_auto(callback: types.CallbackQuery, state: FSMContext):
    await prompt_input(
        callback, state,
        "🕐 Отправьте текущее локальное время в формате HH:MM "
        "(например, 14:35) — бот определит вашу зону:",
    )
    await state.set_state(ChatSettingsStates.setting_tz_auto)





@router.callback_query(F.data.startswith("tz_page:"))
async def cb_tz_page(callback: types.CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":", 1)[1])
    chat_id = callback.message.chat.id
    async with async_session() as session:
        config = await ChatRepository(session).get_config(chat_id)
    kb = _tz_page_keyboard(page, config.timezone)
    await render_callback(
        callback, state,
        f"🌍 Текущий часовой пояс: *{config.timezone}*\nВсе зоны России и Европы:",
        kb.as_markup(),
    )


@router.callback_query(F.data.startswith("tz_select:"))
async def cb_tz_selected(callback: types.CallbackQuery, state: FSMContext):
    tz = callback.data.split(":", 1)[1]
    if tz not in TIMEZONES:
        await callback.answer("Недопустимый пояс", show_alert=True)
        return
    chat_id = callback.message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(chat_id)
        if config.schedule:
            await chat_repo.update_schedule(chat_id, config.schedule, tz)
        else:
            # no schedule yet: store timezone only
            await chat_repo.set_timezone(chat_id, tz)
        config = await chat_repo.get_config(chat_id)
    await callback.answer(f"Часовой пояс: {tz}")
    await render_callback(
        callback, state,
        build_settings_text(config),
        build_settings_keyboard(config).as_markup(),
    )


@router.callback_query(F.data == "toggle_post_links")
async def cb_toggle_post_links(callback: types.CallbackQuery, state: FSMContext):
    chat_id = callback.message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(chat_id)
        config = await chat_repo.set_show_post_links(chat_id, not config.show_post_links)
    await callback.answer("Ссылки включены 🔗" if config.show_post_links else "Ссылки выключены")
    await render_callback(
        callback, state,
        build_settings_text(config),
        build_settings_keyboard(config).as_markup(),
    )


# ---------------------------------------------------------------- limits

@router.callback_query(F.data == "set_schedule_max_posts")
async def cb_set_schedule_max_posts(callback: types.CallbackQuery, state: FSMContext):
    await prompt_input(
        callback, state,
        "Введите лимит постов для регламентной отправки (число от 1 до 100):",
        parse_mode=None,
    )
    await state.set_state(ChatSettingsStates.setting_schedule_max_posts)


@router.message(~F.text.startswith("/"), ChatSettingsStates.setting_schedule_max_posts)
async def proc_set_schedule_max_posts(message: types.Message, state: FSMContext, bot: Bot):
    value = _parse_limit(message.text, max_value=100)
    if value is None:
        kb = InlineKeyboardBuilder()
        kb.button(text="❌ Отмена", callback_data="home_settings")
        await render_message(
            bot, message, state,
            "Неверное значение! Введите целое число от 1 до 100, либо отмените.",
            kb.as_markup(),
            parse_mode=None,
        )
        return

    chat_id = message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.set_schedule_max_posts(chat_id, value)

    await reset_state_keep_console(state)
    await render_message(
        bot, message, state,
        f"📦 Лимит (Регламент) установлен: {config.schedule_max_posts} постов\n\n" + build_settings_text(config),
        build_settings_keyboard(config).as_markup(),
    )


@router.callback_query(F.data == "set_next_max_posts")
async def cb_set_next_max_posts(callback: types.CallbackQuery, state: FSMContext):
    await prompt_input(
        callback, state,
        "Введите лимит постов для команды /next (число от 1 до 20):",
        parse_mode=None,
    )
    await state.set_state(ChatSettingsStates.setting_next_max_posts)


@router.message(~F.text.startswith("/"), ChatSettingsStates.setting_next_max_posts)
async def proc_set_next_max_posts(message: types.Message, state: FSMContext, bot: Bot):
    value = _parse_limit(message.text, max_value=20)
    if value is None:
        kb = InlineKeyboardBuilder()
        kb.button(text="❌ Отмена", callback_data="home_settings")
        await render_message(
            bot, message, state,
            "Неверное значение! Введите целое число от 1 до 100, либо отмените.",
            kb.as_markup(),
            parse_mode=None,
        )
        return

    chat_id = message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.set_next_max_posts(chat_id, value)

    await reset_state_keep_console(state)
    await render_message(
        bot, message, state,
        f"📩 Лимит (/next) установлен: {config.next_max_posts} постов\n\n" + build_settings_text(config),
        build_settings_keyboard(config).as_markup(),
    )


def _parse_limit(text: str | None, max_value: int = 20) -> int | None:
    if not text:
        return None
    text = text.strip()
    if not text.isdigit():
        return None
    value = int(text)
    if value < 1 or value > max_value:
        return None
    return value


# ---------------------------------------------------------------- /search_tags (keep command from TS #56)

@router.message(Command("search_tags"))
async def cmd_search_tags(message: types.Message, state: FSMContext, bot: Bot, api_queue: 'APIQueue', jr_client: 'JoyReactorClient'):
    if not message.text or len(message.text.split()) < 2:
        await send_ephemeral(
            bot, message.chat.id, state,
            "Используйте: /search_tags <запрос> или добавьте теги через меню",
        )
        return

    query = " ".join(message.text.split()[1:])
    await _tag_autocomplete(message, query, state, bot, api_queue, jr_client)


# ---------------------------------------------------------------- stop / delete data

@router.message(Command("stop"))
async def cmd_stop(message: types.Message, state: FSMContext, bot: Bot):
    chat_id = message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        await chat_repo.set_auto_send(chat_id, False)
    await reset_state_keep_console(state)
    await render_message(
        bot, message, state,
        "🛑 Автоматическая рассылка выключена.",
        build_settings_keyboard(config).as_markup(),
        parse_mode=None,
    )


@router.message(Command("delete_my_data"))
async def cmd_delete_data(message: types.Message, state: FSMContext, bot: Bot):
    await delete_user_message(message)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Да, удалить", callback_data="confirm_delete_yes")
    kb.button(text="❌ Отмена", callback_data="confirm_delete_no")

    await message.answer(
        "⚠️ *Внимание!*\n\nВы действительно хотите удалить все свои данные? "
        "Ваш аккаунт будет заморожен на 30 дней, после чего данные будут удалены окончательно.",
        parse_mode="Markdown",
        reply_markup=kb.as_markup()
    )
    await state.set_state(ChatSettingsStates.confirm_deletion)


@router.callback_query(F.data == "delete_my_data")
async def cb_delete_my_data(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(ChatSettingsStates.confirm_deletion)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Да, удалить", callback_data="confirm_delete_yes")
    kb.button(text="❌ Отмена", callback_data="confirm_delete_no")
    await render_callback(
        callback, state,
        "⚠️ *Внимание!*\n\nВы действительно хотите удалить все свои данные? "
        "Ваш аккаунт будет заморожен на 30 дней, после чего данные будут удалены окончательно.",
        kb.as_markup(),
    )


@router.callback_query(F.data == "confirm_delete_yes")
async def cb_delete_yes(callback: types.CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id

    async with async_session() as session:
        user_repo = UserRepository(session)
        chat_repo = ChatRepository(session)

        await user_repo.request_deletion(user_id)
        await chat_repo.set_auto_send(chat_id, False)

    from aiogram.types import InlineKeyboardButton
    from aiogram.utils.keyboard import InlineKeyboardBuilder as _B
    kb = _B()
    kb.button(text="🔄 Восстановить", callback_data="restore_account")
    await callback.message.edit_text(
        "🗑 Данные заморожены. Вы можете отменить удаление в течение 30 дней.",
        reply_markup=kb.as_markup(),
    )
    await reset_state_keep_console(state)


@router.callback_query(F.data == "confirm_delete_no")
async def cb_delete_no(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.edit_text("Запрос на удаление отменен.")
    await reset_state_keep_console(state)


@router.callback_query(F.data == "restore_account")
async def cb_restore_account_settings(callback: CallbackQuery, state: FSMContext):
    # Handles the "restore" button when the settings console is the active screen
    # (onboarding router handles the same callback for the frozen-user flow first;
    # aiogram dispatches to the first matching router, so this one rarely fires).
    async with async_session() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_user(callback.from_user.id)
        if user.is_frozen:
            await user_repo.cancel_deletion(callback.from_user.id)
            await callback.answer("Аккаунт восстановлен ✅", show_alert=True)
        else:
            await callback.answer("Аккаунт не заморожен")


@router.message(Command("restore"))
async def cmd_restore(message: types.Message, state: FSMContext, bot: Bot):
    user_id = message.from_user.id

    async with async_session() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_user(user_id)

        if not user.is_frozen:
            await delete_user_message(message)
            await message.answer("Ваш аккаунт не находится в состоянии удаления.")
            return

        await user_repo.cancel_deletion(user_id)
        config = await ChatRepository(session).get_config(message.chat.id)

    await reset_state_keep_console(state)
    await render_message(
        bot, message, state,
        "✅ Удаление отменено! Ваши данные восстановлены.\n\n" + build_settings_text(config),
        build_settings_keyboard(config).as_markup(),
    )

@router.callback_query(F.data == "noop")
async def cb_noop(callback: types.CallbackQuery):
    await callback.answer()


@router.message(~F.text.startswith("/"), ChatSettingsStates.setting_tz_auto)
async def proc_tz_auto(message: types.Message, state: FSMContext, bot: Bot):
    """Auto-detect the user's timezone from their current local time."""
    import re as _re
    from datetime import datetime, timezone as _tz_utc
    import zoneinfo as _zi
    from app.bot.timezones import TIMEZONES

    text = (message.text or "").strip()
    if not _re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", text):
        await delete_user_message(message)
        await message.answer("Неверный формат! Отправьте время как HH:MM (например, 14:35).")
        return

    h, m = int(text[:2]), int(text[3:5])
    now_utc = datetime.now(_tz_utc.utc)

    # User clocks may drift a couple of minutes: tolerance ±5 min.
    # Primary signal is the minute part (almost always exact, except for
    # half-hour zones like Asia/Colombo which are not in our RU/EU list).
    # Scoring: exact minute match + hour within tolerance first, then the
    # closest overall delta, then canonical-zone priority.
    user_min_total = h * 60 + m
    scored = []
    for tz in TIMEZONES:
        try:
            local = now_utc.astimezone(_zi.ZoneInfo(tz))
            local_total = local.hour * 60 + local.minute
            delta_min = abs(local_total - user_min_total) % 1440
            delta_min = min(delta_min, 1440 - delta_min)  # wrap around midnight
            if delta_min > 5:
                continue
            scored.append((delta_min, tz))
        except Exception:
            continue

    await delete_user_message(message)

    if not scored:
        kb = InlineKeyboardBuilder()
        kb.button(text="🌍 Выбрать из списка", callback_data="tz_list")
        kb.row(home_back_button())
        await render_message(
            bot, message, state,
            f"Не удалось однозначно определить зону по времени {text}. "
            "Попробуйте ещё раз или выберите зону из списка.",
            kb.as_markup(),
            parse_mode=None,
        )
        return

    # Prefer: smallest delta > Moscow/Kyiv/Minsk > other Russian zones >
    # rest of Europe > alphabetical. Hours take priority: delta covers both.
    def _tz_priority(entry: tuple) -> tuple:
        delta_min, z = entry
        if z == "Europe/Moscow":
            group = 0
        elif z in ("Europe/Kyiv", "Europe/Minsk", "Europe/Simferopol", "Europe/Kaliningrad"):
            group = 1
        elif z in __import__("app.bot.timezones", fromlist=["RUSSIA_ZONES"]).RUSSIA_ZONES:
            group = 2
        else:
            group = 3
        return (delta_min, group, z)

    scored.sort(key=_tz_priority)
    tz = scored[0][2]
    chat_id = message.chat.id
    async with async_session() as session:
        chat_repo = ChatRepository(session)
        config = await chat_repo.get_config(chat_id)
        if config.schedule:
            await chat_repo.update_schedule(chat_id, config.schedule, tz)
        else:
            await chat_repo.set_timezone(chat_id, tz)
        config = await chat_repo.get_config(chat_id)

    await state.clear()
    extra = f" (совпадают: {len(scored)} зон)" if len(scored) > 1 else ""
    await render_message(
        bot, message, state,
        f"✅ Часовой пояс определён: *{tz}*{extra}\n\n" + build_settings_text(config),
        build_settings_keyboard(config).as_markup(),
    )
