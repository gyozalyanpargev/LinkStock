"""Разговор с WB по образцам ответов из официальной документации."""

import io
import zipfile
from datetime import date

import httpx
import pytest

from app import wb

ORDER = {
    "barcode": "123453559000", "brand": "Тест", "cancelDate": "2022-03-09T00:00:00", "category": "Бытовая техника", "date": "2022-03-04T18:08:31",
    "discountPercent": 18, "finishedPrice": 1145, "gNumber": "34343462218572569531", "isCancel": True, "lastChangeDate": "2022-03-06T10:11:07",
    "nmId": 1234567, "priceWithDisc": 1547, "srid": "11.rf9ef11fce1684117b0nhj96222982382.3.0", "subject": "Мультистайлеры", "supplierArticle": "12345",
    "techSize": "0", "totalPrice": 1887, "warehouseName": "Склад WB РФ", "warehouseType": "Склад продавца",
}  # fmt: skip
CSV = """VendorCode,Name,NmID,SubjectName,BrandName,SizeName,ChrtID,OfficeName,13.12.2025,14.12.2025,15.12.2025
41058/прозрачный,"Чехол, прозрачный",5870243,Чехлы для телефонов,Arizona.kz,-,20964883,Склад WB РФ ЦФО,1,1,1
41058/прозрачный,"Чехол, прозрачный",5870243,Чехлы для телефонов,Arizona.kz,-,20964883,Свой склад СГТ,1000,997,923
wb59toaotq,Брюки,12862180,Болеро,,O,39533928,Свой склад,6,,4
"""


def pack(text, name="report.csv"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(name, text)
    return out.getvalue()


def test_token_goes_only_into_header():
    seen = []
    c = wb.Client("abc.def.ghi", httpx.Client(transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json=[]))))
    assert c.orders("2026-01-01") == ([], "2026-01-01")
    assert seen[0].headers["Authorization"] == "abc.def.ghi"
    assert str(seen[0].url).startswith("https://statistics-api.wildberries.ru/api/v1/supplier/orders?") and "abc" not in str(seen[0].url)


def test_order_from_documentation():
    c = wb.Client("t", httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[ORDER]))))
    (row,), cursor = c.orders("2022-01-01")
    assert (row.nm_id, row.size, row.article, row.day, row.price, row.cancelled) == (1234567, "", "12345", date(2022, 3, 4), 1547, True)
    assert cursor == "2022-03-06T10:11:07"


@pytest.mark.parametrize("value,day", [("2026-01-01T00:30:00", 1), ("2025-12-31T21:30:00Z", 1), ("2026-01-01T23:59:59+03:00", 1), ("2026-01-02T02:00:00+05:00", 2)])
def test_day_is_moscow(value, day):
    assert wb.moscow_day(value).day == day


def test_stock_csv_from_documentation():
    rows, days = wb.parse_stock(pack(CSV))
    assert days == [date(2025, 12, 13), date(2025, 12, 14), date(2025, 12, 15)]
    case, trousers = rows
    assert case.size == "" and case.name == "Чехол, прозрачный"
    assert list(case.left.values()) == [1001, 998, 924], "склады сложены"
    assert trousers.size == "O" and trousers.left == {days[0]: 6, days[2]: 4}, "пропуск это не ноль, а «нет в отчёте»"


@pytest.mark.parametrize("data", [b"", b"not zip", pack(CSV, "a.txt"), pack("a,b\n1,2"), pack(CSV.replace("5870243", "nm"))])
def test_broken_report_is_explained(data):
    with pytest.raises(wb.WbError):
        wb.parse_stock(data)


def http(answer):
    return httpx.Client(transport=httpx.MockTransport(answer))


def test_waits_as_long_as_wb_says():
    c = wb.Client("t", http(lambda _: httpx.Response(429, headers={"X-Ratelimit-Retry": "3600"}, json={})))
    with pytest.raises(wb.WbWait) as wait:
        c.orders("2026-01-01")
    assert wait.value.seconds == 3600


@pytest.mark.parametrize("code,kind", [(401, wb.WbDenied), (403, wb.WbDenied), (402, wb.WbDenied), (500, wb.WbError), (400, wb.WbError)])
def test_errors(code, kind):
    c = wb.Client("t", http(lambda _: httpx.Response(code, json={"detail": "why"})))
    with pytest.raises(kind) as error:
        c.orders("2026-01-01")
    assert type(error.value) is kind


def test_strange_answer_and_no_internet():
    for answer in (httpx.Response(200, text="<html>"), httpx.Response(200, json=[{"srid": "1"}]), httpx.Response(200, json={"a": 1})):
        with pytest.raises(wb.WbError):
            wb.Client("t", http(lambda _, a=answer: a)).orders("2026-01-01")

    def broken(_):
        raise httpx.ConnectError("no")

    with pytest.raises(wb.WbError, match="интернет"):
        wb.Client("t", http(broken)).orders("2026-01-01")
