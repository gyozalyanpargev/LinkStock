"""Таблицы. Главная ценность этой базы: история, которую сама площадка хранит только 90 дней."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Index, Numeric, String, Text, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

WB, TRAINING = "wb", "training"
Moment = DateTime(timezone=True)


class Base(DeclarativeBase):
    pass


class Shop(Base):
    __tablename__ = "shops"
    __table_args__ = (CheckConstraint("kind IN ('wb', 'training')", name="known_kind"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))
    name: Mapped[str] = mapped_column(String(80))
    token: Mapped[str] = mapped_column(Text)  # зашифрован, см. app/secret.py
    token_tail: Mapped[str] = mapped_column(String(8))  # последние символы: узнать ключ в лицо, не раскрывая его
    token_until: Mapped[datetime | None] = mapped_column(Moment)
    seller: Mapped[str | None] = mapped_column(String(64))  # id продавца из токена: новый ключ обязан быть от того же магазина
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())


class Stream(Base):
    """Одно из двух: orders или stock. Состояние хранится здесь, поэтому перезапуск программы ничего не теряет."""

    __tablename__ = "streams"

    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(12), primary_key=True)
    step: Mapped[str] = mapped_column(String(12), default="start", server_default="start")
    next_at: Mapped[datetime] = mapped_column(Moment)  # раньше этого времени площадку не трогаем
    cursor: Mapped[str | None] = mapped_column(String(64))  # до какого изменения заказы уже прочитаны
    report_id: Mapped[str | None] = mapped_column(String(36))
    report_from: Mapped[date | None]
    report_to: Mapped[date | None]
    known_from: Mapped[date | None]  # с этого дня данные полные
    known_to: Mapped[date | None]  # по этот день включительно
    finished_at: Mapped[datetime | None] = mapped_column(Moment)
    failures: Mapped[int] = mapped_column(default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)
    blocked: Mapped[bool] = mapped_column(default=False, server_default=text("false"))  # ждёт человека: ключ не подходит


class Good(Base):
    """Товар площадки: артикул и размер. Закупают размеры, поэтому и считаем по ним."""

    __tablename__ = "goods"

    id: Mapped[int] = mapped_column(primary_key=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"))
    nm_id: Mapped[int] = mapped_column(BigInteger)
    size: Mapped[str] = mapped_column(String(80))  # пусто: товар без размеров
    article: Mapped[str] = mapped_column(String(200), default="")
    name: Mapped[str] = mapped_column(String(300), default="")
    subject: Mapped[str] = mapped_column(String(200), default="")

    __table_args__ = (Index("one_good", "shop_id", "nm_id", "size", unique=True),)


class Order(Base):
    """Одна строка: одна заказанная штука."""

    __tablename__ = "orders"

    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), primary_key=True)
    srid: Mapped[str] = mapped_column(String(120), primary_key=True)
    good_id: Mapped[int] = mapped_column(ForeignKey("goods.id", ondelete="CASCADE"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)  # по московскому времени, как в кабинете
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    cancelled: Mapped[bool]


class StockDay(Base):
    """Остаток на 23:59 по всем складам вместе."""

    __tablename__ = "stock_days"
    __table_args__ = (CheckConstraint("qty >= 0", name="qty_not_negative"),)

    good_id: Mapped[int] = mapped_column(ForeignKey("goods.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True, index=True)
    qty: Mapped[int]


class StockReport(Base):
    """Дни, за которые остатки получены. Товара нет в отчёте такого дня: значит, его не было ни на одном складе."""

    __tablename__ = "stock_reports"

    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)


class OrderHole(Base):
    """Дни, заказы за которые пропали: программа стояла дольше 90 дней, а WB старше не отдаёт."""

    __tablename__ = "order_holes"

    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), primary_key=True)
    first: Mapped[date] = mapped_column(Date, primary_key=True)
    last: Mapped[date]


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    shop_id: Mapped[int | None] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    level: Mapped[str] = mapped_column(String(8))  # ok | wait | error
    message: Mapped[str] = mapped_column(Text)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(String(300))
