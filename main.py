import asyncio
import calendar
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import uvicorn
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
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
from sqlalchemy import select, func, desc

from database import (
    init_db, SessionLocal, register_or_update_user, log_event,
    User, UserTimer, BugReport, EventPreset, StatsEvent, utcnow, MSK,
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

bot: Bot | None = None
dp = Dispatcher()


class BugReportState(StatesGroup):
    waiting_text = State()


STATUS_LABELS = {
    "new": "🆕 новый",
    "in_progress": "🔧 в работе",
    "closed": "✅ закрыт",
}


def build_bug_keyboard(report_id: int, status: str):
    if status == "closed":
        return None
    if status == "in_progress":
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Закрыть", callback_data=f"bug_close_{report_id}"),
        ]])
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔧 В работу", callback_data=f"bug_progress_{report_id}"),
        InlineKeyboardButton(text="✅ Закрыть", callback_data=f"bug_close_{report_id}"),
    ]])


def bug_card_text(report: BugReport) -> str:
    return (
        f"🐞 Новый баг #{report.id}\n"
        f"От: @{report.username or report.user_id}\n\n"
        f"{report.text}\n\n"
        f"Статус: {STATUS_LABELS.get(report.status, report.status)}"
    )


async def trigger_bug_report_from_webapp(user_id: int):
    await register_or_update_user(user_id, None)
    if bot:
        key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
        ctx = FSMContext(storage=dp.storage, key=key)
        await ctx.set_state(BugReportState.waiting_text)
        try:
            await bot.send_message(user_id, "🐞 Опиши баг одним сообщением — я передам автору.")
        except Exception as e:
            logging.warning("Не удалось отправить сообщение для баг-репорта: %s", e)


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
        report = BugReport(user_id=uid, username=uname, text=message.text, status="new")
        session.add(report)
        await session.commit()
        await session.refresh(report)
        report_id = report.id
        card_text = bug_card_text(report)

    await log_event("error_report", uid, f"bug #{report_id}")
    await message.answer(f"✅ Спасибо! Баг-репорт #{report_id} отправлен автору.")

    if ADMIN_ID and bot:
        await bot.send_message(
            ADMIN_ID,
            card_text,
            reply_markup=build_bug_keyboard(report_id, "new"),
        )


async def render_bugs_list():
    async with SessionLocal() as session:
        rows = await session.execute(
            select(BugReport).order_by(desc(BugReport.created_at)).limit(10)
        )
        reports = rows.scalars().all()

    if not reports:
        return "Баг-репортов пока нет.", None

    lines = []
    kb_rows = []
    for r in reports:
        lines.append(
            f"#{r.id} [{STATUS_LABELS.get(r.status, r.status)}] @{r.username or r.user_id}\n"
            f"{r.text[:150]}"
        )
        if r.status == "new":
            kb_rows.append([
                InlineKeyboardButton(text=f"🔧 #{r.id}", callback_data=f"bug_progress_{r.id}"),
                InlineKeyboardButton(text=f"✅ #{r.id}", callback_data=f"bug_close_{r.id}"),
            ])
        elif r.status == "in_progress":
            kb_rows.append([
                InlineKeyboardButton(text=f"✅ Закрыть #{r.id}", callback_data=f"bug_close_{r.id}"),
            ])

    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows) if kb_rows else None
    return "\n\n".join(lines), kb


@dp.callback_query(F.data.startswith("bug_"))
async def handle_bug_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return

    parts = callback.data.split("_")
    action, report_id = parts[1], int(parts[2])
    new_status = "closed" if action == "close" else "in_progress"

    async with SessionLocal() as session:
        report = await session.get(BugReport, report_id)
        if not report:
            await callback.answer("Баг не найден", show_alert=True)
            return
        report.status = new_status
        await session.commit()
        await session.refresh(report)
        card = bug_card_text(report)
        report_user_id = report.user_id

    msg_text = callback.message.text or ""
    if msg_text.startswith("🐞 Новый баг"):
        try:
            await callback.message.edit_text(
                card,
                reply_markup=build_bug_keyboard(report_id, new_status),
            )
        except Exception:
            pass
    else:
        list_text, list_kb = await render_bugs_list()
        try:
            await callback.message.edit_text(list_text, reply_markup=list_kb)
        except Exception:
            pass

    if new_status == "closed" and bot:
        try:
            await bot.send_message(
                report_user_id,
                f"✅ Ваш баг-репорт #{report_id} закрыт. Спасибо за обратную связь!"
            )
        except Exception:
            pass

    await callback.answer(f"Баг #{report_id}: {STATUS_LABELS.get(new_status, new_status)}")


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
    text, kb = await render_bugs_list()
    await message.answer(text, reply_markup=kb)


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


# ---------- НАПОМИНАНИЯ ----------
def _parse_json(val: str | None):
    if not val:
        return None
    try:
        return json.loads(val)
    except Exception:
        return None


def subtract_months(dt: datetime, months: int) -> datetime:
    total = dt.year * 12 + (dt.month - 1) - months
    year = total // 12
    month = total % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    day = min(dt.day, last_day)
    return dt.replace(year=year, month=month, day=day)


def subtract_offset(dt: datetime, amount: int, unit: str) -> datetime:
    if unit == "hours":
        return dt - timedelta(hours=amount)
    if unit == "days":
        return dt - timedelta(days=amount)
    if unit == "weeks":
        return dt - timedelta(weeks=amount)
    if unit == "months":
        return subtract_months(dt, amount)
    return dt


def format_delta_ru(target: datetime, now: datetime) -> str:
    delta = target - now
    total_min = max(0, int(delta.total_seconds() // 60))
    days, rem_min = divmod(total_min, 1440)
    hours, minutes = divmod(rem_min, 60)
    parts = []
    if days:
        parts.append(f"{days} дн.")
    if hours:
        parts.append(f"{hours} ч.")
    parts.append(f"{minutes} мин.")
    return " ".join(parts)


async def process_reminders():
    now = utcnow()
    now_msk = now.astimezone(MSK)

    async with SessionLocal() as session:
        rows = await session.execute(
            select(UserTimer).where(UserTimer.is_favorite.is_(True))
        )
        timers = rows.scalars().all()

        for t in timers:
            if not bot:
                continue
            cfg = _parse_json(t.reminder_config)
            if cfg is None:
                cfg = {"type": "interval", "minutes": t.reminder_interval} if t.reminder_interval > 0 else {"type": "none"}

            sent = _parse_json(t.sent_reminders) or []
            if not isinstance(sent, list):
                sent = []
            sent_set = set(sent)
            changed = False

            if t.target_date <= now:
                if "final" not in sent_set:
                    try:
                        await bot.send_message(t.user_id, f"🎉 Событие наступило: «{t.title}»!")
                    except Exception as e:
                        logging.warning("Final reminder failed: %s", e)
                    sent_set.add("final")
                    changed = True
                if changed:
                    t.sent_reminders = json.dumps(list(sent_set)[-50:], ensure_ascii=False)
                continue

            rtype = cfg.get("type", "none")

            if rtype == "interval":
                minutes = int(cfg.get("minutes", t.reminder_interval or 0))
                if minutes > 0:
                    due = t.last_reminded_at is None or (
                        (now - t.last_reminded_at).total_seconds() / 60.0 >= minutes
                    )
                    if due:
                        left = format_delta_ru(t.target_date, now)
                        try:
                            await bot.send_message(
                                t.user_id,
                                f"⏰ Напоминание: до «{t.title}» осталось {left}."
                            )
                            t.last_reminded_at = now
                            changed = True
                        except Exception as e:
                            logging.warning("Interval reminder failed: %s", e)

            elif rtype == "once":
                at_str = cfg.get("at")
                if at_str:
                    try:
                        at = datetime.fromisoformat(at_str.replace("Z", "+00:00"))
                        if at.tzinfo is None:
                            at = at.replace(tzinfo=timezone.utc)
                    except Exception:
                        at = None
                    if at and now >= at and "once" not in sent_set:
                        left = format_delta_ru(t.target_date, now)
                        try:
                            await bot.send_message(
                                t.user_id,
                                f"⏰ Напоминание: до «{t.title}» осталось {left}."
                            )
                            sent_set.add("once")
                            changed = True
                        except Exception as e:
                            logging.warning("Once reminder failed: %s", e)

            elif rtype == "before":
                offsets = cfg.get("offsets") or []
                for off in offsets:
                    try:
                        amount = int(off.get("amount", 1))
                        unit = str(off.get("unit", "days"))
                    except Exception:
                        continue
                    key = f"before_{amount}_{unit}"
                    if key in sent_set:
                        continue
                    trigger_at = subtract_offset(t.target_date, amount, unit)
                    if now >= trigger_at:
                        left = format_delta_ru(t.target_date, now)
                        try:
                            await bot.send_message(
                                t.user_id,
                                f"⏰ Напоминание: до «{t.title}» осталось {left}."
                            )
                            sent_set.add(key)
                            changed = True
                        except Exception as e:
                            logging.warning("Before reminder failed: %s", e)

            elif rtype == "weekly":
                weekday = int(cfg.get("weekday", 0))
                hour = int(cfg.get("hour", 10))
                minute = int(cfg.get("minute", 0))
                if now_msk.weekday() == weekday and now_msk.hour == hour and now_msk.minute == minute:
                    key = f"weekly_{now_msk.strftime('%Y-%m-%d_%H:%M')}"
                    if key not in sent_set:
                        left = format_delta_ru(t.target_date, now)
                        try:
                            await bot.send_message(
                                t.user_id,
                                f"⏰ Еженедельное напоминание: до «{t.title}» осталось {left}."
                            )
                            sent_set.add(key)
                            changed = True
                        except Exception as e:
                            logging.warning("Weekly reminder failed: %s", e)

            elif rtype == "monthly":
                day = int(cfg.get("day", 1))
                hour = int(cfg.get("hour", 10))
                minute = int(cfg.get("minute", 0))
                if now_msk.day == day and now_msk.hour == hour and now_msk.minute == minute:
                    key = f"monthly_{now_msk.strftime('%Y-%m-%d_%H:%M')}"
                    if key not in sent_set:
                        left = format_delta_ru(t.target_date, now)
                        try:
                            await bot.send_message(
                                t.user_id,
                                f"⏰ Ежемесячное напоминание: до «{t.title}» осталось {left}."
                            )
                            sent_set.add(key)
                            changed = True
                        except Exception as e:
                            logging.warning("Monthly reminder failed: %s", e)

            if changed:
                t.sent_reminders = json.dumps(list(sent_set)[-50:], ensure_ascii=False)

        await session.commit()


async def reminder_loop():
    while True:
        try:
            await process_reminders()
        except Exception as e:
            logging.exception("Reminder loop error: %s", e)
        await asyncio.sleep(15)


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

    session = AiohttpSession(limit=20, timeout=120.0)
    bot = Bot(token=BOT_TOKEN, session=session)

    app = create_app(bot, BOT_TOKEN, dp, on_trigger_error=trigger_bug_report_from_webapp)
    app.router.lifespan_context = lifespan

    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=PORT,
        log_level="info",
        lifespan="on",
    )
    server = uvicorn.Server(config)

    logging.info("Запуск HTTP-сервера (вебхук-режим) на порту %s...", PORT)
    await server.serve()


if __name__ == "__main__":
    asyncio.run(main())
