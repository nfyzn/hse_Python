import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from prime.morning import add_rates, check_equal, daily_rows, period


class CbrStub:
    def __init__(self, fail_on=None, status=200):
        self.fail_on = fail_on
        self.status = status
        self.calls = Counter()

    def get(self, url, *, params, timeout):
        day = params["date_req"]
        self.calls[day] += 1
        if day == self.fail_on:
            return SimpleNamespace(status_code=self.status)
        # 20 апреля действует курс, вступивший в силу 19 апреля.
        effective = "19/04/2025" if day == "20/04/2025" else day
        xml = f"""<ValCurs Date="{effective.replace('/', '.')}"><Valute>
        <CharCode>USD</CharCode><Nominal>10</Nominal><Value>800,00</Value>
        </Valute></ValCurs>"""
        return SimpleNamespace(status_code=200, content=xml.encode())


class MorningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name) / "rates.sqlite3"
        self.days, self.currency = period(13)
        self.payments = daily_rows([(day, 10, 5, 800000) for day in self.days], self.days)

    def test_variant_and_fill(self):
        self.assertEqual(self.currency, "USD")
        self.assertEqual((self.days[0], self.days[-1]), (date(2025, 4, 19), date(2025, 4, 25)))
        self.assertEqual(daily_rows([], self.days)[-1], ["2025-04-25", 0, 0, 0])
        different = [row.copy() for row in self.payments]
        different[-1][1] += 1
        with self.assertRaisesRegex(ValueError, "2025-04-25"):
            check_equal(self.payments, different)

    def report(self, session, pauses=None):
        if pauses is None:
            pauses = []
        return add_rates(self.payments, self.currency, self.cache, session,
                         pause=pauses.append)

    def cached(self):
        with closing(sqlite3.connect(self.cache)) as database:
            return database.execute("select count(*) from rates").fetchone()[0]

    def test_503_recovery_and_cached_repeat(self):
        fail_on = "23/04/2025"
        service = CbrStub(fail_on, 503)
        pauses = []
        partial = self.report(service, pauses)
        self.assertEqual(service.calls[fail_on], 3)
        self.assertEqual(service.calls.total(), 9)
        self.assertEqual(pauses, [1, 2])
        self.assertEqual([row[:4] for row in partial], self.payments)
        self.assertEqual([row[0] for row in partial if row[7] is None], ["2025-04-23"])
        self.assertEqual(partial[4][-1], "HTTP 503")
        self.assertEqual(self.cached(), 6)
        self.assertEqual(partial[1][5:8], ["2025-04-19", "80.00", "100.00"])

        service = CbrStub()
        restored = self.report(service)
        self.assertEqual(service.calls, {fail_on: 1})
        self.assertEqual(restored[4][7], "100.00")
        self.assertEqual(self.cached(), 7)
        service = CbrStub()
        self.assertEqual(self.report(service), restored)
        self.assertEqual(service.calls.total(), 0)
        self.assertEqual(self.cached(), 7)

    def test_403_is_not_retried(self):
        service = CbrStub("23/04/2025", 403)
        pauses = []
        rows = self.report(service, pauses)
        self.assertEqual(service.calls["23/04/2025"], 1)
        self.assertEqual(service.calls.total(), 7)
        self.assertEqual(pauses, [])
        self.assertEqual(rows[4][7:], [None, "HTTP 403"])
        self.assertEqual([row[:4] for row in rows], self.payments)
        self.assertEqual(self.cached(), 6)
