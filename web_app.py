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

    @app.post("/webhook")
    async def telegram_webhook(request: Request):
        try:
            body = await request.json()
            update = Update.model_validate(body)
            await dp.feed_update(bot, update)
        except Exception as e:
            logging.exception("Ошибка обработки вебхука: %s", e)
        return {"ok": True}

    @app.get("/api/bootstrap")
    async def api_bootstrap(user_id: int = Depends(get_user_id)):
        now = utcnow()
        async with SessionLocal() as session:
            timers_rows = await session.execute(
                select(UserTimer)
                .where(UserTimer.user_id == user_id)
                .order_by(UserTimer.target_date.asc())
            )
            timers = timers_rows.scalars().all()

            presets_rows = await session.execute(
                select(EventPreset).order_by(EventPreset.target_date.asc())
            )
            presets = presets_rows.scalars().all()

        favorites_future = [t for t in timers if t.is_favorite and t.target_date > now]
        presets_future = [p for p in presets if p.target_date > now]

        nearest = None
        if favorites_future:
            nearest = {"source": "favorite", **serialize_timer(favorites_future[0])}
        elif presets_future:
            nearest = {"source": "preset", **serialize_preset(presets_future[0])}
        elif timers:
            nearest = {"source": "favorite", **serialize_timer(timers[-1])}

        await log_event("webapp_open", user_id)

        return {
            "user_id": user_id,
            "timers": [serialize_timer(t) for t in timers],
            "favorites": [serialize_timer(t) for t in timers if t.is_favorite],
            "presets": [serialize_preset(p) for p in presets],
            "nearest": nearest,
        }

    @app.get("/api/search")
    async def api_search(q: str = "", user_id: int = Depends(get_user_id)):
        async with SessionLocal() as session:
            stmt = select(EventPreset).order_by(EventPreset.target_date.asc())
            if q.strip():
                like = f"%{q.strip()}%"
                stmt = stmt.where(EventPreset.title.ilike(like) | EventPreset.category.ilike(like))
            rows = await session.execute(stmt)
            presets = rows.scalars().all()
        return {"results": [serialize_preset(p) for p in presets]}

    @app.post("/api/timers")
    async def api_create_timer(body: TimerCreate, user_id: int = Depends(get_user_id)):
        async with SessionLocal() as session:
            title = body.title
            target_dt = parse_iso_dt(body.target_date) if body.target_date else None

            if body.preset_id:
                preset = await session.get(EventPreset, body.preset_id)
                if not preset:
                    raise HTTPException(status_code=404, detail="Preset not found")
                title = preset.title
                target_dt = preset.target_date

            if not title or not target_dt:
                raise HTTPException(status_code=400, detail="title and target_date required")

            existing_rows = await session.execute(
                select(UserTimer).where(
                    UserTimer.user_id == user_id,
                    UserTimer.title == title,
                    UserTimer.target_date == target_dt,
                )
            )
            existing = existing_rows.scalars().first()
            if existing:
                existing.is_favorite = body.is_favorite
                existing.reminder_interval = body.reminder_interval
                existing.last_reminded_at = None
                timer = existing
            else:
                timer = UserTimer(
                    user_id=user_id,
                    title=title,
                    target_date=target_dt,
                    reminder_interval=body.reminder_interval,
                    is_favorite=body.is_favorite,
                )
                session.add(timer)

            await session.commit()
            await session.refresh(timer)
            await log_event("timer_created", user_id, title)
            return serialize_timer(timer)

    @app.patch("/api/timers/{timer_id}")
    async def api_update_timer(timer_id: int, body: TimerUpdate, user_id: int = Depends(get_user_id)):
        async with SessionLocal() as session:
            timer = await session.get(UserTimer, timer_id)
            if not timer or timer.user_id != user_id:
                raise HTTPException(status_code=404, detail="Timer not found")

            if body.title is not None:
                timer.title = body.title
            if body.target_date is not None:
                timer.target_date = parse_iso_dt(body.target_date)
            if body.reminder_interval is not None:
                timer.reminder_interval = max(0, body.reminder_interval)
                timer.last_reminded_at = None
            if body.is_favorite is not None:
                timer.is_favorite = body.is_favorite

            await session.commit()
            await session.refresh(timer)
            return serialize_timer(timer)

    @app.delete("/api/timers/{timer_id}")
    async def api_delete_timer(timer_id: int, user_id: int = Depends(get_user_id)):
        async with SessionLocal() as session:
            timer = await session.get(UserTimer, timer_id)
            if not timer or timer.user_id != user_id:
                raise HTTPException(status_code=404, detail="Timer not found")
            await session.delete(timer)
            await session.commit()
        return {"ok": True}

    @app.post("/api/donate")
    async def api_donate(user_id: int = Depends(get_user_id)):
        try:
            await bot.send_invoice(
                chat_id=user_id,
                title="Поддержка автора",
                description="Спасибо за поддержку! ❤️",
                payload="author_donate",
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label="Звёзды", amount=50)],
            )
            await log_event("donate_click", user_id, "webapp")
        except Exception as e:
            logging.exception("Donate error: %s", e)
            raise HTTPException(status_code=500, detail="Не удалось отправить счёт")
        return {"ok": True}

    app.mount("/", StaticFiles(directory="webapp", html=True), name="webapp")
    return app
