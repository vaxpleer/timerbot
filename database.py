import os
import ssl
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, String, DateTime, Boolean, Integer, Text, select, func
)
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_db_url(url: str) -> str:
    """Приводит строку подключения к формату asyncpg и убирает SSL-параметры из URL."""
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)

    # Убираем sslmode и ssl из query-параметров, чтобы asyncpg не искал root.crt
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
    # Шифруем соединение, но НЕ проверяем сертификат (не нужен root.crt)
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

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # Telegram ID
    username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EventPreset(Base):
    """Предзаполненные события/праздники для поиска."""
    __tablename__ = "event_presets"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200), index=True)
    category: Mapped[str] = mapped_column(String(50), default="Праздник")
    target_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserTimer(Base):
    """Таймеры пользователя (созданные вручную или из поиска)."""
    __tablename__ = "user_timers"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    title: Mapped[str] = mapped_column(String(200))
    target_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reminder_interval: Mapped[int] = mapped_column(Integer, default=0)  # в минутах, 0 = без напоминаний
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=True)
    last_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BugReport(Base):
    __tablename__ = "bug_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="new")  # new / in_progress / closed
    admin_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StatsEvent(Base):
    """События для статистики использования бота."""
    __tablename__ = "stats_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    event_type: Mapped[str] = mapped_column(String(50), index=True)
    detail: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Заполняем предустановленные события, если таблица пуста
    async with SessionLocal() as session:
        count = await session.scalar(select(func.count(EventPreset.id)))
        if not count:
            presets = [
                EventPreset(title="Новый год 2027", category="Праздник",
                            target_date=datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)),
                EventPreset(title="День защитника Отечества", category="Праздник",
                            target_date=datetime(2027, 2, 23, 0, 0, tzinfo=timezone.utc)),
                EventPreset(title="Международный женский день", category="Праздник",
                            target_date=datetime(2027, 3, 8, 0, 0, tzinfo=timezone.utc)),
                EventPreset(title="Праздник Весны и Труда", category="Праздник",
                            target_date=datetime(2027, 5, 1, 0, 0, tzinfo=timezone.utc)),
                EventPreset(title="День Победы", category="Праздник",
                            target_date=datetime(2027, 5, 9, 0, 0, tzinfo=timezone.utc)),
                EventPreset(title="День знаний", category="Праздник",
                            target_date=datetime(2027, 9, 1, 0, 0, tzinfo=timezone.utc)),
            ]
            session.add_all(presets)
            await session.commit()


async def register_or_update_user(user_id: int, username: str | None):
    async with SessionLocal() as session:
        user = await session.get(User, user_id)
        now = utcnow()
        if user:
            user.last_seen = now
            user.username = username
        else:
            session.add(User(id=user_id, username=username, first_seen=now, last_seen=now))
        await session.commit()


async def log_event(event_type: str, user_id: int | None = None, detail: str | None = None):
    async with SessionLocal() as session:
        session.add(StatsEvent(user_id=user_id, event_type=event_type, detail=detail))
        await session.commit()
