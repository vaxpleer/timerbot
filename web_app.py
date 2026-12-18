import logging
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher
from aiogram.types import LabeledPrice, Update
from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select

from database import (
    SessionLocal, EventPreset, UserTimer, register_or_update_user, log_event, utcnow
)

BOT_TOKEN = None


class TimerCreate(BaseModel):
    title: str | None = None
    target_date: str | None = None
    preset_id: int | None = None
    reminder_interval: int = 0
    is_favorite: bool = True


class TimerUpdate(BaseModel):
    title: str | None = None
    target_date: str | None = None
    reminder_interval: int | None = None
    is_favorite: bool | None = None


def serialize_timer(t: UserTimer):
    return {
        "id": t.id,
        "title": t.title,
        "target_date": t.target_date.isoformat(),
        "reminder_interval": t.reminder_interval,
        "is_favorite": t.is_favorite,
        "last_reminded_at": t.last_reminded_at.isoformat() if t.last_reminded_at else None,
    }


def serialize_preset(p: EventPreset):
    return {
        "id": p.id,
        "title": p.title,
        "category": p.category,
        "target_date": p.target_date.isoformat(),
        "description": p.description,
    }


def parse_iso_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def create_app(bot: Bot, bot_token: str, dp: Dispatcher) -> FastAPI:
    global BOT_TOKEN
    BOT_TOKEN = bot_token
    app = FastAPI(title="Timers Mini App")

    async def get_user_id(request: Request) -> int:
        init_data = request.headers.get("X-Init-Data") or request.query_params.get("initData")
        if not init_data:
            raise HTTPException(status_code=401, detail="Missing initData")
        try:
            try:
                parsed = safe_parse_webapp_init_data(token=BOT_TOKEN, init_data=init_data)
            except TypeError:
                parsed = safe_parse_webapp_init_data(bot_token=BOT_TOKEN, init_data=init_data)
            if not parsed.user:
                raise HTTPException(status_code=401, detail="No user in initData")
            return parsed.user.id
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=401, detail=f"Invalid initData: {e}")

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    # ---------- ВЕБХУК ДЛЯ TELEGRAM ----------
    @app.post("/webhook")
    async def telegram_webhook(request: Request):
        body = await request.json()
        update = Update.model_validate(body)
        await dp.feed_update(bot, update)
        return {"ok": True}

    @app.get("/api/bootstrap")
    async def api_bootstrap(user_id: int = Depends(get_user_id)):
        # ... код без изменений ...
        pass

    # ... остальные эндпоинты (/api/search, /api/timers и т.д.) без изменений ...

    app.mount("/", StaticFiles(directory="webapp", html=True), name="webapp")
    return app
