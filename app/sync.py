"""Ежедневная загрузка. Каждый вызов step делает один небольшой шаг и сразу запоминает его в базе.

Поэтому программу можно закрыть в любой момент: после запуска она продолжит с того же места.
Пока ждём ответа площадки, транзакция не открыта.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import httpx
from sqlalchemy import delete, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import secret, training_wb, wb
from app.database import engine, run_in_transaction
from app.errors import DomainError
from app.models import TRAINING, Event, Good, OrderHole, Shop, StockReport, Stream

ORDERS, STOCK = "orders", "stock"
NAMES = {ORDERS: "Заказы", STOCK: "Остатки"}
DAILY_AT = time(4, 20)  # по Москве: вчерашний день уже закрыт, а площадка не загружена
REPORT_PATIENCE = timedelta(hours=8)
WORKER_LOCK = 720_551
log = logging.getLogger("linkstock")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def moscow_today(now: datetime) -> date:
    return now.astimezone(wb.MOSCOW).date()


def tomorrow_morning(now: datetime, shop_id: int) -> datetime:
    """Магазины разнесены по минутам, чтобы не стучаться ко всем сразу."""
    day = moscow_today(now) + timedelta(days=1)
    return datetime.combine(day, DAILY_AT, wb.MOSCOW) + timedelta(minutes=shop_id * 7 % 60)


def note(session: Session, shop_id: int | None, level: str, message: str) -> None:
    session.add(Event(shop_id=shop_id, level=level, message=message))


# ---------------------------------------------------------------- один шаг


@dataclass(frozen=True)
class Task:
    shop_id: int
    kind: str
    token: str
    stream: str
    step: str
    cursor: str | None
    report_id: str | None
    report_from: date | None
    report_to: date | None
    known_to: date | None
    failures: int


def _take(session: Session, now: datetime) -> Task | None:
    row = session.execute(
        select(Stream, Shop).join(Shop).where(Stream.next_at <= now, Stream.blocked.is_(False)).order_by(Stream.next_at, Stream.shop_id, Stream.name).limit(1)
    ).first()
    if row is None:
        return None
    s, shop = row
    return Task(shop.id, shop.kind, shop.token, s.name, s.step, s.cursor, s.report_id, s.report_from, s.report_to, s.known_to, s.failures)


def step(http: httpx.Client, base: str, now: Callable[[], datetime] = utcnow) -> bool:
    """Делает одно дело, время которого подошло. False: делать нечего. base: адрес самой программы, там живёт учебный WB."""
    task = run_in_transaction(lambda s: _take(s, now()))
    if task is None:
        return False
    try:
        token = secret.unlock(task.token)
        if task.kind == TRAINING:
            client = wb.Client(token, http, f"{base}/training-wb/statistics", f"{base}/training-wb/analytics")
        else:
            client = wb.Client(token, http)
        (_orders if task.stream == ORDERS else _stock)(task, client, now)
    except wb.WbWait as wait:
        pause = wait.seconds
        _change(task, next_at=now() + timedelta(seconds=pause + 1), message=("wait", f"{NAMES[task.stream]}: WB просит подождать {pause // 60 + 1} мин.") if pause >= 300 else None)
    except (wb.WbDenied, DomainError) as problem:
        _change(task, blocked=True, error=str(problem), message=("error", f"{NAMES[task.stream]}: {problem}"))
    except wb.WbError as problem:
        _failed(task, str(problem), now())
    except Exception as problem:  # ошибка в нашей программе не должна останавливать остальные магазины
        log.exception("Шаг %s магазина %s", task.stream, task.shop_id)
        _failed(task, f"Внутренняя ошибка: {type(problem).__name__}", now())
    return True


def _locked(session: Session, task: Task) -> Stream | None:
    """Пока мы разговаривали с площадкой, магазин могли удалить или начать загрузку заново."""
    s = session.get(Stream, (task.shop_id, task.stream), with_for_update=True)
    return s if s and s.step == task.step and s.report_id == task.report_id else None


def _change(task: Task, message: tuple[str, str] | None = None, **values) -> None:
    def work(session: Session) -> None:
        if s := _locked(session, task):
            for key, value in values.items():
                setattr(s, key, value)
            if message:
                note(session, task.shop_id, *message)

    run_in_transaction(work)


def _failed(task: Task, problem: str, now: datetime) -> None:
    def work(session: Session) -> None:
        if s := _locked(session, task):
            if s.error != problem:  # одна и та же беда каждые полчаса журнал не засоряет
                note(session, task.shop_id, "error", f"{NAMES[task.stream]}: {problem}")
            s.failures += 1
            s.error = problem
            s.next_at = now + timedelta(minutes=min(2 ** (s.failures - 1), 180))

    run_in_transaction(work)


def _finish(session: Session, s: Stream, now: datetime, message: str) -> None:
    s.step, s.report_id, s.report_from, s.report_to = "start", None, None, None
    s.failures, s.error, s.finished_at = 0, None, now
    s.next_at = tomorrow_morning(now, s.shop_id)
    note(session, s.shop_id, "ok", message)


# ---------------------------------------------------------------- заказы


def _orders(task: Task, client: wb.Client, now: Callable[[], datetime]) -> None:
    today = moscow_today(now())  # до запроса: заказы сегодняшнего дня ещё идут, полным считаем вчерашний
    oldest = today - timedelta(days=wb.HISTORY_DAYS - 1)
    rows, cursor = client.orders(task.cursor or f"{oldest - timedelta(days=1)}T00:00:00")
    more = len(rows) >= wb.FULL_BATCH and cursor != task.cursor

    def work(session: Session) -> None:
        s = _locked(session, task)
        if s is None:
            return
        save_orders(session, task.shop_id, rows)
        s.cursor = cursor
        if s.known_from is None:
            s.known_from = oldest
        elif s.step == "start" and s.known_to and s.known_to < oldest - timedelta(days=1):
            hole = OrderHole(shop_id=s.shop_id, first=s.known_to + timedelta(days=1), last=oldest - timedelta(days=1))
            session.add(hole)
            note(session, s.shop_id, "error", f"Заказы с {hole.first:%d.%m.%Y} по {hole.last:%d.%m.%Y} потеряны: программа не работала больше 90 дней.")
            s.known_to = hole.last
        if more:
            s.step, s.next_at = "more", now()
            return
        s.known_to = today - timedelta(days=1)
        _finish(session, s, now(), f"Заказы: получено или обновлено {len(rows)}.")

    run_in_transaction(work)


def _goods(session: Session, shop_id: int, rows: Iterable[tuple[int, str, str, str, str]]) -> dict[tuple[int, str], int]:
    """(nm, размер, артикул, название, предмет) → номера товаров. Пустое значение не стирает известное."""
    unique = {(nm, size): (nm, size, article[:200], name[:300], subject[:200]) for nm, size, article, name, subject in rows}
    values = [dict(zip(("shop_id", "nm_id", "size", "article", "name", "subject"), (shop_id, *row))) for row in sorted(unique.values())]
    for at in range(0, len(values), 5000):
        query = pg_insert(Good).values(values[at : at + 5000])
        fresh = {c: text(f"COALESCE(NULLIF(EXCLUDED.{c}, ''), goods.{c})") for c in ("article", "name", "subject")}
        session.execute(query.on_conflict_do_update(index_elements=["shop_id", "nm_id", "size"], set_=fresh))
    found = session.execute(select(Good.nm_id, Good.size, Good.id).where(Good.shop_id == shop_id))
    return {(nm, size): good_id for nm, size, good_id in found}


def _merge(session: Session, table: str, columns: str, types: str, key: str, updates: str, rows: Iterable[tuple]) -> None:
    cursor = session.connection().connection.cursor()
    cursor.execute(f"DROP TABLE IF EXISTS load_{table}; CREATE TEMP TABLE load_{table} ({types}) ON COMMIT DROP")
    with cursor.copy(f"COPY load_{table} ({columns}) FROM STDIN") as copy:
        for row in rows:
            copy.write_row(row)
    cursor.execute(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM load_{table} ON CONFLICT ({key}) DO UPDATE SET {updates}")


def save_orders(session: Session, shop_id: int, rows: list[wb.OrderRow]) -> None:
    if not rows:
        return
    ids = _goods(session, shop_id, ((r.nm_id, r.size[:80], r.article, "", r.subject) for r in rows))
    last = {r.srid: r for r in rows}  # строки идут по времени изменения: верна последняя
    _merge(
        session, "orders", "shop_id, srid, good_id, day, price, cancelled",
        "shop_id int, srid text, good_id int, day date, price numeric, cancelled bool", "shop_id, srid",
        # цена приходит с опозданием до суток, ноль не затирает известную
        "good_id = EXCLUDED.good_id, day = EXCLUDED.day, cancelled = EXCLUDED.cancelled,"
        " price = CASE WHEN EXCLUDED.price > 0 THEN EXCLUDED.price ELSE orders.price END",
        ((shop_id, r.srid, ids[r.nm_id, r.size[:80]], r.day, round(r.price, 2), r.cancelled) for r in last.values()),
    )  # fmt: skip


# ---------------------------------------------------------------- остатки


def _stock(task: Task, client: wb.Client, now: Callable[[], datetime]) -> None:
    pause = timedelta(seconds=3 if task.kind == TRAINING else 25)
    if task.step == "start":
        yesterday = moscow_today(now()) - timedelta(days=1)
        if task.known_to and task.known_to >= yesterday:
            run_in_transaction(lambda s: (x := _locked(s, task)) and _finish(s, x, now(), "Остатки: всё уже загружено."))
            return
        first = yesterday - timedelta(days=wb.STOCK_DAYS - 1)
        if task.known_to:
            first = max(first, task.known_to)
        # Номер отчёта запоминаем до запроса: если связь оборвётся, повтор не создаст второй отчёт.
        _change(task, step="create", report_id=str(uuid.uuid4()), report_from=first, report_to=yesterday, next_at=now())
    elif task.step == "create":
        # После обрыва связи отчёт мог всё же создаться: сначала спрашиваем, повторять номер WB не советует.
        if not task.failures or client.report_status(task.report_id) is None:
            client.order_stock_report(task.report_id, task.report_from, task.report_to)
        _change(task, step="wait", next_at=now() + pause, failures=0, error=None)
    elif task.step == "wait":
        status = client.report_status(task.report_id)
        if status == "SUCCESS":
            _change(task, step="load", next_at=now())
        elif status == "FAILED":
            client.retry_report(task.report_id)
            _failed(task, "WB не смог подготовить отчёт, просим ещё раз", now())
        else:
            _wait_more(task, now(), pause)
    else:
        rows, _ = client.stock_report(task.report_id)
        _save_stock(task, rows, now())


def _wait_more(task: Task, now: datetime, pause: timedelta) -> None:
    def work(session: Session) -> None:
        if s := _locked(session, task):
            s.failures += 1
            s.next_at = now + pause * min(s.failures, 12)
            if s.failures > 100:  # отчёт потерялся: начинаем заново
                s.step, s.report_id, s.failures = "start", None, 0
                note(session, s.shop_id, "error", "Остатки: WB так и не подготовил отчёт, заказываем новый.")

    run_in_transaction(work)


def _save_stock(task: Task, rows: list[wb.StockRow], now: datetime) -> None:
    # Столбец дня может прийти пустым целиком: WB ещё не посчитал. Такой день не «всё кончилось», а «не знаем».
    days = sorted({day for r in rows for day in r.left if task.report_from <= day <= task.report_to})

    def work(session: Session) -> None:
        s = _locked(session, task)
        if s is None:
            return
        if days:
            ids = _goods(session, s.shop_id, ((r.nm_id, r.size[:80], r.article, r.name, r.subject) for r in rows))
            total: dict[tuple[int, date], int] = {}
            for r in rows:
                for day, qty in r.left.items():
                    key = (ids[r.nm_id, r.size[:80]], day)
                    total[key] = total.get(key, 0) + qty
            _merge(
                session, "stock_days", "good_id, day, qty", "good_id int, day date, qty int", "good_id, day", "qty = EXCLUDED.qty",
                ((good, day, qty) for (good, day), qty in total.items() if day in set(days)),
            )  # fmt: skip
            session.execute(delete(StockReport).where(StockReport.shop_id == s.shop_id, StockReport.day.in_(days)))
            session.execute(insert(StockReport), [{"shop_id": s.shop_id, "day": day} for day in days])
            s.known_from, s.known_to = min(s.known_from or days[0], days[0]), max(s.known_to or days[-1], days[-1])
        complete = bool(days) and days[-1] == task.report_to
        wanted = task.report_to
        _finish(session, s, now, f"Остатки: товаров {len(rows)}, дней {len(days)}." if days else "Остатки: WB прислал пустой отчёт.")
        if not complete:
            s.next_at = now + timedelta(hours=3)
            note(session, s.shop_id, "wait", f"Остатков за {wanted:%d.%m.%Y} у WB ещё нет, спросим через 3 часа.")

    run_in_transaction(work)


# ---------------------------------------------------------------- фоновый работник


class Worker:
    """Один поток на всю программу. Замок в базе не даст двум запущенным копиям грузить одно и то же."""

    def __init__(self, base: str, after: Callable[[], None]) -> None:
        self._base, self._after = base, after
        self._stop, self._wake = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, name="linkstock-sync", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        with httpx.Client(timeout=httpx.Timeout(180, connect=15), follow_redirects=False) as http:
            while not self._stop.is_set():
                try:
                    with engine.connect() as lock:
                        if lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": WORKER_LOCK}):
                            lock.commit()
                            try:
                                self._work(http)
                            finally:
                                lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": WORKER_LOCK})
                                lock.commit()
                except Exception:
                    log.exception("Загрузка остановилась, повторим через минуту")
                self._stop.wait(30)

    def _work(self, http: httpx.Client) -> None:
        while not self._stop.is_set():
            while step(http, self._base) and not self._stop.is_set():
                pass
            self._after()
            self._wake.wait(2)
            self._wake.clear()
