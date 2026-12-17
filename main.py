import asyncio
import logging
import os

from aiohttp import web
from aiogram import Bot, Dispatcher, F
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
)
from sqlalchemy import select, func, desc

from database import (
    init_db, SessionLocal, register_or_update_user, log_event,
    User, UserTimer, BugReport, EventPreset, StatsEvent,
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PORT = int(os.getenv("PORT", "8080"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


class BugReportState(StatesGroup):
    waiting_text = State()


# ---------- HTTP-сервер для healthcheck Timeweb ----------
async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def start_health_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"HTTP healthcheck server started on 0.0.0.0:{PORT}")


# ---------- /start ----------
@dp.message(Command("start"))
async def cmd_start(message: Message):
    await register_or_update_user(message.from_user.id, message.from_user.username)
    await log_event("start", message.from_user.id)
    await message.answer(
        "Привет! Я бот таймеров и событий.\n\n"
        "Команды:\n"
        "/error — сообщить об ошибке\n"
        "/donate — поддержать автора звёздами\n"
        "/stats — статистика (для админа)\n"
        "/bugs — баг-репорты (для админа)"
    )


# ---------- /error ----------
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


# ---------- админские кнопки для багов ----------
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


# ---------- /stats ----------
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


# ---------- /bugs ----------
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


# ---------- /donate ----------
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


async def main():
    logging.info("Инициализация БД...")
    await init_db()
    await start_health_server()
    logging.info("Бот запускается...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
