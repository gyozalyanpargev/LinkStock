"""Загрузка от подключения магазина до передачи в NextStock."""

import base64
import io
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select, update

from app import nextstock, secret, services, sync, training_wb, wb
from app.database import run_in_transaction, run_snapshot
from app.errors import DomainError
from app.models import Good, Order, OrderHole, Shop, StockDay, Stream
from tests.test_wb import ORDER, pack

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
TODAY = NOW.date()


def token(mask=1 << 5 | 1 << 2 | 1 << 30, until=None, seller="s-1", **more):
    body = {"id": "x", "s": mask, "sid": seller, "exp": int((until or datetime.now(timezone.utc) + timedelta(days=100)).timestamp()), "acc": 3, "t": False, **more}
    return "aaaa." + base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=") + ".signature"


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


def run(http, clock, base="", limit=60):
    """Крутит загрузку, перематывая часы к следующему шагу, пока оба потока не закончат день."""
    for _ in range(limit):
        if sync.step(http, base, clock):
            continue
        waiting = [s.next_at for s in run_snapshot(lambda s: s.scalars(select(Stream).where(Stream.blocked.is_(False))).all())]
        if not waiting or min(waiting) > clock.now + timedelta(hours=8):
            return
        clock.now = max(min(waiting), clock.now)
    raise AssertionError("загрузка не закончилась")


def add_real(http_unused=None, **more):
    shop_id = run_in_transaction(lambda s: services.add_shop(s, "Мой", token(**more)))
    run_in_transaction(lambda s: s.execute(update(Stream).values(next_at=NOW)))
    return shop_id


def streams():
    return {s.name: s for s in run_snapshot(lambda s: s.scalars(select(Stream)).all())}


def count(what):
    return run_snapshot(lambda s: s.scalar(select(func.count()).select_from(what)))


class FakeWb:
    """Настоящие адреса WB, ответы задаёт тест."""

    def __init__(self, orders=(), csv="", fail=None):
        self.orders, self.csv, self.fail, self.seen = list(orders), csv, dict(fail or {}), []

    def __call__(self, request):
        path = request.url.path.rsplit("/", 1)[-1] if "file" not in request.url.path else "file"
        name = f"{request.method} {path}"
        self.seen.append((name, request))
        if self.fail.get(name):
            return self.fail[name].pop(0)
        if name == "GET orders":
            return httpx.Response(200, json=[r for r in self.orders if r["lastChangeDate"] > request.url.params["dateFrom"]])
        if name == "POST downloads":
            self.report = json.loads(request.content)
            return httpx.Response(200, json={"data": "ok"})
        if name == "GET downloads":
            return httpx.Response(200, json={"data": [{"id": self.report["id"], "status": "SUCCESS"}]})
        return httpx.Response(200, content=pack(self.csv))

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


def order(srid, day, changed=None, **more):
    return {**ORDER, "srid": srid, "date": f"{day}T10:00:00", "lastChangeDate": changed or f"{day}T10:30:00", "isCancel": False, **more}


def stock_csv(rows, days):
    head = "VendorCode,Name,NmID,SubjectName,BrandName,SizeName,ChrtID,OfficeName," + ",".join(f"{d:%d.%m.%Y}" for d in days)
    return "\n".join([head, *(f"{a},{n},{nm},Предмет,Б,{size},1,Склад," + ",".join(map(str, left)) for a, n, nm, size, left in rows)])


def last(n):
    return [TODAY - timedelta(days=i) for i in range(n, 0, -1)]


# ---------------------------------------------------------------- учебный магазин целиком


def test_training_shop_from_start_to_excel(api, monkeypatch):
    monkeypatch.setattr(training_wb, "_now", lambda: NOW.astimezone(wb.MOSCOW).replace(tzinfo=None))
    assert api.post("/api/shops/training").status_code == 201
    run_in_transaction(lambda s: s.execute(update(Stream).values(next_at=NOW)))
    run(api, Clock())
    life = training_wb._life()
    got = run_snapshot(lambda s: nextstock.collect(s, recent=False))
    assert got.last == TODAY - timedelta(days=1) and len(got.goods) == 36
    for good in life:
        for i in range(0, (got.last - got.first).days + 1, 7):
            day = got.first + timedelta(days=i)
            at = (day - training_wb.FIRST).days
            assert got.sales.get((day, good.sku), 0) == good.sales[at], "отменённые заказы в продажи не попали"
            if day > TODAY - timedelta(days=wb.STOCK_DAYS):
                assert got.stock[day, good.sku] == good.stock[at]
    book = load_workbook(io.BytesIO(nextstock.to_excel(got)), read_only=True)
    assert book.sheetnames == ["Товары", "Продажи", "Остатки"]
    monkeypatch.setattr(sync, "utcnow", lambda: NOW)
    screen = api.get("/api/overview").json()
    assert {s["state"] for s in screen["shops"][0]["streams"].values()} <= {"done", "loading"}
    assert len(screen["days"]) >= 88 and "training" not in json.dumps(screen["shops"][0]["token_tail"])


# ---------------------------------------------------------------- заказы


def test_cancel_later_updates_the_same_order(api):
    day = TODAY - timedelta(days=5)
    fake = FakeWb([order("a", day), order("b", day)], stock_csv([("12345", "Фен", 1234567, "-", [5] * 3)], last(3)))
    add_real()
    clock = Clock()
    run(fake.client(), clock)
    assert count(Order) == 2
    fake.orders.append(order("a", day, changed=f"{TODAY}T20:00:00", isCancel=True, priceWithDisc=0))
    clock.now = NOW + timedelta(days=1)
    fake.csv = stock_csv([("12345", "Фен", 1234567, "-", [5] * 2)], [TODAY - timedelta(days=1), TODAY])
    run(fake.client(), clock)
    rows = run_snapshot(lambda s: {o.srid: o for o in s.scalars(select(Order))})
    assert len(rows) == 2 and rows["a"].cancelled and rows["a"].price == 1547, "ноль не затёр цену"
    since = [r.url.params["dateFrom"] for name, r in fake.seen if name == "GET orders"]
    assert since[-1] == f"{day}T10:30:00", "второй раз читаем только изменения"


def test_full_batch_is_read_further(api, monkeypatch):
    monkeypatch.setattr(wb, "FULL_BATCH", 2)
    days = last(3)
    fake = FakeWb([order(str(i), days[i // 2], changed=f"{days[i // 2]}T1{i}:00:00") for i in range(6)])
    answer = fake.__call__

    def two(request):
        got = answer(request)
        return httpx.Response(200, json=got.json()[:2]) if request.url.path.endswith("orders") else got

    add_real()
    http = httpx.Client(transport=httpx.MockTransport(two))
    clock = Clock()
    for _ in range(12):
        sync.step(http, "", clock)
    assert count(Order) == 6


def test_long_silence_leaves_an_honest_hole(api):
    fake = FakeWb([order("a", TODAY - timedelta(days=5))], stock_csv([("12345", "Фен", 1234567, "-", [5] * 3)], last(3)))
    add_real()
    clock = Clock()
    run(fake.client(), clock)
    clock.now = NOW + timedelta(days=150)
    fake.csv = stock_csv([("12345", "Фен", 1234567, "-", [5] * 88)], [clock.now.date() - timedelta(days=i) for i in range(88, 0, -1)])
    run(fake.client(), clock)
    (hole,) = run_snapshot(lambda s: s.scalars(select(OrderHole)).all())
    assert hole.first == TODAY and (hole.last - hole.first).days == 60
    got = run_snapshot(lambda s: nextstock.collect(s, recent=False))
    assert got.stock[hole.first + timedelta(days=3), "12345"] == 0, "пропавшие дни не выглядят как «никто не покупал»"


# ---------------------------------------------------------------- остатки


def test_day_without_numbers_is_unknown(api):
    """WB ещё не посчитал вчерашний день: столбец пустой. Это не «всё кончилось»."""
    fake = FakeWb([order("a", TODAY - timedelta(days=2))], stock_csv([("12345", "Фен", 1234567, "-", [5, 4, ""])], last(3)))
    add_real()
    clock = Clock()
    for _ in range(12):
        sync.step(fake.client(), "", clock)
        clock.now += timedelta(seconds=30)
    s = streams()["stock"]
    assert s.known_to == TODAY - timedelta(days=2)
    assert timedelta(hours=2) < s.next_at - clock.now < timedelta(hours=3), "спросим ещё раз сегодня"


def test_good_absent_from_report_was_not_in_stock(api):
    rows = [("12345", "Фен", 1234567, "-", [5, 5, 5]), ("999", "Утюг", 77, "-", ["", "", 8])]
    fake = FakeWb([order("a", TODAY - timedelta(days=2))], stock_csv(rows, last(3)))
    add_real()
    run(fake.client(), Clock())
    got = run_snapshot(lambda s: nextstock.collect(s, recent=False))
    assert [got.stock[day, "999"] for day in last(3)] == [0, 0, 8]


def test_lost_connection_does_not_create_second_report(api):
    fake = FakeWb([], stock_csv([("1", "Фен", 1, "-", [5])], last(1)), {"POST downloads": [httpx.Response(502)]})
    add_real()
    clock = Clock()
    fake.report = {"id": "none"}
    run(fake.client(), clock)
    names = Counter(name for name, _ in fake.seen)
    ids = {json.loads(r.content)["id"] for name, r in fake.seen if name == "POST downloads"}
    assert names["POST downloads"] == 2 and len(ids) == 1, "повтор идёт с тем же номером"
    assert count(StockDay) == 1


def test_sizes_are_separate_goods(api):
    day = TODAY - timedelta(days=2)
    fake = FakeWb(
        [order("a", day, techSize="S", supplierArticle="футболка"), order("b", day, techSize="M", supplierArticle="футболка")],
        stock_csv([("футболка", "Футболка", 1234567, "S", [1] * 3), ("футболка", "Футболка", 1234567, "M", [2] * 3)], last(3)),
    )
    add_real()
    run(fake.client(), Clock())
    got = run_snapshot(lambda s: nextstock.collect(s, recent=False))
    assert set(got.goods) == {"футболка/S", "футболка/M"} and got.goods["футболка/M"][0] == "Футболка, M"
    assert count(Good) == 2


# ---------------------------------------------------------------- отказы


def test_revoked_key_stops_and_new_key_continues(api):
    fake = FakeWb(fail={"GET orders": [httpx.Response(401, json={})]})
    shop_id = add_real()
    for _ in range(3):
        sync.step(fake.client(), "", Clock())
    s = streams()["orders"]
    assert s.blocked and "ключ" in s.error
    asked = len([1 for name, _ in fake.seen if name == "GET orders"])
    assert asked == 1, "с плохим ключом больше не стучимся"
    assert api.put(f"/api/shops/{shop_id}/token", json={"token": token(seller="other")}).status_code == 409
    assert api.put(f"/api/shops/{shop_id}/token", json={"token": token()}).status_code == 204
    assert not streams()["orders"].blocked


def test_limit_is_respected(api):
    fake = FakeWb(fail={"GET orders": [httpx.Response(429, headers={"X-Ratelimit-Retry": "10800"}, json={})]})
    shop_id = add_real()
    clock = Clock()
    sync.step(fake.client(), "", clock)
    sync.step(fake.client(), "", clock)
    s = streams()["orders"]
    assert s.next_at == NOW + timedelta(seconds=10801) and s.error is None
    api.post(f"/api/shops/{shop_id}/refresh")
    assert streams()["orders"].next_at == s.next_at, "кнопка «Обновить» не нарушает паузу WB"


def test_repeated_failure_slows_down_and_is_logged_once(api):
    fake = FakeWb(fail={"GET orders": [httpx.Response(500, json={})] * 4})
    add_real()
    clock = Clock()
    for _ in range(4):
        run_in_transaction(lambda s: s.execute(update(Stream).where(Stream.name == "stock").values(next_at=clock.now + timedelta(days=9))))
        assert sync.step(fake.client(), "", clock)
        clock.now = streams()["orders"].next_at
    assert streams()["orders"].failures == 4
    events = [e for e in api.get("/api/overview").json()["events"] if e["level"] == "error"]
    assert len(events) == 1


def test_shop_deleted_while_loading(api):
    fake = FakeWb([order("a", TODAY - timedelta(days=2))])
    shop_id = add_real()
    answer = fake.__call__

    def slow(request):
        run_in_transaction(lambda s: services.delete_shop(s, shop_id))
        return answer(request)

    assert sync.step(httpx.Client(transport=httpx.MockTransport(slow)), "", Clock())
    assert count(Shop) == count(Order) == count(Good) == 0


# ---------------------------------------------------------------- ключи


def test_key_is_hidden(api):
    key = token()
    assert api.post("/api/shops", json={"name": "Мой", "token": key}).status_code == 201
    stored = run_snapshot(lambda s: s.scalar(select(Shop.token)))
    assert key not in stored and secret.unlock(stored) == key
    assert key not in api.get("/api/overview").text
    assert api.post("/api/shops", json={"name": "Ещё", "token": key}).status_code == 409, "тот же магазин дважды"
    bad = api.post("/api/shops", json={"name": "", "token": key})
    assert bad.status_code == 422 and key not in bad.text


@pytest.mark.parametrize(
    "key,words",
    [
        ("просто какой-то текст вместо ключа", "не похоже"),
        (token(mask=1 << 5), "Аналитика"),
        (token(mask=1 << 2), "Статистика"),
        (token(until=datetime(2020, 1, 1, tzinfo=timezone.utc)), "закончился"),
        (token(t=True, acc=2), "тестовый"),
    ],
)
def test_bad_keys_are_explained(api, key, words):
    answer = api.post("/api/shops", json={"name": "Мой", "token": key})
    assert answer.status_code == 422 and words in answer.json()["detail"]


def test_key_that_can_write_gets_a_warning(api):
    seen = api.post("/api/token", json={"token": token(mask=1 << 5 | 1 << 2, acc=1)}).json()
    assert seen["problems"] == [] and len(seen["warnings"]) == 2


def test_training_and_real_do_not_mix(api):
    training = api.post("/api/shops/training").json()["id"]
    assert api.post("/api/shops", json={"name": "Мой", "token": token()}).status_code == 409
    api.delete(f"/api/shops/{training}")
    assert api.post("/api/shops", json={"name": "Мой", "token": token()}).status_code == 201
    assert api.post("/api/shops/training").status_code == 409


# ---------------------------------------------------------------- NextStock


class FakeNext:
    def __init__(self, source="demo", invented=True):
        self.source, self.invented, self.loaded = source, invented, []

    def __call__(self, request):
        path = request.url.path
        if path == "/api/health":
            return httpx.Response(200, json={"app": "NextStock"})
        if path == "/api/plan":
            return httpx.Response(200, json={"source": self.source, "invented": self.invented})
        if path == "/api/import":
            self.loaded.append((dict(request.url.params), request.content))
        return httpx.Response(200, json={"ok": True, "errors": []})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


def ready(kind="wb"):
    fake = FakeWb([order("a", TODAY - timedelta(days=60)), order("b", TODAY - timedelta(days=3))], stock_csv([("12345", "Фен", 1234567, "-", [5] * 80)], last(80)))
    add_real()
    run(fake.client(), Clock())


def test_push_sends_name_and_all_days(api):
    ready()
    there = FakeNext()
    nextstock.push(there.client(), check_only=True)
    assert there.loaded == []
    result = nextstock.push(there.client())
    ((params, data),) = there.loaded
    assert params["name"] == "LinkStock" and params["replace"] == "false"
    assert result["last"] == TODAY - timedelta(days=1)
    rows = list(load_workbook(io.BytesIO(data), read_only=True)["Продажи"].iter_rows(values_only=True, min_row=2))
    assert sum(r[2] for r in rows) == 2 and max(r[0] for r in rows).date() == result["last"]


def test_training_never_mixes_in_nextstock(api):
    ready()
    there = FakeNext("LinkStock, учебный магазин", False)
    nextstock.push(there.client())
    assert there.loaded[0][0]["replace"] == "true", "учебное заменяется целиком"
    run_in_transaction(lambda s: s.execute(update(Shop).values(kind="training")))
    with pytest.raises(DomainError, match="ваши данные"):
        nextstock.push(FakeNext("мои.xlsx", False).client())


def test_auto_push_once_a_day(api):
    assert api.put("/api/push/auto", json={"on": True}).status_code == 409, "сначала один раз руками"
    ready()
    there = FakeNext()
    nextstock.push(there.client())
    assert api.put("/api/push/auto", json={"on": True}).status_code == 204
    nextstock.auto_push(there.client(), NOW)
    assert len(there.loaded) == 1, "новых дней нет"
    run_in_transaction(lambda s: s.execute(update(Stream).values(known_to=TODAY)))
    for _ in range(3):
        nextstock.auto_push(there.client(), NOW)
    assert len(there.loaded) == 2


def test_nextstock_is_off(api):
    ready()

    def off(_):
        raise httpx.ConnectError("no")

    with pytest.raises(DomainError, match="Запустите его"):
        nextstock.push(httpx.Client(transport=httpx.MockTransport(off)))


def test_not_ready(api):
    assert api.get("/api/excel").status_code == 409
    add_real()
    assert "загружаются" in api.get("/api/excel").json()["detail"]


def test_page_and_foreign_site(api):
    assert "LinkStock" in api.get("/").text
    assert api.post("/api/shops/training", headers={"Origin": "https://evil.example"}).status_code == 403
