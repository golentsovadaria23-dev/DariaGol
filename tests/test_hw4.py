import io
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import contextmanager, redirect_stdout
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

from prime.hw4.cli import main, variant_period
from prime.hw4.payments import PaymentDay, StorageError, compare_payments
from prime.hw4.rates import CBR_URL, fetch_rate, parse_rate


SUNDAY = date(2025, 4, 13)
SATURDAY = date(2025, 4, 12)


def rate_xml(rate_day, currency="USD", nominal=1, value="80,0000", unit="80,0000"):
    unit_xml = f"<VunitRate>{unit}</VunitRate>" if unit else ""
    return (
        '<?xml version="1.0" encoding="windows-1251"?>'
        f'<ValCurs Date="{rate_day:%d.%m.%Y}">'
        f"<Valute><CharCode>{currency}</CharCode><Nominal>{nominal}</Nominal>"
        f"<Name>Название валюты</Name><Value>{value}</Value>{unit_xml}</Valute>"
        "</ValCurs>"
    ).encode("cp1251")


@contextmanager
def payments_fixture(first_day, stop_day):
    rows = [PaymentDay(day, 3, 2, 800_000)
            for day in (first_day + timedelta(days=i) for i in range((stop_day - first_day).days))
            if day != first_day + timedelta(days=2)]
    yield lambda: rows, "fixture"


class HomeworkTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.cache = Path(temp) / "rates.sqlite3"
        self.requests = Counter()
        self.fail_status = None
        self.selected_value = "80,0000"
        self.pause = self.enterContext(patch("prime.hw4.rates.sleep"))
        self.enterContext(patch("prime.hw4.cli.postgres_query", payments_fixture))
        self.enterContext(patch("requests.Session.get", side_effect=self.cbr_response))

    def cbr_response(self, url, *, params, timeout, allow_redirects):
        self.assertEqual(url, CBR_URL)
        self.assertGreater(min(timeout), 0)
        self.assertFalse(allow_redirects)
        day = datetime.strptime(params["date_req"], "%d/%m/%Y").date()
        self.requests[day] += 1
        if day == SUNDAY and self.fail_status:
            return SimpleNamespace(status_code=self.fail_status, content=b"")
        rate_day = SATURDAY if day == SUNDAY else day
        value = self.selected_value if day == SUNDAY else "80,0000"
        return SimpleNamespace(status_code=200, content=rate_xml(rate_day, value=value, unit=value))

    def run_report(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["report", "--variant", "7", "--cache", str(self.cache)]), 0)
        lines = output.getvalue().splitlines()[2:]
        self.assertEqual(len(lines), 7)
        return lines

    def cache_rows(self):
        connection = sqlite3.connect(self.cache)
        try:
            return connection.execute("SELECT * FROM rates ORDER BY request_day, currency").fetchall()
        finally:
            connection.close()

    def test_503_then_recovery_then_full_cache(self):
        self.fail_status = 503
        with self.assertLogs("prime.hw4.rates", level="WARNING") as log:
            first = self.run_report()
        self.assertEqual(len(log.output), 3)
        self.assertTrue(all("2025-04-13 USD" in line and "HTTP 503" in line for line in log.output))
        self.assertEqual(self.requests[SUNDAY], 3)
        self.assertEqual(self.requests.total(), 9)
        self.assertEqual(self.pause.call_count, 2)
        self.assertEqual(len(self.cache_rows()), 6)
        self.assertIn("| 3 | 2 | 800000 | USD |  |  |  | HTTP 503", first[0])
        self.assertIn("| 0 | 0 | 0 | USD |", first[2])

        self.fail_status = None
        self.requests.clear()
        restored = self.run_report()
        self.assertEqual(self.requests, Counter({SUNDAY: 1}))
        self.assertIn("| 2025-04-12 | 80.0000 | 100.00 |", restored[0])
        self.assertEqual(first[1:], restored[1:])
        saved = self.cache_rows()
        self.assertEqual(len(saved), 7)

        self.requests.clear()
        self.assertEqual(self.run_report(), restored)
        self.assertEqual(self.requests.total(), 0)
        self.assertEqual(self.cache_rows(), saved)

    def test_403_has_no_retry_and_keeps_ruble_revenue(self):
        self.fail_status = 403
        with self.assertLogs("prime.hw4.rates", level="WARNING") as log:
            lines = self.run_report()
        self.assertEqual(self.requests[SUNDAY], 1)
        self.assertEqual(self.requests.total(), 7)
        self.assertIn("| 3 | 2 | 800000 | USD |  |  |  | HTTP 403 |", lines[0])
        self.assertEqual(len(log.output), 1)
        self.assertIn("2025-04-13 USD: HTTP 403", log.output[0])
        self.assertEqual(len(self.cache_rows()), 6)
        self.pause.assert_not_called()

    def test_corrected_rate_updates_one_row_and_only_foreign_revenue(self):
        before = self.run_report()
        self.selected_value = "100,0000"
        self.requests.clear()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["refresh-rate", "--date", str(SUNDAY), "--currency", "USD",
                                   "--cache", str(self.cache)]), 0)
        self.assertEqual(self.requests, Counter({SUNDAY: 1}))
        self.requests.clear()
        after = self.run_report()
        self.assertEqual(self.requests.total(), 0)
        self.assertIn("| 3 | 2 | 800000 | USD | 2025-04-12 | 80.0000 | 100.00 |", before[0])
        self.assertIn("| 3 | 2 | 800000 | USD | 2025-04-12 | 100.0000 | 80.00 |", after[0])
        self.assertEqual(before[1:], after[1:])
        self.assertEqual(len(self.cache_rows()), 7)

    def test_retry_after_timeout_and_429(self):
        response = SimpleNamespace(status_code=200, content=rate_xml(SATURDAY))
        with patch("requests.Session.get", side_effect=[requests.Timeout(),
                   SimpleNamespace(status_code=429), response]) as get:
            with self.assertLogs("prime.hw4.rates", level="WARNING"):
                with requests.Session() as session:
                    rate = fetch_rate(session, SUNDAY, "USD")
        self.assertEqual(rate.rub_per_unit, Decimal("80"))
        self.assertEqual(get.call_count, 3)
        self.assertEqual([call.args for call in self.pause.call_args_list], [(1,), (2,)])

    def test_nominal_and_variant(self):
        self.assertEqual(variant_period(3), (date(2025, 4, 9), date(2025, 4, 16), "JPY"))
        xml = rate_xml(SATURDAY, currency="JPY", nominal=100, value="55,25", unit=None)
        self.assertEqual(parse_rate(xml, "JPY"), (SATURDAY, Decimal("0.5525")))

    def test_comparison_names_first_mismatching_date(self):
        with self.assertRaisesRegex(StorageError, str(SUNDAY)):
            compare_payments([PaymentDay(SUNDAY, 3, 2, 10)], [PaymentDay(SUNDAY, 3, 2, 9)])


if __name__ == "__main__":
    unittest.main()
