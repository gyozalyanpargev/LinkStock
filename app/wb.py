"""Разговор с WB. Только методы чтения. Адреса и поля по официальной документации dev.wildberries.ru, декабрь 2026."""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

MOSCOW = timezone(timedelta(hours=3))
STATISTICS_URL = "https://statistics-api.wildberries.ru"
ANALYTICS_URL = "https://seller-analytics-api.wildberries.ru"
FULL_BATCH = 70_000  # WB режет ответ примерно на 80 000 строк: меньше этого значит, что пришло всё
HISTORY_DAYS = 90
STOCK_DAYS = 88  # «не ранее 3 месяцев»: самые короткие три месяца это 89 дней
MAX_UNPACKED = 1_000_000_000


class WbError(Exception):
    """Не получилось, но повторить имеет смысл."""


class WbWait(WbError):
    """WB просит подождать столько секунд."""

    def __init__(self, seconds: int) -> None:
        super().__init__(f"WB просит подождать {seconds} с")
        self.seconds = seconds


class WbDenied(WbError):
    """Без человека не продолжить: ключ не подходит."""


@dataclass(frozen=True)
class OrderRow:
    srid: str
    nm_id: int
    size: str
    article: str
    subject: str
    day: date
    price: float
    cancelled: bool


@dataclass(frozen=True)
class StockRow:
    nm_id: int
    size: str
    article: str
    name: str
    subject: str
    left: dict[date, int]


class Client:
    def __init__(self, token: str, http: httpx.Client, statistics: str = STATISTICS_URL, analytics: str = ANALYTICS_URL) -> None:
        self._token, self._http = token, http
        self._statistics, self._analytics = statistics, analytics

    def _call(self, method: str, url: str, **more: Any) -> httpx.Response:
        try:
            answer = self._http.request(method, url, headers={"Authorization": self._token}, **more)
        except httpx.HTTPError as exc:
            raise WbError(f"Нет связи с WB ({type(exc).__name__}). Проверьте интернет.") from exc
        code = answer.status_code
        if code == 429:
            raise WbWait(_seconds(answer.headers.get("X-Ratelimit-Retry")))
        if code == 401:
            raise WbDenied("WB не принял ключ: он отозван, просрочен или скопирован не целиком.")
        if code in (402, 403):
            raise WbDenied(f"WB не пускает с этим ключом: {_detail(answer)}. Нужны категории «Статистика» и «Аналитика».")
        if code >= 400:
            raise WbError(f"WB ответил ошибкой {code}: {_detail(answer)}")
        return answer

    def orders(self, since: str) -> tuple[list[OrderRow], str]:
        """Заказы, изменившиеся после since. Возвращает строки и новую отметку, с которой читать дальше."""
        answer = self._call("GET", f"{self._statistics}/api/v1/supplier/orders", params={"dateFrom": since, "flag": 0})
        try:
            rows = answer.json() or []
            found = [
                OrderRow(
                    r["srid"], int(r["nmId"]), clean_size(r.get("techSize")), str(r.get("supplierArticle") or ""), str(r.get("subject") or ""),
                    moscow_day(r["date"]), float(r.get("priceWithDisc") or 0), bool(r.get("isCancel")),
                )
                for r in rows if r.get("srid")
            ]  # fmt: skip
            return found, max((str(r["lastChangeDate"]) for r in rows), default=since)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise WbError(f"WB прислал заказы в незнакомом виде: {exc!r}") from exc

    def order_stock_report(self, report_id: str, first: date, last: date) -> None:
        body = {
            "id": report_id, "reportType": "STOCK_HISTORY_DAILY_CSV", "userReportName": "LinkStock",
            "params": {"currentPeriod": {"start": str(first), "end": str(last)}, "stockType": "", "skipDeletedNm": False},
        }  # fmt: skip
        self._call("POST", f"{self._analytics}/api/v2/nm-report/downloads", json=body)

    def report_status(self, report_id: str) -> str | None:
        answer = self._call("GET", f"{self._analytics}/api/v2/nm-report/downloads", params={"filter[downloadIds]": report_id})
        try:
            return next((str(r["status"]) for r in answer.json().get("data") or [] if r["id"] == report_id), None)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise WbError("WB прислал список отчётов в незнакомом виде.") from exc

    def retry_report(self, report_id: str) -> None:
        self._call("POST", f"{self._analytics}/api/v2/nm-report/downloads/retry", json={"downloadId": report_id})

    def stock_report(self, report_id: str) -> tuple[list[StockRow], list[date]]:
        return parse_stock(self._call("GET", f"{self._analytics}/api/v2/nm-report/downloads/file/{report_id}").content)


def _seconds(value: str | None) -> int:
    try:
        return min(max(int(float(value or 60)), 1), 6 * 3600)
    except ValueError:
        return 60


def _detail(answer: httpx.Response) -> str:
    try:
        body = answer.json()
        return str(body.get("detail") or body.get("title") or body.get("message") or "без объяснения")[:200]
    except (ValueError, AttributeError):
        return "без объяснения"


def clean_size(value: Any) -> str:
    """Товар без размера в заказах помечен «0», а в отчёте остатков «-»."""
    text = str(value or "").strip()
    return "" if text in ("0", "-") else text


def moscow_day(value: str) -> date:
    moment = datetime.fromisoformat(value)
    return (moment.astimezone(MOSCOW) if moment.tzinfo else moment).date()


def parse_stock(data: bytes) -> tuple[list[StockRow], list[date]]:
    """CSV в архиве ZIP. По строке на размер и склад, по столбцу на день. Склады складываем."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            files = [f for f in archive.infolist() if f.filename.lower().endswith(".csv")]
            if not files or files[0].file_size > MAX_UNPACKED:
                raise WbError("В отчёте WB нет подходящего файла.")
            with archive.open(files[0]) as raw:
                return _read_csv(csv.reader(io.TextIOWrapper(raw, "utf-8-sig", newline="")))
    except (zipfile.BadZipFile, UnicodeDecodeError, csv.Error, ValueError, IndexError) as exc:
        raise WbError(f"Отчёт WB повреждён: {exc!r}") from exc


def _read_csv(rows: Iterator[list[str]]) -> tuple[list[StockRow], list[date]]:
    head = next(rows, [])
    places = {name.strip(): i for i, name in enumerate(head)}
    lost = {"NmID", "SizeName", "VendorCode"} - places.keys()
    if lost:
        raise WbError(f"WB изменил отчёт остатков: нет столбцов {', '.join(sorted(lost))}.")
    days: dict[int, date] = {}
    for i, name in enumerate(head):
        try:
            days[i] = datetime.strptime(name.strip(), "%d.%m.%Y").date()
        except ValueError:
            continue
    found: dict[tuple[int, str], StockRow] = {}
    for row in rows:
        if not row:
            continue
        cell = lambda name: row[places[name]].strip() if name in places else ""  # noqa: B023, E731
        key = (int(cell("NmID")), clean_size(cell("SizeName")))
        good = found.setdefault(key, StockRow(*key, cell("VendorCode"), cell("Name"), cell("SubjectName"), {}))
        for i, day in days.items():
            if i < len(row) and row[i].strip():
                good.left[day] = good.left.get(day, 0) + max(int(row[i]), 0)
    return list(found.values()), sorted(days.values())
