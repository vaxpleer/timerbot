import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    LabeledPrice,
    PreCheckoutQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

# ---------- настройки ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))  # ваш Telegram user_id для баг-репортов

logging.basicConfig(level=logging.INFO)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ---------- состояния для баг-репорта ----------
class BugReport(StatesGroup):
    waiting_text = State()


# ---------- /start ----------
@dp.message(Command("start"))
async def cmd_start(message: Message):
    # Здесь позже можно добавить кнопку WebApp, когда будет готов URL мини-приложения
    await message.answer(
        "Привет! Я бот таймеров и событий.\n\n"
        "Доступные команды:\n"
        "/error — сообщить об ошибке\n"
        "/donate — поддержать автора звёздами"
    )


# ---------- /error: приём баг-репорта ----------
@dp.message(Command("error"))
async def cmd_error(message: Message, state: FSMContext):
    await message.answer("Опиши баг одним сообщением — я передам автору.")
    await state.set_state(BugReport.waiting_text)


@dp.message(BugReport.waiting_text, F.text)
async def save_bug_report(message: Message, state: FSMContext):
    await state.clear()

    if ADMIN_ID:
        await bot.send_message(
            ADMIN_ID,
            f"🐞 Новый баг-репорт\n"
            f"От: @{message.from_user.username or message.from_user.id}\n\n"
            f"{message.text}",
        )

    await message.answer("✅ Спасибо! Баг-репорт отправлен автору.")


# ---------- /donate: поддержка звёздами ----------
@dp.message(Command("donate"))
async def cmd_donate(message: Message):
    await message.answer_invoice(
        title="Поддержка автора",
        description="Спасибо за поддержку! ❤️",
        payload="author_donate",
        currency="XTR",
        prices=[LabeledPrice(label="Звёзды", amount=50)],
        provider_token="",  # для XTR оставляем пустым
    )


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def on_successful_payment(message: Message):
    await message.answer("🙏 Спасибо за поддержку! Звёзды зачислены.")


# ---------- запуск ----------
async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())