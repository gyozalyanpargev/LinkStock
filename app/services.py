"""Магазины и всё, что видно на экране."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import case, delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import secret, sync, training_wb
from app.errors import DomainError, not_found
from app.models import TRAINING, WB, Event, Good, Order, Setting, Shop, StockDay, Stream
from app.schema import ensure_schema

INIT_LOCK = 720_550
SHOWN_DAYS = 120
SEASON_DAYS = 365
KEEP_EVENTS = 500


def init_database(session: Session) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": INIT_LOCK})
    ensure_schema(session.connection())


def get_setting(session: Session, key: str) -> str | None:
    return session.scalar(select(Setting.value).where(Setting.key == key))


def set_setting(session: Session, key: str, value: str) -> None:
    query = pg_insert(Setting).values(key=key, value=value[:300])
    session.execute(query.on_conflict_do_update(index_elements=["key"], set_={"value": value[:300]}))


# ---------------------------------------------------------------- магазины


def _check(token: str, now: datetime) -> tuple[str, secret.TokenInfo]:
    token = "".join(token.split())
    info = secret.inspect(token, now)
    if info.problems:
        raise DomainError(" ".join(info.problems), status=422, code="bad_token")
    return token, info


def look_at_token(token: str) -> dict[str, Any]:
    """Подсказка до подключения: что умеет ключ и чего в нём не хватает."""
    info = secret.inspect("".join(token.split()), sync.utcnow())
    return {"kind": info.kind, "until": info.until, "problems": info.problems, "warnings": info.warnings}


def add_shop(session: Session, name: str, token: str | None) -> int:
    """Без ключа подключается учебный магазин. Придуманное и настоящее вместе не живут."""
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": INIT_LOCK})
    kinds = set(session.scalars(select(Shop.kind)))
    now = sync.utcnow()
    if token is None:
        if kinds:
            raise DomainError("Учебный магазин подключается, только когда других нет.", code="has_shops")
        shop = Shop(kind=TRAINING, name=name, token=secret.lock(training_wb.TOKEN), token_tail="")
    else:
        if TRAINING in kinds:
            raise DomainError("Сначала удалите учебный магазин: придуманные продажи нельзя смешивать с настоящими.", code="has_training")
        token, info = _check(token, now)
        if info.seller and session.scalar(select(Shop.id).where(Shop.seller == info.seller)):
            raise DomainError("Этот магазин уже подключён. Чтобы сменить ключ, нажмите у него «Сменить ключ».", code="shop_exists")
        shop = Shop(kind=WB, name=name, token=secret.lock(token), token_tail=token[-4:], token_until=info.until, seller=info.seller)
    session.add(shop)
    session.flush()
    set_setting(session, "pushed_day", "")
    session.add_all(Stream(shop_id=shop.id, name=stream, next_at=now) for stream in (sync.ORDERS, sync.STOCK))
    sync.note(session, shop.id, "ok", f"Подключён магазин «{name}».")
    return shop.id


def _shop(session: Session, shop_id: int) -> Shop:
    shop = session.get(Shop, shop_id, with_for_update=True)
    if shop is None:
        raise not_found("Магазин не найден.")
    return shop


def change_token(session: Session, shop_id: int, token: str) -> None:
    shop = _shop(session, shop_id)
    if shop.kind != WB:
        raise DomainError("Учебному магазину ключ не нужен.", code="training")
    now = sync.utcnow()
    token, info = _check(token, now)
    if shop.seller and info.seller and info.seller != shop.seller:
        raise DomainError("Это ключ от другого магазина. Его продажи смешались бы с этими.", code="other_shop")
    shop.token, shop.token_tail, shop.token_until = secret.lock(token), token[-4:], info.until
    shop.seller = shop.seller or info.seller
    for s in session.scalars(select(Stream).where(Stream.shop_id == shop_id).with_for_update()):
        s.blocked, s.error, s.failures, s.next_at = False, None, 0, now
    sync.note(session, shop_id, "ok", "Ключ обновлён.")


def refresh(session: Session, shop_id: int) -> None:
    """«Обновить сейчас». Если WB велел ждать, ждём: торопить его бесполезно, он только продлит паузу."""
    _shop(session, shop_id)
    now = sync.utcnow()
    for s in session.scalars(select(Stream).where(Stream.shop_id == shop_id).with_for_update()):
        if s.step == "start" and not s.blocked and (s.error or s.finished_at and now - s.finished_at > timedelta(minutes=2)):
            s.next_at = now


def delete_shop(session: Session, shop_id: int) -> None:
    session.delete(_shop(session, shop_id))


# ---------------------------------------------------------------- экран


def overview(session: Session) -> dict[str, Any]:
    now = sync.utcnow()
    streams: dict[int, dict[str, Any]] = {}
    for s in session.scalars(select(Stream)):
        streams.setdefault(s.shop_id, {})[s.name] = {
            "state": _state(s, now), "error": s.error, "next_at": s.next_at, "finished_at": s.finished_at,
            "known_from": s.known_from, "known_to": s.known_to,
        }  # fmt: skip
    counts = dict(session.execute(select(Good.shop_id, func.count()).group_by(Good.shop_id)).all())
    shops = []
    for shop in session.scalars(select(Shop).order_by(Shop.id)):
        left = (shop.token_until - now).days if shop.token_until else None
        shops.append({
            "id": shop.id, "kind": shop.kind, "name": shop.name, "token_tail": shop.token_tail, "token_until": shop.token_until,
            "token_days": left, "goods": counts.get(shop.id, 0), "streams": streams.get(shop.id, {}),
        })  # fmt: skip
    events = session.execute(select(Event, Shop.name).outerjoin(Shop).order_by(Event.id.desc()).limit(60)).all()
    return {
        "now": now, "shops": shops, "days": _days(session, sync.moscow_today(now)), "season_days": SEASON_DAYS,
        "events": [{"id": e.id, "at": e.at, "level": e.level, "message": e.message, "shop": name} for e, name in events],
        "push": {"last": get_setting(session, "pushed_at"), "auto": get_setting(session, "auto_push") == "1", "error": get_setting(session, "push_error") or None},
    }  # fmt: skip


def _state(s: Stream, now: datetime) -> str:
    if s.blocked:
        return "blocked"
    if s.error:
        return "error"
    if s.step == "start" and s.finished_at and s.next_at > now:
        return "done"
    return "waiting" if s.next_at > now + timedelta(minutes=2) else "loading"


def _days(session: Session, today: date) -> list[dict[str, Any]]:
    """Заказы и остаток по дням по всем магазинам: видно, что накоплено и где пусто."""
    first = today - timedelta(days=SHOWN_DAYS)
    orders = session.execute(
        select(Order.day, func.sum(case((Order.cancelled, 0), else_=1)), func.sum(case((Order.cancelled, 1), else_=0)))
        .where(Order.day >= first, Order.day < today).group_by(Order.day)
    ).all()  # fmt: skip
    stock = dict(session.execute(select(StockDay.day, func.sum(StockDay.qty)).where(StockDay.day >= first).group_by(StockDay.day)).all())
    sold = {day: (int(good), int(bad)) for day, good, bad in orders}
    known = sorted(sold.keys() | stock.keys())
    if not known:
        return []
    return [
        {"day": day, "orders": sold.get(day, (0, 0))[0], "cancelled": sold.get(day, (0, 0))[1], "stock": int(stock[day]) if day in stock else None}
        for day in (known[0] + timedelta(days=i) for i in range((known[-1] - known[0]).days + 1))
    ]


def sweep_events(session: Session) -> None:
    edge = session.scalar(select(Event.id).order_by(Event.id.desc()).offset(KEEP_EVENTS).limit(1))
    if edge:
        session.execute(delete(Event).where(Event.id <= edge))


def set_auto(session: Session, on: bool) -> None:
    """Первый раз человек передаёт сам: так он увидит, что именно заменится в NextStock."""
    if on and not get_setting(session, "pushed_at"):
        raise DomainError("Сначала один раз передайте данные кнопкой «Передать в NextStock».", code="push_first")
    set_setting(session, "auto_push", "1" if on else "0")
