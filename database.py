import os
import ssl
from datetime import datetime, timezone, timedelta

from sqlalchemy import (
    BigInteger, String, DateTime, Boolean, Integer, Text, select, func, text
)
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

MSK = timezone(timedelta(hours=3))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_db_url(url: str) -> str:
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)

    if "?" in url:
        base, query = url.split("?", 1)
        params = [
            p for p in query.split("&")
            if not p.startswith("sslmode=") and not p.startswith("ssl=")
        ]
        url = base + ("?" + "&".join(params) if params else "")
    return url


_raw_url = os.getenv("DATABASE_URL")
if _raw_url:
    DATABASE_URL = _normalize_db_url(_raw_url)
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    connect_args = {"ssl": ssl_ctx}
else:
    DATABASE_URL = "sqlite+aiosqlite:///./timers.db"
    connect_args = {}

engine = create_async_engine(DATABASE_URL, echo=False, connect_args=connect_args)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    time_format: Mapped[str | None] = mapped_column(String(32), nullable=True)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EventPreset(Base):
    __tablename__ = "event_presets"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200), index=True)
    category: Mapped[str] = mapped_column(String(50), default="Праздник")
    target_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserTimer(Base):
    __tablename__ = "user_timers"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    title: Mapped[str] = mapped_column(String(200))
    target_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reminder_interval: Mapped[int] = mapped_column(Integer, default=0)
    reminder_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_reminders: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=True)
    last_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BugReport(Base):
    __tablename__ = "bug_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="new")
    admin_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StatsEvent(Base):
    __tablename__ = "stats_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    event_type: Mapped[str] = mapped_column(String(50), index=True)
    detail: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        if engine.dialect.name == "postgresql":
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS time_format VARCHAR(32)"))
            await conn.execute(text("ALTER TABLE user_timers ADD COLUMN IF NOT EXISTS reminder_config TEXT"))
            await conn.execute(text("ALTER TABLE user_timers ADD COLUMN IF NOT EXISTS sent_reminders TEXT"))
        else:
            for stmt in [
                "ALTER TABLE users ADD COLUMN time_format VARCHAR(32)",
                "ALTER TABLE user_timers ADD COLUMN reminder_config TEXT",
                "ALTER TABLE user_timers ADD COLUMN sent_reminders TEXT",
            ]:
                try:
                    await conn.execute(text(stmt))
                except Exception:
                    pass

    # Предустановленные праздники в МСК
    presets_data = [
        ("Новый год 2027", "Праздник", datetime(2027, 1, 1, 0, 0, tzinfo=MSK)),
        ("День защитника Отечества", "Праздник", datetime(2027, 2, 23, 0, 0, tzinfo=MSK)),
        ("Международный женский день", "Праздник", datetime(2027, 3, 8, 0, 0, tzinfo=MSK)),
        ("Праздник Весны и Труда", "Праздник", datetime(2027, 5, 1, 0, 0, tzinfo=MSK)),
        ("День Победы", "Праздник", datetime(2027, 5, 9, 0, 0, tzinfo=MSK)),
        ("День знаний", "Праздник", datetime(2027, 9, 1, 0, 0, tzinfo=MSK)),
    ]
    async with SessionLocal() as session:
        for title, category, target in presets_data:
            existing = (
                await session.execute(select(EventPreset).where(EventPreset.title == title))
            ).scalars().first()
            if existing:
                existing.target_date = target
                existing.category = category
            else:
                session.add(EventPreset(title=title, category=category, target_date=target))
        await session.commit()


async def register_or_update_user(user_id: int, username: str | None):
    async with SessionLocal() as session:
        user = await session.get(User, user_id)
        now = utcnow()
        if user:
            user.last_seen = now
            if username:
                user.username = username
        else:
            session.add(User(id=user_id, username=username, first_seen=now, last_seen=now))
        await session.commit()


async def log_event(event_type: str, user_id: int | None = None, detail: str | None = None):
    async with SessionLocal() as session:
        session.add(StatsEvent(user_id=user_id, event_type=event_type, detail=detail))
        await session.commit()
