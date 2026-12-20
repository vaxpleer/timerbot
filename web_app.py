import json
import logging
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher
from aiogram.types import LabeledPrice, Update
from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select, func

from database import (
    SessionLocal, EventPreset, UserTimer, User, log_event, utcnow
)

BOT_TOKEN = None


class TimerCreate(BaseModel):
    title: str | None = None
    target_date: str | None = None
    preset_id: int | None = None
    reminder_interval: int = 0
    reminder_config: dict | None = None
    is_favorite: bool = True


class TimerUpdate(BaseModel):
    title: str | None = None
    target_date: str | None = None
    reminder_interval: int | None = None
    reminder_config: dict | None = None
    is_favorite: bool | None = None


class SettingsUpdate(BaseModel):
    time_format: str | None = None


def _parse_json(val: str | None):
    if not val:
        return None
    try:
        return json.loads(val)
    except Exception:
        return None


def serialize_timer(t: UserTimer, fav_counts: dict | None = None):
    cfg = _parse_json(t.reminder_config)
    if cfg is None:
        cfg = {"type": "interval", "minutes": t.reminder_interval} if t.reminder_interval > 0 else {"type": "none"}
    count = 0
    if fav_counts:
        count = fav_counts.get(t.title, 0)
    return {
        "id": t.id,
        "title": t.title,
        "target_date": t.target_date.isoformat(),
        "reminder_interval": t.reminder_interval,
        "reminder_config": cfg,
        "is_favorite": t.is_favorite,
        "fav_count": count,
        "last_reminded_at": t.last_reminded_at.isoformat() if t.last_reminded_at else None,
    }


def serialize_preset(p: EventPreset, fav_counts: dict | None = None):
    count = 0
    if fav_counts:
        count = fav_counts.get(p.title, 0)
    return {
        "id": p.id,
        "title": p.title,
        "category": p.category,
        "target_date": p.target_date.isoformat(),
        "description": p.description,
        "fav_count": count,
    }


def parse_iso_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def create_app(bot: Bot, bot_token: str, dp: Dispatcher, on_trigger_error=None) -> FastAPI:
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

    async def get_fav_counts(session) -> dict:
        rows = await session.execute(
            select(UserTimer.title, func.count(UserTimer.id))
            .where(UserTimer.is_favorite.is_(True))
            .group_by(UserTimer.title)
        )
        return {title: int(cnt) for title, cnt in rows.all()}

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
            user = await session.get(User, user_id)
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

            fav_counts = await get_fav_counts(session)

        favorites_future = [t for t in timers if t.is_favorite and t.target_date > now]
        presets_future = [p for p in presets if p.target_date > now]

        nearest = None
        if favorites_future:
            nearest = {"source": "favorite", **serialize_timer(favorites_future[0], fav_counts)}
        elif presets_future:
            nearest = {"source": "preset", **serialize_preset(presets_future[0], fav_counts)}
        elif timers:
            nearest = {"source": "favorite", **serialize_timer(timers[-1], fav_counts)}

        await log_event("webapp_open", user_id)

        return {
            "user_id": user_id,
            "time_format": (user.time_format if user and user.time_format else "dhns"),
            "timers": [serialize_timer(t, fav_counts) for t in timers],
            "favorites": [serialize_timer(t, fav_counts) for t in timers if t.is_favorite],
            "presets": [serialize_preset(p, fav_counts) for p in presets],
            "nearest": nearest,
        }

    @app.get("/api/settings")
    async def api_get_settings(user_id: int = Depends(get_user_id)):
        async with SessionLocal() as session:
            user = await session.get(User, user_id)
            return {"time_format": (user.time_format if user and user.time_format else "dhns")}

    @app.patch("/api/settings")
    async def api_update_settings(body: SettingsUpdate, user_id: int = Depends(get_user_id)):
        async with SessionLocal() as session:
            user = await session.get(User, user_id)
            if not user:
                user = User(id=user_id)
                session.add(user)
            if body.time_format:
                user.time_format = body.time_format
            await session.commit()
            return {"ok": True, "time_format": user.time_format or "dhns"}

    @app.get("/api/search")
    async def api_search(q: str = "", user_id: int = Depends(get_user_id)):
        async with SessionLocal() as session:
            presets_rows = await session.execute(
                select(EventPreset).order_by(EventPreset.target_date.asc())
            )
            presets = presets_rows.scalars().all()
            timers_rows = await session.execute(
                select(UserTimer)
                .where(UserTimer.user_id == user_id)
                .order_by(UserTimer.target_date.asc())
            )
            timers = timers_rows.scalars().all()
            fav_counts = await get_fav_counts(session)

        ql = q.strip().lower()

        combined = []
        user_titles = set()
        for t in timers:
            user_titles.add(t.title.lower())
            if ql and ql not in t.title.lower():
                continue
            item = {
                "source": "favorite",
                **serialize_timer(t, fav_counts),
                "is_user": True,
            }
            combined.append(item)

        for p in presets:
            if p.title.lower() in user_titles:
                continue
            if ql and ql not in p.title.lower() and ql not in (p.category or "").lower():
                continue
            item = {
                "source": "preset",
                **serialize_preset(p, fav_counts),
                "is_user": False,
            }
            combined.append(item)

        combined.sort(key=lambda x: (
            0 if (x.get("is_user") and x.get("is_favorite")) else 1,
            -(x.get("fav_count") or 0),
            x.get("target_date") or "",
        ))
        return {"results": combined}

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

            if body.reminder_config is not None:
                cfg = body.reminder_config
            elif body.reminder_interval and body.reminder_interval > 0:
                cfg = {"type": "interval", "minutes": body.reminder_interval}
            elif body.preset_id:
                cfg = {"type": "interval", "minutes": 1440}
            else:
                cfg = {"type": "none"}

            interval_val = int(cfg.get("minutes", 0)) if cfg.get("type") == "interval" else 0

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
                existing.reminder_interval = interval_val
                existing.reminder_config = json.dumps(cfg, ensure_ascii=False)
                existing.sent_reminders = "[]"
                existing.last_reminded_at = None
                timer = existing
            else:
                timer = UserTimer(
                    user_id=user_id,
                    title=title,
                    target_date=target_dt,
                    reminder_interval=interval_val,
                    reminder_config=json.dumps(cfg, ensure_ascii=False),
                    sent_reminders="[]",
                    is_favorite=body.is_favorite,
                )
                session.add(timer)

            await session.commit()
            await session.refresh(timer)
            await log_event("timer_created", user_id, title)
            fav_counts = await get_fav_counts(session)
            return serialize_timer(timer, fav_counts)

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
            if body.is_favorite is not None:
                timer.is_favorite = body.is_favorite

            if body.reminder_config is not None:
                cfg = body.reminder_config
                timer.reminder_config = json.dumps(cfg, ensure_ascii=False)
                timer.reminder_interval = int(cfg.get("minutes", 0)) if cfg.get("type") == "interval" else 0
                timer.sent_reminders = "[]"
                timer.last_reminded_at = None
            elif body.reminder_interval is not None:
                val = max(0, body.reminder_interval)
                timer.reminder_interval = val
                cfg = {"type": "interval", "minutes": val} if val > 0 else {"type": "none"}
                timer.reminder_config = json.dumps(cfg, ensure_ascii=False)
                timer.sent_reminders = "[]"
                timer.last_reminded_at = None

            await session.commit()
            await session.refresh(timer)
            fav_counts = await get_fav_counts(session)
            return serialize_timer(timer, fav_counts)

    @app.delete("/api/timers/{timer_id}")
    async def api_delete_timer(timer_id: int, user_id: int = Depends(get_user_id)):
        async with SessionLocal() as session:
            timer = await session.get(UserTimer, timer_id)
            if not timer or timer.user_id != user_id:
                raise HTTPException(status_code=404, detail="Timer not found")
            await session.delete(timer)
            await session.commit()
        return {"ok": True}

    @app.post("/api/report_bug")
    async def api_report_bug(user_id: int = Depends(get_user_id)):
        if on_trigger_error:
            await on_trigger_error(user_id)
        await log_event("bug_report_triggered", user_id, "webapp")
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
        except Exception as e1:
            logging.exception("Donate error (provider_token=''): %s", e1)
            try:
                await bot.send_invoice(
                    chat_id=user_id,
                    title="Поддержка автора",
                    description="Спасибо за поддержку! ❤️",
                    payload="author_donate",
                    currency="XTR",
                    prices=[LabeledPrice(label="Звёзды", amount=50)],
                )
                await log_event("donate_click", user_id, "webapp")
            except Exception as e2:
                logging.exception("Donate error (fallback): %s", e2)
                raise HTTPException(
                    status_code=500,
                    detail=f"Не удалось отправить счёт: {e1} | {e2}"
                )
        return {"ok": True}

    app.mount("/", StaticFiles(directory="webapp", html=True), name="webapp")
    return app
