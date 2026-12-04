from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import unittest
from unittest import mock

import requests

from health_agent.channels import openbot_webhook as wh
from health_agent.ingest.intervals import new_activities

NOW = dt.datetime(2026, 12, 4, 10, 0, tzinfo=dt.timezone.utc)
SECRET = "test-secret"
URL = "https://example.invalid/hooks/routine"


def _workout(id_: str, hours_ago: float) -> dict:
    started = NOW - dt.timedelta(hours=hours_ago)
    return {
        "id": id_,
        "type": "Run",
        "name": "Morning Run",
        "start_date": started.isoformat().replace("+00:00", "Z"),
        "moving_time": 1800,
        "distance": 5000.0,
        "average_heartrate": 150,
    }


class _Response:
    def __init__(self, status_code: int):
        self.status_code = status_code


class OpenBotWebhookTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.multiple(
            wh.settings, openbot_workout_webhook_url=URL, openbot_workout_webhook_secret=SECRET
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _send(self, workouts, statuses):
        calls = []
        responses = iter(statuses)

        def post(url, data, headers, timeout):
            calls.append((url, data, headers))
            status = next(responses)
            if isinstance(status, Exception):
                raise status
            return _Response(status)

        ok = wh.notify_new_workouts(workouts, now=NOW, post=post, sleep=lambda _: None, clock=lambda: 1_700_000_000)
        return ok, calls

    def test_signature_follows_openbot_format(self) -> None:
        ok, calls = self._send([_workout("i1", 1)], [202])
        self.assertTrue(ok)
        url, body, headers = calls[0]
        self.assertEqual(url, URL)
        self.assertEqual(headers["X-OpenBot-Timestamp"], "1700000000")
        expected = hmac.new(
            SECRET.encode(),
            b"1700000000." + headers["X-OpenBot-Delivery-Id"].encode() + b"." + body,
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(headers["X-OpenBot-Signature"], "sha256=" + expected)
        event = json.loads(body)
        self.assertEqual(event["type"], wh.EVENT_TYPE)
        self.assertEqual([w["id"] for w in event["data"]["workouts"]], ["i1"])
        # tylko minimalny opis, bez tętna i innych pomiarów
        self.assertNotIn("average_heartrate", json.dumps(event))

    def test_old_workouts_and_missing_config_send_nothing(self) -> None:
        ok, calls = self._send([_workout("old", wh.RECENT_HOURS + 1)], [])
        self.assertFalse(ok)
        self.assertEqual(calls, [])
        with mock.patch.object(wh.settings, "openbot_workout_webhook_url", None):
            ok, calls = self._send([_workout("i1", 1)], [])
        self.assertFalse(ok)
        self.assertEqual(calls, [])

    def test_retries_transient_errors_with_same_delivery_id(self) -> None:
        ok, calls = self._send([_workout("i1", 1)], [503, requests.ConnectionError(), 202])
        self.assertTrue(ok)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len({c[2]["X-OpenBot-Delivery-Id"] for c in calls}), 1)

    def test_rejected_request_is_not_retried(self) -> None:
        ok, calls = self._send([_workout("i1", 1)], [401])
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)

    def test_delivery_id_is_stable_and_order_independent(self) -> None:
        a, b = _workout("i1", 1), _workout("i2", 2)
        self.assertEqual(wh.delivery_id([a, b]), wh.delivery_id([b, a]))
        self.assertNotEqual(wh.delivery_id([a]), wh.delivery_id([a, b]))


class NewActivitiesTests(unittest.TestCase):
    def test_skips_known_and_duplicate_ids(self) -> None:
        activities = [{"id": "i1"}, {"id": "i2"}, {"id": "i2"}, {"id": None}, {"id": "i3"}]
        fresh = new_activities(activities, {"i1"})
        self.assertEqual([a["id"] for a in fresh], ["i2", "i3"])


if __name__ == "__main__":
    unittest.main()
