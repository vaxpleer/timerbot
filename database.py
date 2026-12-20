import os
import ssl
from datetime import datetime, timezone, timedelta

from sqlalchemy import (
    BigInteger, String, DateTime, Boolean, Integer, Text, select, text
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

    presets_data = [
        # Праздники
        ("Новый год 2027", "Праздник", datetime(2027, 1, 1, 0, 0, tzinfo=MSK), "Главный праздник года"),
        ("Рождество Христово", "Праздник", datetime(2027, 1, 7, 0, 0, tzinfo=MSK), "Православное Рождество"),
        ("Старый Новый год", "Праздник", datetime(2027, 1, 14, 0, 0, tzinfo=MSK), "Встреча Нового года по юлианскому календарю"),
        ("День святого Валентина", "Праздник", datetime(2027, 2, 14, 0, 0, tzinfo=MSK), "День всех влюблённых"),
        ("День защитника Отечества", "Праздник", datetime(2027, 2, 23, 0, 0, tzinfo=MSK), "23 февраля"),
        ("Масленица 2027", "Праздник", datetime(2027, 3, 8, 0, 0, tzinfo=MSK), "Проводы зимы"),
        ("Международный женский день", "Праздник", datetime(2027, 3, 8, 0, 0, tzinfo=MSK), "8 Марта"),
        ("День смеха", "Праздник", datetime(2027, 4, 1, 0, 0, tzinfo=MSK), "1 апреля"),
        ("День космонавтики", "Праздник", datetime(2027, 4, 12, 0, 0, tzinfo=MSK), "12 апреля"),
        ("Праздник Весны и Труда", "Праздник", datetime(2027, 5, 1, 0, 0, tzinfo=MSK), "1 Мая"),
        ("День Победы", "Праздник", datetime(2027, 5, 9, 0, 0, tzinfo=MSK), "9 Мая"),
        ("День России", "Праздник", datetime(2027, 6, 12, 0, 0, tzinfo=MSK), "12 июня"),
        ("День знаний", "Праздник", datetime(2027, 9, 1, 0, 0, tzinfo=MSK), "1 Сентября"),
        ("День программиста", "Праздник", datetime(2027, 9, 13, 0, 0, tzinfo=MSK), "256-й день года"),
        ("Хэллоуин", "Праздник", datetime(2027, 10, 31, 0, 0, tzinfo=MSK), "Ночь на 1 ноября"),
        ("День народного единства", "Праздник", datetime(2027, 11, 4, 0, 0, tzinfo=MSK), "4 ноября"),

        # Распродажи и фестивали
        ("VK Fest 2027", "Фестиваль", datetime(2027, 7, 17, 12, 0, tzinfo=MSK), "Музыкальный фестиваль VK"),
        ("Comic Con Russia 2027", "Фестиваль", datetime(2027, 9, 24, 10, 0, tzinfo=MSK), "Фестиваль гик-культуры и комиксов"),
        ("ИгроМир 2027", "Фестиваль", datetime(2027, 11, 11, 10, 0, tzinfo=MSK), "Выставка видеоигр и интерактивных развлечений"),
        ("gamescom 2027", "Фестиваль", datetime(2027, 8, 25, 10, 0, tzinfo=MSK), "Крупнейшая игровая выставка в Кёльне"),
        ("Tokyo Game Show 2027", "Фестиваль", datetime(2027, 9, 23, 10, 0, tzinfo=MSK), "Игровая выставка в Токио"),
        ("Black Friday 2027", "Распродажа", datetime(2027, 11, 26, 0, 0, tzinfo=MSK), "Чёрная пятница"),
        ("Киберпонедельник 2027", "Распродажа", datetime(2027, 11, 29, 0, 0, tzinfo=MSK), "Онлайн-распродажа после Чёрной пятницы"),

        # Презентации брендов
        ("Samsung Galaxy Unpacked (зима 2027)", "Презентация", datetime(2027, 1, 26, 20, 0, tzinfo=MSK), "Презентация Samsung Galaxy S27"),
        ("Xiaomi Global Launch 2027", "Презентация", datetime(2027, 2, 28, 15, 0, tzinfo=MSK), "Презентация новых смартфонов Xiaomi"),
        ("Nintendo Direct 2027", "Презентация", datetime(2027, 2, 10, 17, 0, tzinfo=MSK), "Презентация игр Nintendo"),
        ("Huawei Pura / Mate Launch 2027", "Презентация", datetime(2027, 3, 20, 16, 0, tzinfo=MSK), "Презентация Huawei"),
        ("Google I/O 2027", "Презентация", datetime(2027, 5, 18, 20, 0, tzinfo=MSK), "Конференция Google для разработчиков"),
        ("Sony PlayStation Showcase 2027", "Презентация", datetime(2027, 6, 4, 23, 0, tzinfo=MSK), "Презентация игр PlayStation"),
        ("Apple WWDC 2027", "Презентация", datetime(2027, 6, 8, 20, 0, tzinfo=MSK), "Конференция Apple для разработчиков"),
        ("Xbox Games Showcase 2027", "Презентация", datetime(2027, 6, 13, 20, 0, tzinfo=MSK), "Презентация игр Xbox"),
        ("Samsung Galaxy Unpacked (лето 2027)", "Презентация", datetime(2027, 7, 27, 16, 0, tzinfo=MSK), "Презентация Galaxy Z Fold/Flip 8"),
        ("Apple Event (осень 2027)", "Презентация", datetime(2027, 9, 14, 20, 0, tzinfo=MSK), "Презентация iPhone 19"),
        ("The International 2027 (Dota 2)", "Киберспорт", datetime(2027, 9, 15, 12, 0, tzinfo=MSK), "Главный турнир по Dota 2"),
        ("Олимпийские игры 2028", "Спорт", datetime(2028, 7, 14, 20, 0, tzinfo=MSK), "Летние Олимпийские игры в Лос-Анджелесе"),
    ]

    async with SessionLocal() as session:
        for title, category, target, desc in presets_data:
            existing = (
                await session.execute(select(EventPreset).where(EventPreset.title == title))
            ).scalars().first()
            if existing:
                existing.target_date = target
                existing.category = category
                existing.description = desc
            else:
                session.add(EventPreset(
                    title=title,
                    category=category,
                    target_date=target,
                    description=desc,
                ))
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
