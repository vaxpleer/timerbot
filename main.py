import asyncio
import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    LabeledPrice,
    PreCheckoutQuery,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
    MenuButtonWebApp,
)
from aiohttp import ClientTimeout, TCPConnector
from sqlalchemy import select, func, desc

from database import (
    init_db, SessionLocal, register_or_update_user, log_event,
    User, UserTimer, BugReport, EventPreset, StatsEvent, utcnow,
)
from web_app import create_app

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PORT = int(os.getenv("PORT", "8080"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

# Глобальные объекты, которые будут созданы внутри main()
bot: Bot | None = None
dp = Dispatcher()


class BugReportState(StatesGroup):
    waiting_text = State()


@dp.message(Command("start"))
async def cmd_start(message: Message):
    await register_or_update_user(message.from_user.id, message.from_user.username)
    await log_event("start", message.from_user.id)

    kb = None
    if WEBAPP_URL:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⏱ Открыть таймеры", web_app=WebAppInfo(url=WEBAPP_URL))
        ]])

    await message.answer(
        "Привет! Я бот таймеров и событий.\n\n"
        "Открой мини-приложение кнопкой ниже или через меню слева.\n\n"
        "Команды:\n"
        "/error — сообщить об ошибке\n"
        "/donate — поддержать автора звёздами\n"
        "/stats — статистика (для админа)\n"
        "/bugs — баг-репорты (для админа)",
        reply_markup=kb,
    )


@dp.message(F.web_app_data)
async def handle_web_app_data(message: Message, state: FSMContext):
    if message.web_app_data.data == "trigger_error":
        await register_or_update_user(message.from_user.id, message.from_user.username)
        await message.answer("Опиши баг одним сообщением — я передам автору.")
        await state.set_state(BugReportState.waiting_text)


@dp.message(Command("error"))
async def cmd_error(message: Message, state: FSMContext):
    await register_or_update_user(message.from_user.id, message.from_user.username)
    await message.answer("Опиши баг одним сообщением — я передам автору.")
    await state.set_state(BugReportState.waiting_text)


@dp.message(BugReportState.waiting_text, F.text)
async def save_bug_report(message: Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    uname = message.from_user.username

    async with SessionLocal() as session:
        report = BugReport(user_id=uid, username=uname, text=message.text)
        session.add(report)
        await session.commit()
        await session.refresh(report)
        report_id = report.id

    await log_event("error_report", uid, f"bug #{report_id}")
    await message.answer(f"✅ Спасибо! Баг-репорт #{report_id} отправлен автору.")

    if ADMIN_ID:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="В работу", callback_data=f"bug_progress_{report_id}"),
            InlineKeyboardButton(text="Закрыть", callback_data=f"bug_close_{report_id}"),
        ]])
        await bot.send_message(
            ADMIN_ID,
            f"🐞 Новый баг #{report_id}\n"
            f"От: @{uname or uid}\n\n{message.text}",
            reply_markup=kb,
        )


@dp.callback_query(F.data.startswith("bug_"))
async def handle_bug_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return

    parts = callback.data.split("_")
    action, report_id = parts[1], int(parts[2])

    async with SessionLocal() as session:
        report = await session.get(BugReport, report_id)
        if not report:
            await callback.answer("Баг не найден", show_alert=True)
            return
        if action == "close":
            report.status = "closed"
        elif action == "progress":
            report.status = "in_progress"
        await session.commit()

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer(f"Статус бага #{report_id}: {report.status}")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("Команда только для админа.")
        return

    async with SessionLocal() as session:
        total_users = await session.scalar(select(func.count(User.id)))
        total_timers = await session.scalar(select(func.count(UserTimer.id)))
        total_fav = await session.scalar(
            select(func.count(UserTimer.id)).where(UserTimer.is_favorite.is_(True))
        )
        total_bugs = await session.scalar(select(func.count(BugReport.id)))
        open_bugs = await session.scalar(
            select(func.count(BugReport.id)).where(BugReport.status != "closed")
        )
        total_events = await session.scalar(select(func.count(StatsEvent.id)))

        top_rows = await session.execute(
            select(StatsEvent.event_type, func.count(StatsEvent.id))
            .group_by(StatsEvent.event_type)
            .order_by(desc(func.count(StatsEvent.id)))
            .limit(5)
        )
        top_events = "\n".join(f"— {et}: {cnt}" for et, cnt in top_rows.all()) or "—"

    text = (
        "📊 <b>Статистика бота</b>\n\n"
        f"👥 Пользователей: <b>{total_users}</b>\n"
        f"⏱ Таймеров: <b>{total_timers}</b> (в избранном: {total_fav})\n"
        f"🐞 Багов всего: <b>{total_bugs}</b> (открытых: {open_bugs})\n"
        f"📈 Событий в логе: <b>{total_events}</b>\n\n"
        f"<b>Топ событий:</b>\n{top_events}"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("bugs"))
async def cmd_bugs(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("Команда только для админа.")
        return

    async with SessionLocal() as session:
        rows = await session.execute(
            select(BugReport).order_by(desc(BugReport.created_at)).limit(10)
        )
        reports = rows.scalars().all()

    if not reports:
        await message.answer("Баг-репортов пока нет.")
        return

    lines = []
    for r in reports:
        lines.append(
            f"#{r.id} [{r.status}] @{r.username or r.user_id}\n"
            f"{r.text[:150]}"
        )
    await message.answer("\n\n".join(lines))


@dp.message(Command("donate"))
async def cmd_donate(message: Message):
    await register_or_update_user(message.from_user.id, message.from_user.username)
    await log_event("donate_click", message.from_user.id)
    await message.answer_invoice(
        title="Поддержка автора",
        description="Спасибо за поддержку! ❤️",
        payload="author_donate",
        currency="XTR",
        prices=[LabeledPrice(label="Звёзды", amount=50)],
        provider_token="",
    )


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def on_successful_payment(message: Message):
    await log_event("donate_success", message.from_user.id)
    await message.answer("🙏 Спасибо за поддержку! Звёзды зачислены.")


async def process_reminders():
    now = utcnow()
    async with SessionLocal() as session:
        rows = await session.execute(
            select(UserTimer).where(
                UserTimer.is_favorite.is_(True),
                UserTimer.reminder_interval > 0,
            )
        )
        timers = rows.scalars().all()

        for t in timers:
            if t.target_date <= now:
                try:
                    await bot.send_message(t.user_id, f"🎉 Событие наступило: «{t.title}»!")
                except Exception as e:
                    logging.warning("Reminder final send failed: %s", e)
                t.reminder_interval = 0
                t.last_reminded_at = now
                continue

            due = False
            if t.last_reminded_at is None:
                due = True
            else:
                elapsed_min = (now - t.last_reminded_at).total_seconds() / 60.0
                if elapsed_min >= t.reminder_interval:
                    due = True

            if due:
                delta = t.target_date - now
                days = delta.days
                hours, rem = divmod(delta.seconds, 3600)
                minutes = rem // 60
                parts = []
                if days:
                    parts.append(f"{days} дн.")
                if hours:
                    parts.append(f"{hours} ч.")
                parts.append(f"{minutes} мин.")
                left = " ".join(parts)

                try:
                    await bot.send_message(
                        t.user_id,
                        f"⏰ Напоминание: до «{t.title}» осталось {left}."
                    )
                    t.last_reminded_at = now
                except Exception as e:
                    logging.warning("Reminder send failed to %s: %s", t.user_id, e)

        await session.commit()


async def reminder_loop():
    while True:
        try:
            await process_reminders()
        except Exception as e:
            logging.exception("Reminder loop error: %s", e)
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(app):
    logging.info("Запуск приложения...")
    await init_db()

    webhook_url = f"{WEBAPP_URL.rstrip('/')}/webhook"
    try:
        await bot.set_webhook(
            url=webhook_url,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=True,
        )
        logging.info("Вебхук установлен: %s", webhook_url)
    except Exception as e:
        logging.error("Не удалось установить вебхук: %s", e)
        raise

    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="⏱ Таймеры",
                web_app=WebAppInfo(url=WEBAPP_URL),
            ),
            request_timeout=30,
        )
        logging.info("Кнопка меню установлена")
    except Exception as e:
        logging.warning("Не удалось установить кнопку меню: %s", e)

    reminder_task = asyncio.create_task(reminder_loop())
    yield
    reminder_task.cancel()
    try:
        await reminder_task
    except asyncio.CancelledError:
        pass

    await bot.session.close()
    logging.info("Сессия бота закрыта")


async def main():
    global bot

    if not WEBAPP_URL:
        raise RuntimeError("Не задана переменная окружения WEBAPP_URL")

    # Создаём сессию и бота ВНУТРИ работающего event loop
    timeout = ClientTimeout(total=120, connect=60, sock_read=60)
    connector = TCPConnector(limit=20, keepalive_timeout=60)

    session = AiohttpSession(timeout=timeout, connector=connector)
    bot = Bot(token=BOT_TOKEN, session=session)

    app = create_app(bot, BOT_TOKEN, dp)
    app.router.lifespan_context = lifespan

    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info", lifespan="on")
    server = uvicorn.Server(config)

    logging.info("Запуск HTTP-сервера (вебхук-режим) на порту %s...", PORT)
    await server.serve()


if __name__ == "__main__":
    asyncio.run(main())
