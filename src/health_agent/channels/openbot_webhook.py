"""Sygnał do rutyny OpenBota (webhook) o nowym treningu z Intervals.icu.

Agent treningowy w OpenBot nie musi odpytywać bazy co kilkadziesiąt minut:
po synchronizacji, która znalazła nowe treningi, wysyłamy jedno zdarzenie
na adres rutyny. Format i podpis według dokumentacji OpenBota
(docs/webhooks.md w nightly-labs/openbot):

- `POST` JSON `{"type", "occurredAt", "data"}`;
- `X-OpenBot-Timestamp` (sekundy Unix), `X-OpenBot-Delivery-Id`;
- `X-OpenBot-Signature` = `sha256=` + hex HMAC-SHA256 z kluczem = sekret
  rutyny, po bajtach `<timestamp>.<deliveryId>.<body>`;
- 200/202 = przyjęte (200 = duplikat delivery ID), 429 i 5xx = spróbuj
  ponownie z tym samym ID i nowym podpisem, pozostałe = nie ponawiaj.

Wysyłamy tylko minimalny opis treningu (id, typ, nazwa, start, czas,
dystans); szczegóły agent czyta przez MCP. Błąd wysyłki nigdy nie przerywa
synchronizacji.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable, Sequence

import requests

from health_agent.settings import settings

logger = logging.getLogger("health_agent.openbot_webhook")

EVENT_TYPE = "health_agent.workout.new"
# Backfill (np. pierwsza synchronizacja po przerwie) nie powinien zalać
# agenta analizami starych treningów.
RECENT_HOURS = 36
RETRY_DELAYS_S = (5, 30)


def sign(secret: str, timestamp: str, delivery_id: str, body: bytes) -> str:
    message = timestamp.encode() + b"." + delivery_id.encode() + b"." + body
    return "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _started_at(workout: dict) -> dt.datetime | None:
    value = workout.get("start_date")
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def recent_workouts(workouts: Sequence[dict], now: dt.datetime) -> list[dict]:
    floor = now - dt.timedelta(hours=RECENT_HOURS)
    return [w for w in workouts if (started := _started_at(w)) is not None and started >= floor]


def delivery_id(workouts: Sequence[dict]) -> str:
    ids = ",".join(sorted(str(w["id"]) for w in workouts))
    return "workouts-" + hashlib.sha256(ids.encode()).hexdigest()[:32]


def build_event(workouts: Sequence[dict], now: dt.datetime) -> dict:
    return {
        "type": EVENT_TYPE,
        "occurredAt": now.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "data": {
            "workouts": [
                {
                    "id": w.get("id"),
                    "sport": w.get("type"),
                    "name": w.get("name"),
                    "startedAt": w.get("start_date"),
                    "startedAtLocal": w.get("start_date_local"),
                    "movingTimeS": w.get("moving_time"),
                    "distanceM": w.get("distance"),
                }
                for w in workouts
            ]
        },
    }


def notify_new_workouts(
    workouts: Sequence[dict],
    *,
    now: dt.datetime | None = None,
    post: Callable[..., requests.Response] = requests.post,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Wyślij zdarzenie o nowych treningach; zwróć True, gdy OpenBot je przyjął."""
    url = settings.openbot_workout_webhook_url
    secret = settings.openbot_workout_webhook_secret
    if not url or not secret or not workouts:
        return False
    now = now or dt.datetime.now(dt.timezone.utc)
    recent = recent_workouts(workouts, now)
    if not recent:
        logger.info("Nowe treningi są starsze niż %d h - bez sygnału do OpenBota", RECENT_HOURS)
        return False

    body = json.dumps(build_event(recent, now), separators=(",", ":"), ensure_ascii=False).encode()
    did = delivery_id(recent)
    for delay in (0, *RETRY_DELAYS_S):
        if delay:
            sleep(delay)
        timestamp = str(int(clock()))
        headers = {
            "Content-Type": "application/json",
            "X-OpenBot-Timestamp": timestamp,
            "X-OpenBot-Delivery-Id": did,
            "X-OpenBot-Signature": sign(secret, timestamp, did, body),
        }
        try:
            response = post(url, data=body, headers=headers, timeout=15)
        except requests.RequestException as exc:
            logger.warning("Sygnał do OpenBota nie doszedł (%s), ponawiam", type(exc).__name__)
            continue
        if response.status_code in (200, 202):
            logger.info("OpenBot przyjął sygnał o %d nowych treningach", len(recent))
            return True
        if response.status_code == 429 or response.status_code >= 500:
            logger.warning("OpenBot odpowiedział %d, ponawiam", response.status_code)
            continue
        logger.error("OpenBot odrzucił sygnał (%d) - sprawdź adres i sekret", response.status_code)
        return False
    logger.error("Sygnał do OpenBota nie doszedł po %d próbach", 1 + len(RETRY_DELAYS_S))
    return False
