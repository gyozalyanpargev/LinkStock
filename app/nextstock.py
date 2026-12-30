"""Передача накопленного в NextStock: тем же файлом Excel, который туда можно загрузить и руками."""

from __future__ import annotations

import io
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import services, sync
from app.database import run_in_transaction, run_snapshot
from app.errors import DomainError
from app.models import TRAINING, Good, Order, OrderHole, Shop, StockDay, StockReport, Stream

URL = "http://127.0.0.1:8086"
SOURCE, TRAINING_SOURCE = "LinkStock", "LinkStock, учебный магазин"
SKU_LIMIT, NAME_LIMIT, CATEGORY_LIMIT = 40, 160, 60
RECENT_DAYS = 95  # отмены приходят задним числом, поэтому каждый раз передаём последние три месяца целиком


@dataclass
class Pack:
    first: date
    last: date
    goods: dict[str, tuple[str, str, float]]  # артикул → название, категория, цена
    sales: dict[tuple[date, str], int]
    stock: dict[tuple[date, str], int]


def sku_of(good: Good) -> str:
    base, tail = good.article.strip() or f"WB{good.nm_id}", f"/{good.size}" if good.size else ""
    code = " ".join(f"{base}{tail}".split())
    return code if len(code) <= SKU_LIMIT else f"WB{good.nm_id}{tail}"[:SKU_LIMIT]


def collect(session: Session, recent: bool) -> Pack:
    """Только дни, за которые у всех магазинов есть и заказы, и остатки."""
    streams = session.scalars(select(Stream)).all()
    if not streams:
        raise DomainError("Сначала подключите магазин.", code="no_shops")
    if any(s.known_to is None for s in streams):
        raise DomainError("Данные ещё загружаются. Подождите, пока у магазина появятся и заказы, и остатки.", code="not_ready")
    last = min(s.known_to for s in streams)
    first = max(s.known_from for s in streams if s.name == sync.ORDERS)
    if recent:
        first = max(first, last - timedelta(days=RECENT_DAYS - 1))
    if first > last:
        raise DomainError("Общих дней с данными пока нет.", code="not_ready")

    codes, goods, by_shop = {}, {}, defaultdict(list)
    prices = dict(session.execute(
        select(Order.good_id, func.avg(Order.price)).where(Order.price > 0, Order.day > last - timedelta(days=30)).group_by(Order.good_id)
    ).all())  # fmt: skip
    for g in session.scalars(select(Good).order_by(Good.id)):
        code = codes[g.id] = sku_of(g)
        by_shop[g.shop_id].append(g.id)
        name = (g.name or g.article or code) + (f", {g.size}" if g.size else "")
        price = float(prices.get(g.id) or 0)
        old = goods.get(code)
        goods[code] = (name[:NAME_LIMIT], g.subject[:CATEGORY_LIMIT], price or (old[2] if old else 0))

    sales: dict[tuple[date, str], int] = defaultdict(int)
    query = select(Order.day, Order.good_id, func.count()).where(Order.cancelled.is_(False), Order.day.between(first, last))
    for day, good, qty in session.execute(query.group_by(Order.day, Order.good_id)):
        sales[day, codes[good]] += qty
    for day in (first, last):  # границы периода: день без заказов тоже известен, просто в нём ноль
        sales[day, next(iter(goods))] += 0

    stock: dict[tuple[date, str], int] = defaultdict(int)
    reported = defaultdict(set)
    for shop_id, day in session.execute(select(StockReport.shop_id, StockReport.day).where(StockReport.day.between(first, last))):
        reported[shop_id].add(day)
    shared = set.intersection(*(reported[shop_id] for shop_id in by_shop)) if by_shop else set()
    for good, code in codes.items():
        for day in shared:
            stock[day, code] += 0  # товара нет в отчёте за этот день: на складах его не было
    for good, day, qty in session.execute(select(StockDay.good_id, StockDay.day, StockDay.qty).where(StockDay.day.between(first, last))):
        if day in shared:
            stock[day, codes[good]] += qty
    # Дни, за которые заказы пропали, нельзя показать как «никто не покупал»: отмечаем, что товара не было.
    for hole in session.scalars(select(OrderHole)):
        day = max(hole.first, first)
        while day <= min(hole.last, last):
            for code in goods:
                stock[day, code] = 0
            day += timedelta(days=1)
    return Pack(first, last, goods, dict(sales), dict(stock))


def to_excel(pack: Pack) -> bytes:
    book = Workbook(write_only=True)

    def sheet(name: str, head: tuple[str, ...], width: tuple[int, ...]):
        page = book.create_sheet(name)
        for letter, size in zip("ABCDEFG", width):
            page.column_dimensions[letter].width = size
        page.append(head)
        return page

    def words(page, value: str) -> WriteOnlyCell:
        cell = WriteOnlyCell(page, value)
        cell.data_type = "s"  # артикул «=1» должен остаться текстом
        return cell

    page = sheet("Товары", ("Артикул", "Название", "Категория", "Цена"), (22, 46, 24, 12))
    for code, (name, category, price) in sorted(pack.goods.items()):
        page.append((words(page, code), words(page, name), words(page, category) if category else None, round(price, 2) or None))
    for title, rows in (("Продажи", pack.sales), ("Остатки", pack.stock)):
        page = sheet(title, ("Дата", "Артикул", "Количество"), (13, 22, 13))
        for (day, code), qty in sorted(rows.items()):
            cell = WriteOnlyCell(page, day)
            cell.number_format = "DD.MM.YYYY"
            page.append((cell, words(page, code), qty))
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


# ---------------------------------------------------------------- разговор с NextStock


def _ask(http: httpx.Client, method: str, path: str, **more: Any) -> dict[str, Any]:
    try:
        answer = http.request(method, f"{os.getenv('NEXTSTOCK_URL') or URL}{path}", **more)
        body = answer.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise DomainError("NextStock не отвечает. Запустите его на этом же компьютере и повторите.", status=503, code="nextstock_off") from exc
    if answer.status_code >= 400:
        errors = (body.get("report") or {}).get("errors") or []
        raise DomainError("NextStock не принял данные: " + (" ".join(errors[:3]) or str(body.get("detail"))), code="nextstock_refused")
    return body


def push(http: httpx.Client, *, check_only: bool = False, replace: bool = False) -> dict[str, Any]:
    """check_only: только показать, что получится."""
    if _ask(http, "GET", "/api/health").get("app") != "NextStock":
        raise DomainError("По адресу NextStock отвечает другая программа.", code="nextstock_off")
    there = _ask(http, "GET", "/api/plan")
    training = run_snapshot(lambda s: TRAINING in s.scalars(select(Shop.kind)).all())
    if training and not there.get("invented") and there.get("source") != TRAINING_SOURCE:
        raise DomainError("В NextStock лежат ваши данные, учебные туда передавать нельзя.", code="own_data")
    if not training and there.get("source") == TRAINING_SOURCE:
        replace = True  # учебные товары не должны остаться рядом с настоящими
    pack = run_snapshot(lambda s: collect(s, recent=not (there.get("invented") or replace)))
    data = to_excel(pack)
    query = {"replace": replace}
    report = _ask(http, "POST", "/api/import/check", params=query, content=data)
    if not report["ok"]:
        raise DomainError("NextStock не принял данные: " + " ".join(report["errors"][:3]), code="nextstock_refused")
    result = {"first": pack.first, "last": pack.last, "report": report}
    if not check_only:
        name = TRAINING_SOURCE if training else SOURCE
        _ask(http, "POST", "/api/import", params={**query, "name": name}, content=data)
        run_in_transaction(lambda s: _remember(s, pack))
    return result


def _remember(session: Session, pack: Pack) -> None:
    services.set_setting(session, "pushed_at", sync.utcnow().isoformat())
    services.set_setting(session, "pushed_day", str(pack.last))
    services.set_setting(session, "push_error", "")
    sync.note(session, None, "ok", f"Передано в NextStock: с {pack.first:%d.%m.%Y} по {pack.last:%d.%m.%Y}.")


def auto_push(http: httpx.Client, now: datetime) -> None:
    """После ночной загрузки. NextStock выключен: пробуем раз в 10 минут, журнал не засоряем."""

    def due(session: Session) -> bool:
        get = lambda key: services.get_setting(session, key)  # noqa: E731
        if get("auto_push") != "1" or (get("push_retry") or "") > now.isoformat():
            return False
        days = [s.known_to for s in session.scalars(select(Stream))]
        if not days or None in days or str(min(days)) <= (get("pushed_day") or ""):
            return False
        services.set_setting(session, "push_retry", (now + timedelta(minutes=10)).isoformat())
        return True

    if run_in_transaction(due):
        try:
            push(http)
        except DomainError as problem:
            text = problem.message

            def work(session: Session) -> None:
                if services.get_setting(session, "push_error") != text:
                    sync.note(session, None, "error", text)
                services.set_setting(session, "push_error", text)

            run_in_transaction(work)
