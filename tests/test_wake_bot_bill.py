"""Offline tests for the wake bot's /bill (terraform/modules/wake-bot/src/bill.py):
a fake Cost Explorer client. No network, no AWS.
"""

import json
import os
import pathlib
import sys
import types
import unittest
from datetime import date

# No __pycache__ inside src/: Terraform zips that directory for the Lambda.
sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "terraform/modules/wake-bot/src"))
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda *a, **k: None))
import bill  # noqa: E402


class CEError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "nope"}}


def group(service, amount, unit="USD"):
    return {"Keys": [service], "Metrics": {"UnblendedCost": {"Amount": str(amount), "Unit": unit}}}


class FakeCE:
    def __init__(self, pages=None, forecast=12.5, usage_error=None, forecast_error=None):
        self.pages = pages if pages is not None else [[
            group("Amazon Elastic Compute Cloud - Compute", 6.25),
            group("EC2 - Other", 2.5),
            group("Amazon Virtual Private Cloud", 1.75),
            group("AWS Key Management Service", 0.001),
            group("Amazon Simple Storage Service", 0.4),
            group("AWS Lambda", 0.3),
            group("Amazon CloudWatch", 0.2),
            group("Tax", 0.0),
        ]]
        self.forecast_amount = forecast
        self.usage_error = usage_error
        self.forecast_error = forecast_error
        self.usage_calls = []
        self.forecast_calls = []

    def get_cost_and_usage(self, **kw):
        self.usage_calls.append(kw)
        if self.usage_error:
            raise self.usage_error
        i = int(kw.get("NextPageToken", 0))
        r = {"ResultsByTime": [{"Groups": self.pages[i], "Total": {}}]}
        if i + 1 < len(self.pages):
            r["NextPageToken"] = str(i + 1)
        return r

    def get_cost_forecast(self, **kw):
        self.forecast_calls.append(kw)
        if self.forecast_error:
            raise self.forecast_error
        return {"Total": {"Amount": str(self.forecast_amount), "Unit": "USD"}}


class BillTest(unittest.TestCase):
    def use(self, fake):
        self.addCleanup(setattr, bill, "_ce", bill._ce)
        bill._ce = fake
        return fake

    def test_month_to_date_top_services_and_forecast(self):
        ce = self.use(FakeCE())
        text = bill.report(date(2026, 11, 25))
        call = ce.usage_calls[0]
        self.assertEqual(call["TimePeriod"], {"Start": "2026-11-01", "End": "2026-11-25"})
        self.assertEqual(call["Metrics"], ["UnblendedCost"])
        self.assertEqual(call["GroupBy"], [{"Type": "DIMENSION", "Key": "SERVICE"}])
        self.assertNotIn("Filter", call)  # whole account, not just this project
        self.assertEqual(ce.forecast_calls[0]["TimePeriod"], {"Start": "2026-11-25", "End": "2026-12-01"})
        lines = text.splitlines()
        self.assertEqual(lines[0], "AWS bill, Nov 1–24 (month to date, whole account): $11.40")
        self.assertEqual(lines[1:6], [
            "  $6.25  Elastic Compute Cloud - Compute", "  $2.50  EC2 - Other",
            "  $1.75  Virtual Private Cloud", "  $0.40  Simple Storage Service", "  $0.30  Lambda"])
        self.assertEqual(lines[6], "  $0.20  1 other service")  # $0.00 lines (KMS, Tax) are left out
        self.assertIn("End of November forecast: ≈ $23.90", text)  # 11.40 so far + 12.50 from today
        self.assertIn("lags ~24h", text)

    def test_first_of_month_shows_last_month(self):
        ce = self.use(FakeCE(pages=[[group("EC2 - Other", 3)]], forecast=20))
        text = bill.report(date(2026, 12, 1))
        self.assertEqual(ce.usage_calls[0]["TimePeriod"], {"Start": "2026-11-01", "End": "2026-12-01"})
        self.assertTrue(text.startswith("AWS bill, Nov 1–30 (last month, whole account): $3.00"))
        self.assertEqual(ce.forecast_calls[0]["TimePeriod"], {"Start": "2026-12-01", "End": "2027-01-01"})
        self.assertIn("End of December forecast: ≈ $20.00", text)  # nothing so far this month

    def test_first_of_january(self):
        ce = self.use(FakeCE())
        bill.report(date(2027, 1, 1))
        self.assertEqual(ce.usage_calls[0]["TimePeriod"], {"Start": "2026-12-01", "End": "2027-01-01"})

    def test_second_of_month_is_one_day(self):
        self.use(FakeCE())
        self.assertIn("AWS bill, Nov 1 (month to date", bill.report(date(2026, 11, 2)))

    def test_forecast_error_is_skipped(self):
        self.use(FakeCE(forecast_error=CEError("DataUnavailableException")))
        text = bill.report(date(2026, 11, 3))
        self.assertIn("$11.40", text)
        self.assertIn("Forecast not available yet (DataUnavailableException).", text)
        self.assertNotIn("forecast: ≈", text)

    def test_usage_error(self):
        ce = self.use(FakeCE(usage_error=CEError("AccessDeniedException")))
        text = bill.report(date(2026, 11, 25))
        self.assertIn("Couldn't read Cost Explorer (AccessDeniedException)", text)
        self.assertEqual(ce.forecast_calls, [])

    def test_pages_are_summed(self):
        ce = self.use(FakeCE(pages=[[group("EC2 - Other", 1)], [group("EC2 - Other", 2), group("AWS Lambda", 0.5)]]))
        text = bill.report(date(2026, 11, 25))
        self.assertEqual(len(ce.usage_calls), 2)
        self.assertIn("$3.50", text.splitlines()[0])
        self.assertIn("  $3.00  EC2 - Other", text)

    def test_other_currency(self):
        self.use(FakeCE(pages=[[group("EC2 - Other", 4, unit="EUR")]]))
        self.assertIn(": 4.00 EUR", bill.report(date(2026, 11, 25)))

    def test_telegram_command_runs_in_lambda(self):
        # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
        import handler as h
        self.assertEqual(h.COMMANDS["bill"][0], h.LAMBDA)
        self.assertIn("/bill", h.HELP)
        self.use(FakeCE())
        r = h.COMMANDS["bill"][1]("/bill", 7, "42")
        body = json.loads(r["body"])
        self.assertEqual(body["chat_id"], 7)
        self.assertIn("whole account", body["text"])


if __name__ == "__main__":
    unittest.main()
