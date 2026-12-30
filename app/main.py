from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

import httpx
from fastapi import FastAPI, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import OperationalError

from app import nextstock, services, sync, training_wb
from app.config import STATIC_DIR
from app.database import run_in_transaction, run_snapshot
from app.errors import DomainError

SELF = "http://127.0.0.1:8087"
Id = Annotated[int, Path(ge=1, le=2**31 - 1)]
Token = Annotated[str, Field(min_length=20, max_length=5000)]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ShopIn(Payload):
    name: str = Field(min_length=1, max_length=80)
    token: Token


class TokenIn(Payload):
    token: Token


class PushIn(Payload):
    replace: bool = False


class AutoIn(Payload):
    on: bool


def after_sync() -> None:
    with httpx.Client(timeout=300) as http:
        nextstock.auto_push(http, sync.utcnow())


@asynccontextmanager
async def lifespan(app: FastAPI):
    run_in_transaction(services.init_database)
    run_in_transaction(services.sweep_events)
    worker = sync.Worker(SELF, after_sync)
    app.state.worker = worker
    if os.getenv("LINKSTOCK_WORKER", "1") == "1":  # тесты двигают загрузку сами, шаг за шагом
        worker.start()
        yield
        worker.stop()
    else:
        yield


app = FastAPI(title="LinkStock", description="Заказы и остатки с маркетплейсов", version="0.1.0", lifespan=lifespan)
app.include_router(training_wb.router)

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def _is_foreign_origin(request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if source is None:
        return False  # не браузер
    try:
        return urlsplit(source).netloc.lower() != request.headers.get("host", "").lower()
    except ValueError:
        return True


@app.middleware("http")
async def security_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    if request.method not in ("GET", "HEAD", "OPTIONS") and _is_foreign_origin(request):
        response: Response = JSONResponse({"detail": "Запрос с чужого сайта отклонён.", "code": "foreign_origin"}, status_code=403)
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith(("/docs", "/redoc")):
        response.headers["Content-Security-Policy"] = CSP
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api") else "no-cache"
    return response


@app.exception_handler(DomainError)
def handle_domain_error(_: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(exc.as_dict(), status_code=exc.status)


@app.exception_handler(OperationalError)
def handle_database_down(_: Request, __: OperationalError) -> JSONResponse:
    return JSONResponse({"detail": "База данных недоступна или занята. Повторите попытку.", "code": "database_unavailable"}, status_code=503)


@app.exception_handler(RequestValidationError)
def handle_validation(_: Request, exc: RequestValidationError) -> JSONResponse:
    # Само значение в ответ не кладём: среди полей есть ключ магазина.
    where = {"token": "ключ", "name": "название"}.get(str(exc.errors()[0]["loc"][-1]), "запрос")
    return JSONResponse({"detail": f"Неверное значение: {where}.", "code": "validation"}, status_code=422)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "app": "LinkStock"}


@app.get("/api/overview")
def overview() -> dict[str, Any]:
    return run_snapshot(services.overview)


@app.post("/api/token")
def look_at_token(body: TokenIn) -> dict[str, Any]:
    return services.look_at_token(body.token)


@app.post("/api/shops", status_code=201)
def add_shop(body: ShopIn, request: Request) -> dict[str, int]:
    shop_id = run_in_transaction(lambda s: services.add_shop(s, body.name, body.token))
    request.app.state.worker.wake()
    return {"id": shop_id}


@app.post("/api/shops/training", status_code=201)
def add_training(request: Request) -> dict[str, int]:
    shop_id = run_in_transaction(lambda s: services.add_shop(s, "Учебный магазин", None))
    request.app.state.worker.wake()
    return {"id": shop_id}


@app.put("/api/shops/{shop_id}/token", status_code=204)
def change_token(shop_id: Id, body: TokenIn, request: Request) -> None:
    run_in_transaction(lambda s: services.change_token(s, shop_id, body.token))
    request.app.state.worker.wake()


@app.post("/api/shops/{shop_id}/refresh", status_code=204)
def refresh(shop_id: Id, request: Request) -> None:
    run_in_transaction(lambda s: services.refresh(s, shop_id))
    request.app.state.worker.wake()


@app.delete("/api/shops/{shop_id}", status_code=204)
def delete_shop(shop_id: Id) -> None:
    run_in_transaction(lambda s: services.delete_shop(s, shop_id))


@app.get("/api/excel")
def excel() -> Response:
    pack = run_snapshot(lambda s: nextstock.collect(s, recent=False))
    name = f"LinkStock {pack.first:%d.%m.%Y}-{pack.last:%d.%m.%Y}.xlsx"
    return Response(
        nextstock.to_excel(pack),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=linkstock.xlsx; filename*=UTF-8''{quote(name)}"},
    )


@app.post("/api/push/check")
def check_push(body: PushIn) -> dict[str, Any]:
    with httpx.Client(timeout=300) as http:
        return nextstock.push(http, check_only=True, replace=body.replace)


@app.post("/api/push")
def push(body: PushIn) -> dict[str, Any]:
    with httpx.Client(timeout=300) as http:
        return nextstock.push(http, replace=body.replace)


@app.put("/api/push/auto", status_code=204)
def set_auto(body: AutoIn) -> None:
    run_in_transaction(lambda s: services.set_auto(s, body.on))


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
