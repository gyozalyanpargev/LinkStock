"""Учебный WB: отвечает по тем же адресам и в том же виде, что настоящий, но товары придуманы.

Нужен, чтобы увидеть программу в работе и проверять её без магазина: в песочнице самого WB заказов и остатков нет.
"""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query
from fastapi.responses import JSONResponse, Response

from app import demo
from app.wb import MOSCOW, STOCK_DAYS

TOKEN = "training"
FIRST, LAST = date(2025, 1, 6), date(2030, 12, 29)  # один раз придуманная жизнь магазина: завтра прошлое не изменится
router = APIRouter(prefix="/training-wb", include_in_schema=False)
_reports: dict[str, dict[str, Any]] = {}


@lru_cache(maxsize=1)
def _life() -> list[demo.DemoProduct]:
    return demo.generate(LAST, seed=5, days=(LAST - FIRST).days + 1, base=date(2027, 1, 1))


def _now() -> datetime:
    return datetime.now(MOSCOW).replace(tzinfo=None)


@lru_cache(maxsize=2)
def _orders(first: date, last: date) -> list[dict[str, Any]]:
    rows = []
    for index, good in enumerate(_life()):
        for shift in range((last - first).days + 1):
            day = first + timedelta(days=shift)
            sold = good.sales[(day - FIRST).days]
            refused = sold // 9 + (sold + shift + index) % 5 // 4  # заказали и отменили: в продажи попасть не должно
            for n in range(sold + refused):
                at = datetime.combine(day, time(9)) + timedelta(seconds=(n * 37813 + index * 911) % 50000)
                cancelled = n >= sold
                changed = at + timedelta(days=2, hours=5) if cancelled else at + timedelta(minutes=20)
                rows.append({
                    "date": at.isoformat(), "lastChangeDate": changed.isoformat(), "at": at, "changed": changed,
                    "warehouseName": "Склад WB РФ", "warehouseType": "Склад WB", "countryName": "Россия", "regionName": "Московская",
                    "supplierArticle": good.sku, "nmId": 100000 + index, "barcode": f"20{index:011}", "category": good.category,
                    "subject": good.category, "brand": "Учебный", "techSize": "0", "totalPrice": good.price * 2, "discountPercent": 50,
                    "spp": 0, "finishedPrice": good.price, "priceWithDisc": good.price, "srid": f"u{index}.{day:%Y%m%d}.{n}", "is_cancel": cancelled,
                })  # fmt: skip
    return sorted(rows, key=lambda r: r["changed"])


def _refuse(authorization: str | None) -> Response | None:
    if authorization != TOKEN:
        return JSONResponse({"title": "unauthorized", "detail": "token problem", "status": 401}, status_code=401)
    return None


@router.get("/statistics/api/v1/supplier/orders")
def orders(date_from: Annotated[str, Query(alias="dateFrom")], authorization: Annotated[str | None, Header()] = None) -> Any:
    if no := _refuse(authorization):
        return no
    now, since = _now(), datetime.fromisoformat(date_from)
    found = []
    for r in _orders(now.date() - timedelta(days=90), now.date()):
        if r["at"] > now:
            continue
        cancelled = r["is_cancel"] and r["changed"] <= now
        changed = r["changed"] if r["changed"] <= now else r["at"]
        if changed > since:
            row = {k: v for k, v in r.items() if k not in ("at", "changed", "is_cancel")}
            row |= {"isCancel": cancelled, "cancelDate": changed.isoformat() if cancelled else "0001-01-01T00:00:00", "lastChangeDate": changed.isoformat()}
            found.append(row)
    return sorted(found, key=lambda r: r["lastChangeDate"])


@router.post("/analytics/api/v2/nm-report/downloads")
def create_report(body: dict[str, Any], authorization: Annotated[str | None, Header()] = None) -> Any:
    if no := _refuse(authorization):
        return no
    period = body["params"]["currentPeriod"]
    first, last = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
    if not _now().date() - timedelta(days=STOCK_DAYS + 1) <= first <= last < _now().date():
        return JSONResponse({"title": "Invalid request body", "detail": "excess limit on days"}, status_code=400)
    _reports.setdefault(body["id"], {"first": first, "last": last, "asked": 0})
    return {"data": "Началось формирование файла/отчета"}


@router.get("/analytics/api/v2/nm-report/downloads")
def list_reports(ids: Annotated[list[str] | None, Query(alias="filter[downloadIds]")] = None, authorization: Annotated[str | None, Header()] = None) -> Any:
    if no := _refuse(authorization):
        return no
    found = []
    for report_id in ids or []:
        if report := _reports.get(report_id):
            report["asked"] += 1
            status = "SUCCESS" if report["asked"] > 1 else "PROCESSING"
            found.append({"id": report_id, "status": status, "name": "LinkStock", "size": 1, "startDate": str(report["first"]), "endDate": str(report["last"]), "createdAt": str(_now())})  # fmt: skip
    return {"data": found}


@router.get("/analytics/api/v2/nm-report/downloads/file/{report_id}")
def download(report_id: str, authorization: Annotated[str | None, Header()] = None) -> Any:
    if no := _refuse(authorization):
        return no
    report = _reports.get(report_id)
    if not report:
        return JSONResponse({"title": "not found", "detail": "download id was not found"}, status_code=404)
    days = [report["first"] + timedelta(days=i) for i in range((report["last"] - report["first"]).days + 1)]
    text = io.StringIO()
    out = csv.writer(text)
    out.writerow(["VendorCode", "Name", "NmID", "SubjectName", "BrandName", "SizeName", "ChrtID", "OfficeName", *(f"{d:%d.%m.%Y}" for d in days)])
    for index, good in enumerate(_life()):
        left = [good.stock[(d - FIRST).days] for d in days]
        same = [good.sku, good.name, 100000 + index, good.category, "Учебный", "-", 900000 + index]
        out.writerow([*same, "Склад WB РФ", *(q - q // 3 for q in left)])
        out.writerow([*same, "Свой склад", *(q // 3 for q in left)])
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report.csv", text.getvalue())
    return Response(packed.getvalue(), media_type="application/zip")
