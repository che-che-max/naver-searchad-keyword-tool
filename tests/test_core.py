import base64
import hashlib
import hmac
import io
import json
import unittest
import urllib.error
import urllib.request

from src.core import (
    InputError,
    NaverApiError,
    NaverSearchAdClient,
    RunOptions,
    build_auth_headers,
    build_keyword_row,
    build_signature,
    chunked,
    collect_keyword_rows,
    filter_related_items,
    mock_keyword_list,
    normalise_seeds,
    normalize_keyword,
    parse_competition,
    parse_count,
    parse_input,
    parse_keywords,
    summarize_rows,
)


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_http_error(code, body, headers=None):
    return urllib.error.HTTPError(
        "https://api.searchad.naver.com/keywordstool",
        code,
        "error",
        headers,
        io.BytesIO(json.dumps(body).encode("utf-8")),
    )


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


class SignatureTests(unittest.TestCase):
    def test_signature_matches_independent_hmac(self):
        ts, method, path, secret = "1700000000123", "GET", "/keywordstool", "my-secret-key"
        expected = base64.b64encode(
            hmac.new(secret.encode(), f"{ts}.{method}.{path}".encode(), hashlib.sha256).digest()
        ).decode()
        self.assertEqual(build_signature(ts, method, path, secret), expected)
        self.assertEqual(len(build_signature(ts, method, path, secret)), 44)

    def test_signature_changes_with_timestamp_and_secret(self):
        base = build_signature("1700000000123", "GET", "/keywordstool", "secret")
        self.assertNotEqual(base, build_signature("1700000000124", "GET", "/keywordstool", "secret"))
        self.assertNotEqual(base, build_signature("1700000000123", "GET", "/keywordstool", "other"))
        self.assertNotEqual(base, build_signature("1700000000123", "POST", "/keywordstool", "secret"))

    def test_auth_headers_contain_four_headers(self):
        headers = build_auth_headers("123", "license", "secret", timestamp_ms="1700000000123")
        self.assertEqual(headers["X-Timestamp"], "1700000000123")
        self.assertEqual(headers["X-API-KEY"], "license")
        self.assertEqual(headers["X-Customer"], "123")
        self.assertEqual(
            headers["X-Signature"],
            build_signature("1700000000123", "GET", "/keywordstool", "secret"),
        )

    def test_client_repr_hides_secrets(self):
        client = NaverSearchAdClient("123", "license-value", "secret-value")
        self.assertNotIn("license-value", repr(client))
        self.assertNotIn("secret-value", repr(client))


class ParsingTests(unittest.TestCase):
    def test_normalize_keyword(self):
        self.assertEqual(normalize_keyword("공기 청정기"), "공기청정기")
        self.assertEqual(normalize_keyword("  Iphone 15 Pro "), "IPHONE15PRO")
        self.assertEqual(normalize_keyword("선크림\u3000추천"), "선크림추천")
        self.assertEqual(normalize_keyword(""), "")

    def test_parse_count(self):
        self.assertEqual(parse_count(24130), (24130, False))
        self.assertEqual(parse_count("< 10"), (0, True))
        self.assertEqual(parse_count("<10"), (0, True))
        self.assertEqual(parse_count("123"), (123, False))
        self.assertEqual(parse_count(7), (7, True))
        self.assertEqual(parse_count(None), (0, True))
        self.assertEqual(parse_count("abc"), (0, True))

    def test_parse_competition(self):
        self.assertEqual(parse_competition("낮음"), ("low", 1))
        self.assertEqual(parse_competition("중간"), ("medium", 2))
        self.assertEqual(parse_competition("높음"), ("high", 3))
        self.assertEqual(parse_competition("high"), ("high", 3))
        self.assertEqual(parse_competition(None), ("unknown", None))
        self.assertEqual(parse_competition("??"), ("unknown", None))

    def test_build_keyword_row(self):
        row = build_keyword_row(
            SAMPLE_ITEM, seed_keyword="선크림", is_seed=True, fetched_at="2026-12-24T00:00:00.000Z"
        )
        self.assertTrue(row["found"])
        self.assertTrue(row["isSeed"])
        self.assertEqual(row["monthlySearchesPc"], 8130)
        self.assertEqual(row["monthlySearchesMobile"], 16000)
        self.assertEqual(row["monthlySearchesTotal"], 24130)
        self.assertEqual(row["monthlySearchesPcRaw"], "8130")
        self.assertFalse(row["lowVolume"])
        self.assertEqual(row["mobileShare"], round(16000 / 24130, 4))
        self.assertEqual(row["avgMonthlyClicksTotal"], round(16.8 + 122.3, 2))
        self.assertEqual(row["estimatedCtrPercent"], round((139.1 / 24130) * 100, 2))
        self.assertEqual(row["competition"], "medium")
        self.assertEqual(row["competitionRaw"], "중간")
        self.assertEqual(row["competitionScore"], 2)
        self.assertEqual(row["avgAdsShown"], 8.0)
        self.assertEqual(row["dataSource"], "naver-searchad-keywordstool")
        self.assertFalse(row["mock"])

    def test_build_keyword_row_low_volume(self):
        item = dict(SAMPLE_ITEM, relKeyword="nicho", monthlyPcQcCnt="< 10", monthlyMobileQcCnt="< 10")
        row = build_keyword_row(item, seed_keyword="nicho", is_seed=True, fetched_at="t")
        self.assertEqual(row["monthlySearchesTotal"], 0)
        self.assertTrue(row["pcLowVolume"])
        self.assertTrue(row["mobileLowVolume"])
        self.assertTrue(row["lowVolume"])
        self.assertEqual(row["monthlySearchesPcRaw"], "< 10")
        self.assertIsNone(row["mobileShare"])
        self.assertIsNone(row["estimatedCtrPercent"])


class FilteringTests(unittest.TestCase):
    def setUp(self):
        self.items = [
            {"relKeyword": "선크림", "monthlyPcQcCnt": 8130, "monthlyMobileQcCnt": 16000},
            {"relKeyword": "무기자차선크림", "monthlyPcQcCnt": 1330, "monthlyMobileQcCnt": 9600},
            {"relKeyword": "선크림추천", "monthlyPcQcCnt": 200, "monthlyMobileQcCnt": 900},
            {"relKeyword": "캠핑용품", "monthlyPcQcCnt": 5000, "monthlyMobileQcCnt": 20000},
            {"relKeyword": "선크림저가", "monthlyPcQcCnt": "< 10", "monthlyMobileQcCnt": "< 10"},
            {"relKeyword": "무기자차선크림", "monthlyPcQcCnt": 1, "monthlyMobileQcCnt": 1},
        ]

    def test_excludes_seed_and_duplicates(self):
        options = RunOptions(max_related_per_keyword=10, sort_related_by="volume")
        result = filter_related_items(self.items, seed_normalized="선크림", options=options)
        keywords = [i["relKeyword"] for i in result]
        self.assertNotIn("선크림", keywords)
        self.assertEqual(keywords.count("무기자차선크림"), 1)
        self.assertEqual(keywords[0], "캠핑용품")

    def test_must_contain_seed_and_min_volume(self):
        options = RunOptions(
            max_related_per_keyword=10,
            sort_related_by="volume",
            related_must_contain_seed=True,
            min_monthly_searches=100,
            include_low_volume=False,
        )
        result = filter_related_items(self.items, seed_normalized="선크림", options=options)
        keywords = [i["relKeyword"] for i in result]
        self.assertEqual(keywords, ["무기자차선크림", "선크림추천"])

    def test_limit_and_relevance_order(self):
        options = RunOptions(max_related_per_keyword=2, sort_related_by="relevance")
        result = filter_related_items(self.items, seed_normalized="선크림", options=options)
        self.assertEqual([i["relKeyword"] for i in result], ["무기자차선크림", "선크림추천"])

    def test_exclude_low_volume_rows_when_disabled(self):
        options = RunOptions(max_related_per_keyword=10, sort_related_by="volume", include_low_volume=False)
        result = filter_related_items(self.items, seed_normalized="선크림", options=options)
        self.assertNotIn("선크림저가", [i["relKeyword"] for i in result])

    def test_chunked(self):
        self.assertEqual(chunked(list(range(12)), 5), [[0, 1, 2, 3, 4], [5, 6, 7, 8, 9], [10, 11]])
        self.assertEqual(chunked([], 5), [])


class MockDataTests(unittest.TestCase):
    def test_mock_data_is_deterministic_and_labelled(self):
        first = mock_keyword_list("선크림", include_related=True)
        second = mock_keyword_list("선크림", include_related=True)
        self.assertEqual(first, second)
        self.assertEqual(first[0]["relKeyword"], "선크림")
        self.assertGreater(len(first), 10)
        low = [i for i in first if str(i["monthlyPcQcCnt"]).startswith("<")]
        self.assertTrue(low, "mock data should include a '< 10' value to exercise parsing")

    def test_mock_without_related(self):
        items = mock_keyword_list("캠핑의자", include_related=False)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["relKeyword"], "캠핑의자")


class ClientTests(unittest.TestCase):
    def make_client(self, opener, *, max_retries=3, sleeps=None):
        return NaverSearchAdClient(
            "1234567",
            "license-abc",
            "secret-xyz",
            max_retries=max_retries,
            base_backoff=1.0,
            sleep=(sleeps.append if sleeps is not None else (lambda _: None)),
            opener=opener,
            random_fn=lambda: 0.0,
            clock=lambda: 1700000000.123,
        )

    def test_request_url_headers_and_success(self):
        captured = {}

        def opener(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = {k.lower(): v for k, v in request.header_items()}
            captured["timeout"] = timeout
            return FakeResponse({"keywordList": [SAMPLE_ITEM]})

        client = self.make_client(opener)
        result = client.fetch_keyword_tool(["선크림", "캠핑의자"])
        self.assertEqual(len(result), 1)
        self.assertIn("https://api.searchad.naver.com/keywordstool?", captured["url"])
        self.assertIn("hintKeywords=", captured["url"])
        self.assertIn("showDetail=1", captured["url"])
        ts = "1700000000123"
        self.assertEqual(captured["headers"]["x-timestamp"], ts)
        self.assertEqual(captured["headers"]["x-api-key"], "license-abc")
        self.assertEqual(captured["headers"]["x-customer"], "1234567")
        self.assertEqual(
            captured["headers"]["x-signature"],
            build_signature(ts, "GET", "/keywordstool", "secret-xyz"),
        )

    def test_rejects_more_than_five_hints(self):
        client = self.make_client(lambda *a, **k: FakeResponse({"keywordList": []}))
        with self.assertRaises(InputError):
            client.fetch_keyword_tool(["a", "b", "c", "d", "e", "f"])

    def test_retry_on_429_then_success(self):
        attempts = {"n": 0}
        sleeps = []

        def opener(request, timeout):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise make_http_error(429, {"code": 429, "message": "Too Many Requests"})
            return FakeResponse({"keywordList": [SAMPLE_ITEM]})

        client = self.make_client(opener, max_retries=3, sleeps=sleeps)
        result = client.fetch_keyword_tool(["선크림"])
        self.assertEqual(len(result), 1)
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(len(sleeps), 2)
        self.assertLess(sleeps[0], sleeps[1])

    def test_429_exhausted_raises_helpful_error(self):
        sleeps = []
        calls = {"n": 0}

        def opener(request, timeout):
            calls["n"] += 1
            raise make_http_error(429, {"code": 429, "message": "Too Many Requests"})

        client = self.make_client(opener, max_retries=2, sleeps=sleeps)
        with self.assertRaises(NaverApiError) as ctx:
            client.fetch_keyword_tool(["선크림"])
        self.assertEqual(ctx.exception.status, 429)
        self.assertIn("429", ctx.exception.user_message())
        self.assertIn("requestDelayMs", ctx.exception.user_message())
        self.assertEqual(calls["n"], 3)  # initial try + 2 retries

    def test_403_is_not_retried_and_mentions_credentials(self):
        calls = {"n": 0}
        sleeps = []

        def opener(request, timeout):
            calls["n"] += 1
            raise make_http_error(403, {"code": 11001, "message": "auth failed"})

        client = self.make_client(opener, max_retries=4, sleeps=sleeps)
        with self.assertRaises(NaverApiError) as ctx:
            client.fetch_keyword_tool(["선크림"])
        self.assertEqual(calls["n"], 1)
        self.assertEqual(sleeps, [])
        message = ctx.exception.user_message()
        self.assertIn("403", message)
        self.assertIn("API Manager", message)
        self.assertIn("Customer ID", message)

    def test_400_hint_keywords_message(self):
        def opener(request, timeout):
            raise make_http_error(400, {"code": 11001, "message": "hintKeywords 파라미터가 유효하지 않습니다."})

        client = self.make_client(opener)
        with self.assertRaises(NaverApiError) as ctx:
            client.fetch_keyword_tool(["선크림"])
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("comma", ctx.exception.user_message().lower())

    def test_network_error_retried_then_raised(self):
        sleeps = []
        calls = {"n": 0}

        def opener(request, timeout):
            calls["n"] += 1
            raise urllib.error.URLError("temporary failure")

        client = self.make_client(opener, max_retries=1, sleeps=sleeps)
        with self.assertRaises(NaverApiError) as ctx:
            client.fetch_keyword_tool(["선크림"])
        self.assertEqual(calls["n"], 2)
        self.assertIn("Could not reach", ctx.exception.user_message())


class CollectionTests(unittest.TestCase):
    def test_normalise_seeds_dedupes_and_normalizes(self):
        seeds = normalise_seeds(["선크림", " 선크림 ", "선 크림", "Iphone 15", "iphone15", ""])
        self.assertEqual(seeds, [("선크림", "선크림"), ("Iphone 15", "IPHONE15")])

    def test_batches_five_seeds_when_related_disabled(self):
        seeds = normalise_seeds([f"키워드{i}" for i in range(12)])
        seen_batches = []

        def fetch(hints):
            seen_batches.append(list(hints))
            return [dict(SAMPLE_ITEM, relKeyword=h, monthlyPcQcCnt=100, monthlyMobileQcCnt=200) for h in hints]

        rows, stats = collect_keyword_rows(
            seeds, RunOptions(include_related=False), fetch_fn=fetch, fetched_at="t"
        )
        self.assertEqual([len(b) for b in seen_batches], [5, 5, 2])
        self.assertEqual(stats["apiCalls"], 3)
        self.assertEqual(stats["totalRows"], 12)
        self.assertEqual(stats["seedsFound"], 12)
        self.assertTrue(all(r["isSeed"] for r in rows))
        self.assertTrue(all(r["found"] for r in rows))

    def test_one_seed_per_request_when_related_enabled(self):
        seeds = normalise_seeds(["선크림", "없는키워드"])
        seen_batches = []

        def fetch(hints):
            seen_batches.append(list(hints))
            if hints == ["선크림"]:
                return [
                    dict(SAMPLE_ITEM, relKeyword="선크림"),
                    dict(SAMPLE_ITEM, relKeyword="무기자차선크림", monthlyPcQcCnt=1330, monthlyMobileQcCnt=9600),
                    dict(SAMPLE_ITEM, relKeyword="캠핑용품", monthlyPcQcCnt=10, monthlyMobileQcCnt=20),
                ]
            return []

        options = RunOptions(
            include_related=True,
            max_related_per_keyword=5,
            sort_related_by="volume",
            related_must_contain_seed=True,
        )
        rows, stats = collect_keyword_rows(seeds, options, fetch_fn=fetch, fetched_at="t")
        self.assertEqual(seen_batches, [["선크림"], ["없는키워드"]])
        self.assertEqual(stats["apiCalls"], 2)
        self.assertEqual(stats["seedsFound"], 1)
        self.assertEqual(stats["seedsNotFound"], 1)
        self.assertEqual(stats["relatedRows"], 1)
        self.assertEqual(rows[0]["keyword"], "선크림")
        self.assertEqual(rows[1]["keyword"], "무기자차선크림")
        self.assertEqual(rows[1]["seedKeyword"], "선크림")
        self.assertFalse(rows[1]["isSeed"])
        self.assertFalse(rows[2]["found"])
        self.assertEqual(rows[2]["seedKeyword"], "없는키워드")
        self.assertIsNone(rows[2]["monthlySearchesTotal"])

    def test_summary_totals(self):
        rows = [
            build_keyword_row(SAMPLE_ITEM, seed_keyword="선크림", is_seed=True, fetched_at="t"),
            build_keyword_row(
                dict(SAMPLE_ITEM, relKeyword="무기자차선크림", monthlyPcQcCnt="< 10", monthlyMobileQcCnt="< 10"),
                seed_keyword="선크림",
                is_seed=False,
                fetched_at="t",
            ),
        ]
        summary = summarize_rows(
            rows,
            stats={"seedsRequested": 1, "seedsFound": 1, "seedsNotFound": 0, "relatedRows": 1, "apiCalls": 1},
            mode="live",
            started_at="a",
            finished_at="b",
            options=RunOptions(),
        )
        self.assertEqual(summary["stats"]["totalRows"], 2)
        self.assertEqual(summary["stats"]["foundRows"], 2)
        self.assertEqual(summary["stats"]["relatedRows"], 1)
        self.assertEqual(summary["totals"]["monthlySearchesTotal"], 24130)
        self.assertEqual(summary["competitionCounts"]["medium"], 2)
        self.assertEqual(len(summary["topSeedsBySearches"]), 1)
        self.assertEqual(summary["topSeedsBySearches"][0]["keyword"], "선크림")


class InputValidationTests(unittest.TestCase):
    ENV = {
        "NAVER_AD_CUSTOMER_ID": "111",
        "NAVER_AD_ACCESS_LICENSE": "lic",
        "NAVER_AD_SECRET_KEY": "sec",
    }

    def test_parse_keywords_from_list_and_string(self):
        self.assertEqual(parse_keywords(["선크림", " ", "선크림", "캠핑의자"]), ["선크림", "캠핑의자"])
        self.assertEqual(parse_keywords("선크림\n캠핑의자\r\n"), ["선크림", "캠핑의자"])
        self.assertEqual(parse_keywords(["선크림\n캠핑의자"]), ["선크림", "캠핑의자"])

    def test_keyword_with_comma_rejected(self):
        with self.assertRaises(InputError) as ctx:
            parse_keywords(["선크림,캠핑의자"])
        self.assertIn("comma", str(ctx.exception).lower())

    def test_missing_keywords_in_live_mode(self):
        with self.assertRaises(InputError) as ctx:
            parse_input({"mode": "live"}, env=self.ENV)
        self.assertIn("No keywords", str(ctx.exception))

    def test_mock_mode_needs_no_credentials(self):
        mode, keywords, options, credentials = parse_input(
            {"mode": "mock", "keywords": ["선크림"]}, env={}
        )
        self.assertEqual(mode, "mock")
        self.assertEqual(keywords, ["선크림"])
        self.assertEqual(credentials["customer_id"], "")

    def test_missing_credentials_message(self):
        with self.assertRaises(InputError) as ctx:
            parse_input({"mode": "live", "keywords": ["선크림"]}, env={})
        message = str(ctx.exception)
        self.assertIn("Customer ID", message)
        self.assertIn("Access license", message)
        self.assertIn("Secret key", message)
        self.assertIn("mock", message)
        self.assertIn("API Manager", message)

    def test_credentials_from_input_take_precedence(self):
        _, _, _, credentials = parse_input(
            {
                "mode": "live",
                "keywords": ["선크림"],
                "naverCustomerId": "999",
                "naverAccessLicense": "input-lic",
                "naverSecretKey": "input-sec",
            },
            env=self.ENV,
        )
        self.assertEqual(credentials["customer_id"], "999")
        self.assertEqual(credentials["access_license"], "input-lic")
        self.assertEqual(credentials["secret_key"], "input-sec")

    def test_invalid_option_values(self):
        with self.assertRaises(InputError):
            parse_input({"mode": "weird", "keywords": ["a"]}, env=self.ENV)
        with self.assertRaises(InputError):
            parse_input({"mode": "mock", "keywords": ["a"], "maxRelatedPerKeyword": 9999}, env={})
        with self.assertRaises(InputError):
            parse_input({"mode": "mock", "keywords": ["a"], "sortRelatedBy": "alphabet"}, env={})
        with self.assertRaises(InputError):
            parse_input({"mode": "mock", "keywords": ["a"], "requestDelayMs": -1}, env={})

    def test_too_many_keywords(self):
        with self.assertRaises(InputError):
            parse_input({"mode": "mock", "keywords": [f"k{i}" for i in range(1001)]}, env={})

    def test_defaults(self):
        mode, keywords, options, _ = parse_input({"mode": "mock", "keywords": ["선크림"]}, env={})
        self.assertEqual(mode, "mock")
        self.assertTrue(options.include_related)
        self.assertEqual(options.max_related_per_keyword, 20)
        self.assertEqual(options.sort_related_by, "volume")
        self.assertEqual(options.min_monthly_searches, 0)
        self.assertEqual(options.request_delay_ms, 250)
        self.assertEqual(options.max_retries, 4)


if __name__ == "__main__":
    unittest.main()
