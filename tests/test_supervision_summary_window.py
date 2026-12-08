"""The summary route has to carry the caller's window through to the service.

Fixes the round-3 finding that ``GET /summary?window=604800`` still answered with the
daily 86400 window: the handler read no query string at all, so a weekly report asked
for by an administrator silently came back as a day.
"""

import asyncio
import json
import unittest

from orchestrator import supervision


class _Recorder:
    """Stands in for the service, recording the window the route passed on."""

    def __init__(self):
        self.calls = []

    def summary(self, window=None):
        self.calls.append(window)
        return {"window": window}


class _Request:
    def __init__(self, query=None):
        self.query = dict(query or {})
        self.headers = {}


def _api():
    api = supervision.SupervisionApi.__new__(supervision.SupervisionApi)
    api.service = _Recorder()
    api._owner_for = lambda request: "owner"
    return api


def _call(api, query=None):
    return asyncio.run(
        supervision.SupervisionApi.handle_summary(api, _Request(query))
    )


class SummaryWindowRoute(unittest.TestCase):
    def test_a_weekly_window_reaches_the_service(self):
        api = _api()

        response = _call(api, {"window": "604800"})

        self.assertEqual(200, response.status)
        self.assertEqual([604800], api.service.calls)
        self.assertEqual(604800, json.loads(response.text)["window"])

    def test_no_window_keeps_the_daily_default(self):
        api = _api()

        response = _call(api, {})

        self.assertEqual(200, response.status)
        self.assertEqual([None], api.service.calls)
        self.assertIsNone(json.loads(response.text)["window"])

    def test_a_window_that_is_not_a_number_is_refused(self):
        api = _api()

        response = _call(api, {"window": "last week"})

        self.assertEqual(400, response.status)
        self.assertEqual("invalid_window", json.loads(response.text)["error"])
        self.assertEqual([], api.service.calls)

    def test_a_window_outside_the_bounds_is_refused(self):
        api = _api()

        for raw in ("10", "0", "-86400", str(31 * 24 * 60 * 60)):
            response = _call(api, {"window": raw})
            self.assertEqual(400, response.status, raw)
            self.assertEqual("invalid_window", json.loads(response.text)["error"])
        self.assertEqual([], api.service.calls)


if __name__ == "__main__":
    unittest.main()
