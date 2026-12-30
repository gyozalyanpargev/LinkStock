"""Ключи магазинов. В базе лежат зашифрованными, а ключ шифра в отдельном файле в папке пользователя:
копия базы без этого файла ничего не откроет."""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from app.errors import DomainError

STATISTICS, ANALYTICS, READ_ONLY = 5, 2, 30  # биты поля s в токене WB
TYPES = {1: "базовый", 2: "тестовый", 3: "персональный", 4: "сервисный"}


def _key_file() -> Path:
    return Path(os.getenv("LINKSTOCK_KEY_FILE") or Path.home() / ".linkstock" / "secret.key")


def _cipher() -> Fernet:
    path = _key_file()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass  # другой запуск успел раньше: берём его ключ
        else:
            with os.fdopen(handle, "wb") as file:
                file.write(Fernet.generate_key())
    return Fernet(path.read_bytes().strip())


def lock(token: str) -> str:
    return _cipher().encrypt(token.encode()).decode()


def unlock(value: str) -> str:
    try:
        return _cipher().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError) as exc:
        raise DomainError("Ключ магазина не открывается: файл шифра заменён. Впишите ключ ещё раз.", code="secret_lost") from exc


@dataclass(frozen=True)
class TokenInfo:
    kind: str
    until: datetime | None
    seller: str | None
    problems: list[str]  # с этим работать нельзя
    warnings: list[str]


def inspect(token: str, now: datetime) -> TokenInfo:
    """Что написано в самом токене WB. Подпись не проверяем: это сделает WB, а мы заранее подсказываем ошибки."""
    try:
        part = token.split(".")[1]
        body = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        mask, until = int(body["s"]), datetime.fromtimestamp(int(body["exp"]), timezone.utc)
    except (IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
        raise DomainError("Это не похоже на ключ WB. Скопируйте его целиком, без пробелов.", status=422, code="bad_token") from None
    problems, warnings = [], []
    if until <= now:
        problems.append(f"Срок ключа закончился {until:%d.%m.%Y}. Создайте новый.")
    if body.get("t") or body.get("acc") == 2:
        problems.append("Это тестовый ключ, заказов и остатков он не отдаёт.")
    missing = [name for bit, name in ((STATISTICS, "Статистика"), (ANALYTICS, "Аналитика")) if not mask >> bit & 1]
    if missing:
        problems.append(f"В ключе не отмечено: {', '.join(missing)}. Создайте ключ с этими категориями.")
    if not mask >> READ_ONLY & 1:
        warnings.append("Ключ умеет не только читать. Надёжнее создать ключ с галочкой «Только на чтение».")
    if body.get("acc") == 1:
        warnings.append("Ключ базовый: WB разрешает ему запросы раз в 1–3 часа. Персональный обновляется за минуты.")
    return TokenInfo(TYPES.get(body.get("acc"), "неизвестный"), until, body.get("sid"), problems, warnings)
