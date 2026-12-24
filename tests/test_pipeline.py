import asyncio
import unittest

from src.core import InputError, NaverApiError
from src.main import process


class Recorder:
    def __init__(self):
        self.rows = []
        self.summary = None
        self.logs = []

    async def push_rows(self, batch):
        self.rows.extend(batch)

    async def set_summary(self, summary):
        self.summary = summary

    def log(self, message):
        self.logs.append(message)


SAMPLE_ITEM = {
    "relKeyword": "선크림",
    "monthlyPcQcCnt": 8130,
    "monthlyMobileQcCnt": 16000,
    "monthlyAvePcClkCnt": 16.8,
    "monthlyAveMobileClkCnt": 122.3,
    "monthlyAvePcCtr": 0.21,
    "monthlyAveMobileCtr": 0.76,
    "plAvgDepth": 8,
    "compIdx": "중간",
}


class PipelineTests(unittest.TestCase):
    def run_mock(self, input_data):
        rec = Recorder()
        summary = asyncio.run(
            process(
                input_data,
                push_rows=rec.push_rows,
                set_summary=rec.set_summary,
                log=rec.log,
                env={},
            )
        )
        return rec, summary

    def test_mock_mode_pipeline(self):
        rec, summary = self.run_mock(
            {
                "mode": "mock",
                "keywords": ["선크림", "캠핑의자"],
                "includeRelated": True,
                "maxRelatedPerKeyword": 5,
                "sortRelatedBy": "volume",
            }
        )
        self.assertEqual(summary["mode"], "mock")
        self.assertTrue(summary["mock"])
        self.assertEqual(summary["dataSource"], "mock")
        self.assertEqual(summary["stats"]["seedsRequested"], 2)
        self.assertEqual(summary["stats"]["seedsFound"], 2)
        self.assertEqual(summary["stats"]["relatedRows"], 10)
        self.assertEqual(summary["stats"]["totalRows"], 12)
        self.assertEqual(len(rec.rows), 12)
        self.assertTrue(all(row["dataSource"] == "mock" and row["mock"] is True for row in rec.rows))
        self.assertTrue(all(row["found"] for row in rec.rows))
        self.assertEqual(rec.summary, summary)
        self.assertFalse(summary["billing"]["enabled"])
        self.assertEqual(summary["billing"]["billedEvents"], 0)
        # Summary totals must match the pushed rows.
        self.assertEqual(
            summary["totals"]["monthlySearchesTotal"],
            sum(r["monthlySearchesTotal"] for r in rec.rows if r["found"]),
        )
        # Related rows are sorted by volume within each seed.
        related = [r for r in rec.rows if not r["isSeed"] and r["seedKeyword"] == "선크림"]
        volumes = [r["monthlySearchesTotal"] for r in related]
        self.assertEqual(volumes, sorted(volumes, reverse=True))

    def test_mock_mode_filters(self):
        rec, summary = self.run_mock(
            {
                "mode": "mock",
                "keywords": ["선크림"],
                "includeRelated": True,
                "maxRelatedPerKeyword": 500,
                "relatedMustContainSeed": False,
                "minMonthlySearches": 1000,
                "includeLowVolume": False,
            }
        )
        self.assertTrue(rec.rows)
        for row in rec.rows:
            if not row["isSeed"]:
                self.assertGreaterEqual(row["monthlySearchesTotal"], 1000)
                self.assertFalse(row["lowVolume"])
        # seed row is still first and present even if below threshold
        self.assertTrue(rec.rows[0]["isSeed"])

    def test_live_mode_calls_charges_only_found_rows(self):
        rec = Recorder()
        charged = []
        fetch_calls = []

        def fake_fetch(hints):
            fetch_calls.append(list(hints))
            items = []
            for hint in hints:
                if hint == "선크림":
                    items.append(dict(SAMPLE_ITEM, relKeyword="선크림"))
                    items.append(
                        dict(
                            SAMPLE_ITEM,
                            relKeyword="무기자차선크림",
                            monthlyPcQcCnt=1330,
                            monthlyMobileQcCnt=9600,
                        )
                    )
                # "없는키워드" intentionally returns nothing
            return items

        async def charge(row):
            charged.append(row["keyword"])
            return True

        summary = asyncio.run(
            process(
                {
                    "mode": "live",
                    "keywords": ["선크림", "없는키워드"],
                    "includeRelated": True,
                    "maxRelatedPerKeyword": 5,
                    "naverCustomerId": "123",
                    "naverAccessLicense": "lic",
                    "naverSecretKey": "sec",
                },
                push_rows=rec.push_rows,
                set_summary=rec.set_summary,
                charge_found_row=charge,
                log=rec.log,
                fetch_fn=fake_fetch,
                env={"APIFY_ACTOR_PRICING_INFO": '{"pricing_model":"PAY_PER_EVENT"}'},
            )
        )
        self.assertEqual(fetch_calls, [["선크림"], ["없는키워드"]])
        self.assertEqual(summary["stats"]["seedsFound"], 1)
        self.assertEqual(summary["stats"]["seedsNotFound"], 1)
        self.assertEqual(summary["stats"]["relatedRows"], 1)
        self.assertEqual(summary["stats"]["totalRows"], 3)
        self.assertEqual(len(rec.rows), 3)
        self.assertEqual(charged, ["선크림", "무기자차선크림"])
        self.assertEqual(summary["billing"], {"enabled": True, "billedEvents": 2, "limitReached": False})
        not_found = [r for r in rec.rows if not r["found"]]
        self.assertEqual(len(not_found), 1)
        self.assertEqual(not_found[0]["seedKeyword"], "없는키워드")
        self.assertIsNone(not_found[0]["monthlySearchesTotal"])

    def test_live_mode_skips_charging_without_pricing(self):
        rec = Recorder()
        charged = []

        async def charge(row):
            charged.append(row["keyword"])
            return True

        summary = asyncio.run(
            process(
                {
                    "mode": "live",
                    "keywords": ["선크림"],
                    "includeRelated": False,
                    "naverCustomerId": "123",
                    "naverAccessLicense": "lic",
                    "naverSecretKey": "sec",
                },
                push_rows=rec.push_rows,
                set_summary=rec.set_summary,
                charge_found_row=charge,
                log=rec.log,
                fetch_fn=lambda hints: [dict(SAMPLE_ITEM, relKeyword=h) for h in hints],
                env={},
            )
        )
        self.assertEqual(charged, [])
        self.assertFalse(summary["billing"]["enabled"])
        self.assertTrue(any("not configured" in line for line in rec.logs))

    def test_charging_configured_flag_overrides_env_detection(self):
        rec = Recorder()
        charged = []

        async def charge(row):
            charged.append(row["keyword"])
            return True

        summary = asyncio.run(
            process(
                {
                    "mode": "live",
                    "keywords": ["선크림"],
                    "includeRelated": False,
                    "naverCustomerId": "123",
                    "naverAccessLicense": "lic",
                    "naverSecretKey": "sec",
                },
                push_rows=rec.push_rows,
                set_summary=rec.set_summary,
                charge_found_row=charge,
                log=rec.log,
                fetch_fn=lambda hints: [dict(SAMPLE_ITEM, relKeyword=h) for h in hints],
                env={},
                charging_configured=True,
            )
        )
        self.assertEqual(charged, ["선크림"])
        self.assertTrue(summary["billing"]["enabled"])

    def test_missing_credentials_raises_input_error(self):
        rec = Recorder()
        with self.assertRaises(InputError):
            asyncio.run(
                process(
                    {"mode": "live", "keywords": ["선크림"]},
                    push_rows=rec.push_rows,
                    set_summary=rec.set_summary,
                    env={},
                )
            )
        self.assertEqual(rec.rows, [])

    def test_api_error_propagates(self):
        rec = Recorder()

        def failing_fetch(hints):
            raise NaverApiError("rate limited", status=429, hint="wait")

        with self.assertRaises(NaverApiError):
            asyncio.run(
                process(
                    {
                        "mode": "live",
                        "keywords": ["선크림"],
                        "naverCustomerId": "123",
                        "naverAccessLicense": "lic",
                        "naverSecretKey": "sec",
                    },
                    push_rows=rec.push_rows,
                    set_summary=rec.set_summary,
                    fetch_fn=failing_fetch,
                    env={},
                )
            )
        self.assertEqual(rec.rows, [])


if __name__ == "__main__":
    unittest.main()
