"""Core logic for the Naver SearchAd Keyword Tool Actor.

This module has no Apify dependency on purpose: signing, parsing, filtering,
aggregation, mock data and the Naver SearchAd API client live here so they can
be unit-tested with the Python standard library only.

Naver SearchAd API reference (official repository: naver/searchad-apidoc):
  GET https://api.searchad.naver.com/keywordstool
      ?hintKeywords=<up to 5 keywords, comma separated>&showDetail=1
  Headers:
      X-Timestamp    - current time in milliseconds since the epoch
      X-API-KEY      - access license
      X-Customer     - customer ID
      X-Signature    - base64(HMAC-SHA256(secretKey, "<timestamp>.GET./keywordstool"))
                       (the query string is NOT part of the signed message)
  Response:
      {"keywordList": [{"relKeyword", "monthlyPcQcCnt", "monthlyMobileQcCnt",
                        "monthlyAvePcClkCnt", "monthlyAveMobileClkCnt",
                        "monthlyAvePcCtr", "monthlyAveMobileCtr",
                        "plAvgDepth", "compIdx"}, ...]}

Notes confirmed with the official Naver SearchAd API team (GitHub issues
#1532, #1552, #1558, #1560, Nov-Dec 2026):
  * monthlyPcQcCnt / monthlyMobileQcCnt are a rolling sum of the last 30 days.
  * A value below 10 is returned as the string "<10" (sometimes "< 10").
  * hintKeywords accepts at most 5 keywords per request.
  * Rate limits apply per CUSTOMER_ID and per source IP; HTTP 429 has no
    Retry-After header, so exponential backoff with jitter is required.
  * Per the Naver SearchAd API Terms (effective 2026-11-04) the data may only
    be used to manage the member's own (or a delegated advertiser's) search
    ads. See README for the compliance note.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Sequence

NAVER_API_BASE = "https://api.searchad.naver.com"
KEYWORD_TOOL_PATH = "/keywordstool"
MAX_HINTS_PER_REQUEST = 5
MAX_KEYWORDS = 1000
MAX_RELATED_PER_KEYWORD = 500
DEFAULT_MAX_RELATED = 20
DATA_SOURCE_LIVE = "naver-searchad-keywordstool"
DATA_SOURCE_MOCK = "mock"


class InputError(ValueError):
    """Raised when the Actor input is missing or invalid (user-fixable)."""


class NaverApiError(RuntimeError):
    """Raised when the Naver SearchAd API rejects a request."""

    def __init__(self, message: str, *, status: int | None = None, code: Any = None, hint: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.hint = hint

    def user_message(self) -> str:
        parts = [str(self)]
        if self.hint:
            parts.append(self.hint)
        return "\n".join(parts)


def utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 string with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Naver request signing
# ---------------------------------------------------------------------------

def build_signature(timestamp_ms: str, method: str, path: str, secret_key: str) -> str:
    """Build the X-Signature header value.

    message = "<timestamp_ms>.<METHOD>.<path>", signed with HMAC-SHA256 using
    the secret key and base64 encoded. The query string is excluded.
    """
    message = f"{timestamp_ms}.{method.upper()}.{path}".encode("utf-8")
    digest = hmac.new(secret_key.encode("utf-8"), message, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def build_auth_headers(
    customer_id: str,
    access_license: str,
    secret_key: str,
    *,
    method: str = "GET",
    path: str = KEYWORD_TOOL_PATH,
    timestamp_ms: str | None = None,
) -> dict[str, str]:
    """Build the four authentication headers required by the SearchAd API."""
    ts = timestamp_ms or str(int(time.time() * 1000))
    return {
        "X-Timestamp": ts,
        "X-API-KEY": access_license,
        "X-Customer": customer_id,
        "X-Signature": build_signature(ts, method, path, secret_key),
    }


# ---------------------------------------------------------------------------
# Keyword normalisation and parsing
# ---------------------------------------------------------------------------

def normalize_keyword(keyword: str) -> str:
    """Normalise a keyword the way Naver reports it: no whitespace, upper-case Latin."""
    if keyword is None:
        return ""
    text = str(keyword).replace("\u200b", "").replace("\ufeff", "")
    return "".join(text.split()).upper()


def parse_count(raw: Any) -> tuple[int, bool]:
    """Parse a Naver monthly count.

    Returns (value, low_volume). Naver returns the string "< 10" when the
    rolling 30-day count is below 10; that is represented as value 0 with
    low_volume=True so sums stay numeric while the uncertainty is preserved via
    the *Raw output fields and the *LowVolume flags.
    """
    if isinstance(raw, bool):
        return (0, True)
    if isinstance(raw, (int, float)):
        value = int(raw)
        return (value, value < 10)
    if isinstance(raw, str):
        text = raw.strip().replace(" ", "").replace(",", "")
        if not text:
            return (0, True)
        if text.startswith("<"):
            return (0, True)
        try:
            value = int(float(text))
        except ValueError:
            return (0, True)
        return (value, value < 10)
    return (0, True)


def parse_competition(raw: Any) -> tuple[str, int | None]:
    """Map Naver's compIdx (낮음/중간/높음) to an English label and a 1-3 score."""
    if raw is None:
        return ("unknown", None)
    text = str(raw).strip()
    lowered = text.lower()
    mapping = {
        "낮음": ("low", 1),
        "중간": ("medium", 2),
        "높음": ("high", 3),
        "low": ("low", 1),
        "medium": ("medium", 2),
        "high": ("high", 3),
    }
    return mapping.get(text, mapping.get(lowered, ("unknown", None)))


def to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text or text.startswith("<"):
        return default
    try:
        return float(text)
    except ValueError:
        return default


def build_keyword_row(
    item: dict[str, Any],
    *,
    seed_keyword: str,
    is_seed: bool,
    fetched_at: str,
    data_source: str = DATA_SOURCE_LIVE,
    mock: bool = False,
) -> dict[str, Any]:
    """Convert one Naver keywordList item into a flat, CSV-friendly output row."""
    keyword = str(item.get("relKeyword", "")).strip()

    pc_raw = item.get("monthlyPcQcCnt")
    mobile_raw = item.get("monthlyMobileQcCnt")
    pc, pc_low = parse_count(pc_raw)
    mobile, mobile_low = parse_count(mobile_raw)
    total = pc + mobile

    clicks_pc = to_float(item.get("monthlyAvePcClkCnt"))
    clicks_mobile = to_float(item.get("monthlyAveMobileClkCnt"))
    clicks_total = round(clicks_pc + clicks_mobile, 2)

    ctr_pc = to_float(item.get("monthlyAvePcCtr"))
    ctr_mobile = to_float(item.get("monthlyAveMobileCtr"))
    estimated_ctr = round((clicks_total / total) * 100.0, 2) if total > 0 else None

    competition, competition_score = parse_competition(item.get("compIdx"))

    return {
        "keyword": keyword,
        "seedKeyword": seed_keyword,
        "isSeed": bool(is_seed),
        "found": True,
        "monthlySearchesPc": pc,
        "monthlySearchesMobile": mobile,
        "monthlySearchesTotal": total,
        "monthlySearchesPcRaw": None if pc_raw is None else str(pc_raw),
        "monthlySearchesMobileRaw": None if mobile_raw is None else str(mobile_raw),
        "pcLowVolume": pc_low,
        "mobileLowVolume": mobile_low,
        "lowVolume": bool(pc_low or mobile_low),
        "mobileShare": round(mobile / total, 4) if total > 0 else None,
        "avgMonthlyClicksPc": round(clicks_pc, 2),
        "avgMonthlyClicksMobile": round(clicks_mobile, 2),
        "avgMonthlyClicksTotal": clicks_total,
        "ctrPc": round(ctr_pc, 2),
        "ctrMobile": round(ctr_mobile, 2),
        "estimatedCtrPercent": estimated_ctr,
        "competition": competition,
        "competitionRaw": None if item.get("compIdx") is None else str(item.get("compIdx")),
        "competitionScore": competition_score,
        "avgAdsShown": round(to_float(item.get("plAvgDepth")), 2),
        "dataSource": data_source,
        "mock": bool(mock),
        "fetchedAt": fetched_at,
    }


def build_not_found_row(
    *,
    seed_keyword: str,
    normalized_keyword: str,
    fetched_at: str,
    data_source: str = DATA_SOURCE_LIVE,
    mock: bool = False,
    note: str = "Naver returned no keyword data for this seed keyword.",
) -> dict[str, Any]:
    """Row for a seed keyword that Naver's keyword tool did not return."""
    return {
        "keyword": normalized_keyword,
        "seedKeyword": seed_keyword,
        "isSeed": True,
        "found": False,
        "monthlySearchesPc": None,
        "monthlySearchesMobile": None,
        "monthlySearchesTotal": None,
        "monthlySearchesPcRaw": None,
        "monthlySearchesMobileRaw": None,
        "pcLowVolume": None,
        "mobileLowVolume": None,
        "lowVolume": None,
        "mobileShare": None,
        "avgMonthlyClicksPc": None,
        "avgMonthlyClicksMobile": None,
        "avgMonthlyClicksTotal": None,
        "ctrPc": None,
        "ctrMobile": None,
        "estimatedCtrPercent": None,
        "competition": None,
        "competitionRaw": None,
        "competitionScore": None,
        "avgAdsShown": None,
        "dataSource": data_source,
        "mock": bool(mock),
        "fetchedAt": fetched_at,
        "note": note,
    }


# ---------------------------------------------------------------------------
# Options and filtering
# ---------------------------------------------------------------------------

@dataclass
class RunOptions:
    include_related: bool = True
    max_related_per_keyword: int = DEFAULT_MAX_RELATED
    sort_related_by: str = "volume"  # "volume" | "relevance"
    related_must_contain_seed: bool = False
    min_monthly_searches: int = 0
    include_low_volume: bool = True
    request_delay_ms: int = 250
    max_retries: int = 4


def chunked(sequence: Sequence[Any], size: int) -> list[list[Any]]:
    size = max(1, int(size))
    return [list(sequence[i:i + size]) for i in range(0, len(sequence), size)]


def filter_related_items(
    keyword_list: Iterable[dict[str, Any]],
    *,
    seed_normalized: str,
    options: RunOptions,
) -> list[dict[str, Any]]:
    """Filter and sort Naver's keywordList into related-keyword candidates."""
    related: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in keyword_list:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("relKeyword", ""))
        rel_norm = normalize_keyword(rel)
        if not rel_norm or rel_norm == seed_normalized or rel_norm in seen:
            continue
        if options.related_must_contain_seed and seed_normalized not in rel_norm:
            continue
        pc, pc_low = parse_count(item.get("monthlyPcQcCnt"))
        mobile, mobile_low = parse_count(item.get("monthlyMobileQcCnt"))
        total = pc + mobile
        if total < options.min_monthly_searches:
            continue
        if not options.include_low_volume and pc_low and mobile_low:
            continue
        seen.add(rel_norm)
        related.append(item)

    if options.sort_related_by == "volume":
        related.sort(key=lambda it: (-parse_count(it.get("monthlyPcQcCnt"))[0]
                                     - parse_count(it.get("monthlyMobileQcCnt"))[0],
                                     str(it.get("relKeyword", ""))))
    # "relevance" keeps Naver's own order.
    limit = options.max_related_per_keyword
    if limit is not None and limit >= 0:
        related = related[:limit]
    return related


# ---------------------------------------------------------------------------
# Mock data (dry-run mode)
# ---------------------------------------------------------------------------

_MOCK_SUFFIXES = [
    "추천", "가격", "순위", "후기", "할인", "효과", "사용법", "비교", "브랜드", "최저가",
    "세일", "리뷰", "성분", "종류", "추천제품", "쿠폰", "주문", "배송", "이벤트", "인기",
]
_MOCK_OTHER = ["무료배송", "오늘의특가"]


def _mock_item(keyword: str, *, force_low: bool = False) -> dict[str, Any]:
    digest = hashlib.sha256(f"naver-mock:{keyword}".encode("utf-8")).digest()
    a = int.from_bytes(digest[0:4], "big")
    b = int.from_bytes(digest[4:8], "big")
    c = int.from_bytes(digest[8:12], "big")
    d = int.from_bytes(digest[12:16], "big")

    if force_low:
        pc_raw: Any = "< 10"
        mobile_raw: Any = "< 10"
        pc = mobile = 0
    else:
        pc = int((a % 4000) + 10)
        mobile = int((b % 18000) + 50)
        pc_raw = pc
        mobile_raw = mobile

    total = pc + mobile
    pc_ctr = round((c % 1500) / 100.0, 2)
    mobile_ctr = round((d % 1200) / 100.0, 2)
    clicks_pc = round(pc * pc_ctr / 100.0, 1)
    clicks_mobile = round(mobile * mobile_ctr / 100.0, 1)
    competition = ["낮음", "중간", "높음"][(a + b) % 3]
    depth = [0, 3, 8, 10, 15][(c + d) % 5]

    return {
        "relKeyword": keyword,
        "monthlyPcQcCnt": pc_raw,
        "monthlyMobileQcCnt": mobile_raw,
        "monthlyAvePcClkCnt": clicks_pc,
        "monthlyAveMobileClkCnt": clicks_mobile,
        "monthlyAvePcCtr": pc_ctr,
        "monthlyAveMobileCtr": mobile_ctr,
        "plAvgDepth": depth,
        "compIdx": competition,
    }


def mock_keyword_list(seed_keyword: str, *, include_related: bool = True) -> list[dict[str, Any]]:
    """Deterministic stand-in for Naver's keywordList response (mock mode).

    The numbers are synthetic and labelled dataSource="mock" in every output
    row. They exercise the same parsing path as live data, including the
    "< 10" low-volume string.
    """
    seed_norm = normalize_keyword(seed_keyword)
    items: list[dict[str, Any]] = [_mock_item(seed_norm)]
    if include_related:
        for i, suffix in enumerate(_MOCK_SUFFIXES):
            if normalize_keyword(suffix) in seed_norm:
                continue
            kw = normalize_keyword(f"{seed_keyword}{suffix}")
            items.append(_mock_item(kw, force_low=(i in (3, 11))))
        for idx, other in enumerate(_MOCK_OTHER):
            items.append(_mock_item(normalize_keyword(f"{other}{seed_keyword}"), force_low=(idx == 0)))
    return items


# ---------------------------------------------------------------------------
# Naver SearchAd API client
# ---------------------------------------------------------------------------

def describe_http_error(status: int | None, code: Any, message: str | None) -> tuple[str, str]:
    """Return (summary, hint) for a failed Naver SearchAd API call."""
    body = (message or "").strip()
    if status == 400:
        if str(code) == "11001" or "hintKeywords" in body:
            return (
                f"Naver SearchAd API rejected the keywords (HTTP 400, code {code}): {body}",
                "Keywords containing commas or other separators cannot be sent in hintKeywords. "
                "Remove commas from your keyword list and run again.",
            )
        return (
            f"Naver SearchAd API rejected the request (HTTP 400, code {code}): {body}",
            "Check the keyword list. Naver accepts up to 5 keywords per request and no spaces "
            "(this Actor removes spaces automatically).",
        )
    if status in (401, 403):
        return (
            f"Naver SearchAd API rejected the credentials (HTTP {status}, code {code}): {body}",
            "Check the three values from searchad.naver.com → Tools (도구) → API Manager (API 사용 관리): "
            "Customer ID, Access license (X-API-KEY) and Secret key. Also confirm that SearchAd API usage "
            "is activated for the account. Nothing was retried because the request was not authenticated.",
        )
    if status == 429:
        return (
            "Naver SearchAd API rate limit exceeded (HTTP 429) after all retries.",
            "Naver limits calls per CUSTOMER_ID and per IP and does not send Retry-After. Wait a minute, "
            "reduce the number of keywords, or raise 'requestDelayMs' (for example to 1000) and run again.",
        )
    if status is not None and status >= 500:
        return (
            f"Naver SearchAd API server error (HTTP {status}): {body}",
            "This is a temporary Naver-side error. Try again later.",
        )
    return (
        f"Naver SearchAd API request failed (HTTP {status}): {body}",
        "Check your network connection and credentials, then try again.",
    )


class NaverSearchAdClient:
    """Minimal synchronous client for GET /keywordstool."""

    def __init__(
        self,
        customer_id: str,
        access_license: str,
        secret_key: str,
        *,
        timeout: float = 20.0,
        max_retries: int = 4,
        base_backoff: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        opener: Callable[..., Any] = urllib.request.urlopen,
        random_fn: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.time,
        base_url: str = NAVER_API_BASE,
    ):
        self.customer_id = str(customer_id).strip()
        self.access_license = str(access_license).strip()
        self.secret_key = str(secret_key).strip()
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.base_backoff = base_backoff
        self._sleep = sleep
        self._opener = opener
        self._random = random_fn
        self._clock = clock
        self.base_url = base_url.rstrip("/")

    def __repr__(self) -> str:  # never leak secret values in logs
        return f"NaverSearchAdClient(customer_id={self.customer_id!r}, base_url={self.base_url!r})"

    def build_url(self, hint_keywords: Sequence[str], show_detail: bool = True) -> str:
        query = urllib.parse.urlencode(
            {"hintKeywords": ",".join(hint_keywords), "showDetail": "1" if show_detail else "0"}
        )
        return f"{self.base_url}{KEYWORD_TOOL_PATH}?{query}"

    def build_headers(self, timestamp_ms: str) -> dict[str, str]:
        return build_auth_headers(
            self.customer_id,
            self.access_license,
            self.secret_key,
            method="GET",
            path=KEYWORD_TOOL_PATH,
            timestamp_ms=timestamp_ms,
        )

    @staticmethod
    def _read_error_body(error: urllib.error.HTTPError) -> tuple[Any, str]:
        try:
            raw = error.read()
        except Exception:  # pragma: no cover - defensive
            return None, ""
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        code: Any = None
        message = text
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                code = parsed.get("code")
                message = str(parsed.get("message") or parsed.get("error") or text)
        except Exception:
            pass
        return code, message.strip()

    def fetch_keyword_tool(self, hint_keywords: Sequence[str], *, show_detail: bool = True) -> list[dict[str, Any]]:
        """Call GET /keywordstool and return the keywordList array.

        Retries HTTP 429, 5xx and network errors with exponential backoff and
        jitter. Authentication (401/403) and bad-request (400) errors are not
        retried.
        """
        hints = [h for h in hint_keywords if h]
        if not hints:
            raise InputError("No hint keywords supplied to the Naver API call.")
        if len(hints) > MAX_HINTS_PER_REQUEST:
            raise InputError(
                f"Naver keywordstool accepts at most {MAX_HINTS_PER_REQUEST} hintKeywords per request "
                f"(got {len(hints)})."
            )

        url = self.build_url(hints, show_detail=show_detail)
        attempt = 0
        last_error: NaverApiError | None = None
        while attempt <= self.max_retries:
            ts = str(int(self._clock() * 1000))
            headers = self.build_headers(ts)
            request = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with self._opener(request, timeout=self.timeout) as response:
                    body = response.read()
                payload = json.loads(body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else body)
                if not isinstance(payload, dict) or "keywordList" not in payload:
                    raise NaverApiError(
                        "Naver SearchAd API returned an unexpected response without a keywordList field.",
                        status=200,
                        hint="Try again. If it keeps happening, Naver may have changed the API response format.",
                    )
                keyword_list = payload.get("keywordList") or []
                return [item for item in keyword_list if isinstance(item, dict)]
            except urllib.error.HTTPError as error:
                code, message = self._read_error_body(error)
                status = error.code
                retryable = status == 429 or status >= 500
                summary, hint = describe_http_error(status, code, message)
                last_error = NaverApiError(summary, status=status, code=code, hint=hint)
                if retryable and attempt < self.max_retries:
                    delay = self._retry_delay(attempt, error.headers.get("Retry-After") if error.headers else None)
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise last_error from None
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                last_error = NaverApiError(
                    f"Could not reach the Naver SearchAd API: {getattr(error, 'reason', error)}",
                    status=None,
                    hint="Check the Actor's network access and try again.",
                )
                if attempt < self.max_retries:
                    self._sleep(self._retry_delay(attempt, None))
                    attempt += 1
                    continue
                raise last_error from None
            except json.JSONDecodeError:
                last_error = NaverApiError(
                    "Naver SearchAd API returned a non-JSON response.",
                    status=200,
                    hint="Try again later. The Naver API may be under maintenance.",
                )
                if attempt < self.max_retries:
                    self._sleep(self._retry_delay(attempt, None))
                    attempt += 1
                    continue
                raise last_error from None
        raise last_error or NaverApiError("Naver SearchAd API request failed.")

    def _retry_delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                seconds = float(retry_after)
                if seconds > 0:
                    return min(seconds, 60.0)
            except (TypeError, ValueError):
                pass
        return float(self.base_backoff * (2 ** attempt) + self._random() * 0.5)


# ---------------------------------------------------------------------------
# Collection orchestration
# ---------------------------------------------------------------------------

FetchFn = Callable[[list[str]], list[dict[str, Any]]]


def normalise_seeds(raw_keywords: Sequence[str]) -> list[tuple[str, str]]:
    """Return [(seed_keyword_as_entered, normalized)] with duplicates removed."""
    seeds: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in raw_keywords:
        text = str(raw).strip()
        if not text:
            continue
        normalized = normalize_keyword(text)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        seeds.append((text, normalized))
    return seeds


def collect_keyword_rows(
    seeds: Sequence[tuple[str, str]],
    options: RunOptions,
    *,
    fetch_fn: FetchFn,
    fetched_at: str | None = None,
    data_source: str = DATA_SOURCE_LIVE,
    mock: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch Naver data for seeds and build flat output rows.

    Request layout:
      * include_related=True  -> one Naver request per seed so that related
        keywords can be attributed to the exact seed (Naver returns a single
        combined list when several hints are sent).
      * include_related=False -> up to 5 seeds per Naver request, cutting the
        number of API calls by 5x.
    """
    fetched_at = fetched_at or utc_now_iso()
    rows: list[dict[str, Any]] = []
    api_calls = 0
    seeds_found = 0
    seeds_not_found = 0
    related_count = 0

    if options.include_related:
        groups = [[seed] for seed in seeds]
    else:
        groups = chunked(list(seeds), MAX_HINTS_PER_REQUEST)

    for group in groups:
        hints = [normalized for _, normalized in group]
        keyword_list = fetch_fn(hints)
        api_calls += 1
        index: dict[str, dict[str, Any]] = {}
        for item in keyword_list:
            rel_norm = normalize_keyword(str(item.get("relKeyword", "")))
            if rel_norm and rel_norm not in index:
                index[rel_norm] = item

        for seed_text, seed_norm in group:
            seed_item = index.get(seed_norm)
            if seed_item is None:
                seeds_not_found += 1
                rows.append(
                    build_not_found_row(
                        seed_keyword=seed_text,
                        normalized_keyword=seed_norm,
                        fetched_at=fetched_at,
                        data_source=data_source,
                        mock=mock,
                    )
                )
            else:
                seeds_found += 1
                rows.append(
                    build_keyword_row(
                        seed_item,
                        seed_keyword=seed_text,
                        is_seed=True,
                        fetched_at=fetched_at,
                        data_source=data_source,
                        mock=mock,
                    )
                )
            if options.include_related:
                related_items = filter_related_items(
                    keyword_list, seed_normalized=seed_norm, options=options
                )
                for item in related_items:
                    rows.append(
                        build_keyword_row(
                            item,
                            seed_keyword=seed_text,
                            is_seed=False,
                            fetched_at=fetched_at,
                            data_source=data_source,
                            mock=mock,
                        )
                    )
                    related_count += 1

    stats = {
        "seedsRequested": len(seeds),
        "seedsFound": seeds_found,
        "seedsNotFound": seeds_not_found,
        "relatedRows": related_count,
        "totalRows": len(rows),
        "apiCalls": api_calls,
    }
    return rows, stats


# ---------------------------------------------------------------------------
# Run summary
# ---------------------------------------------------------------------------

def summarize_rows(
    rows: Sequence[dict[str, Any]],
    *,
    stats: dict[str, Any],
    mode: str,
    started_at: str,
    finished_at: str,
    options: RunOptions,
    top_n: int = 10,
) -> dict[str, Any]:
    """Aggregate run-level totals and highlights (stored in SUMMARY)."""
    found = [r for r in rows if r.get("found")]
    seed_rows = [r for r in found if r.get("isSeed")]
    related_rows = [r for r in found if not r.get("isSeed")]

    competition_counts = {"low": 0, "medium": 0, "high": 0, "unknown": 0}
    for row in found:
        comp = row.get("competition") or "unknown"
        competition_counts[comp] = competition_counts.get(comp, 0) + 1

    total_pc = sum(int(r.get("monthlySearchesPc") or 0) for r in found)
    total_mobile = sum(int(r.get("monthlySearchesMobile") or 0) for r in found)
    total_searches = total_pc + total_mobile
    total_clicks_pc = round(sum(float(r.get("avgMonthlyClicksPc") or 0.0) for r in found), 2)
    total_clicks_mobile = round(sum(float(r.get("avgMonthlyClicksMobile") or 0.0) for r in found), 2)
    total_clicks = round(total_clicks_pc + total_clicks_mobile, 2)
    overall_ctr = round((total_clicks / total_searches) * 100.0, 2) if total_searches > 0 else None

    top_seeds = sorted(
        [r for r in seed_rows if r.get("monthlySearchesTotal") is not None],
        key=lambda r: -int(r.get("monthlySearchesTotal") or 0),
    )[:top_n]

    top_keywords = sorted(
        [r for r in found if r.get("monthlySearchesTotal") is not None],
        key=lambda r: -int(r.get("monthlySearchesTotal") or 0),
    )[:top_n]

    return {
        "mode": mode,
        "dataSource": DATA_SOURCE_MOCK if mode == "mock" else DATA_SOURCE_LIVE,
        "mock": mode == "mock",
        "startedAt": started_at,
        "finishedAt": finished_at,
        "options": {
            "includeRelated": options.include_related,
            "maxRelatedPerKeyword": options.max_related_per_keyword,
            "sortRelatedBy": options.sort_related_by,
            "relatedMustContainSeed": options.related_must_contain_seed,
            "minMonthlySearches": options.min_monthly_searches,
            "includeLowVolume": options.include_low_volume,
            "requestDelayMs": options.request_delay_ms,
            "maxRetries": options.max_retries,
        },
        "stats": {
            "seedsRequested": stats.get("seedsRequested", 0),
            "seedsFound": stats.get("seedsFound", 0),
            "seedsNotFound": stats.get("seedsNotFound", 0),
            "seedRows": len(seed_rows),
            "relatedRows": len(related_rows),
            "foundRows": len(found),
            "notFoundRows": len(rows) - len(found),
            "totalRows": len(rows),
            "apiCalls": stats.get("apiCalls", 0),
        },
        "totals": {
            "monthlySearchesPc": total_pc,
            "monthlySearchesMobile": total_mobile,
            "monthlySearchesTotal": total_searches,
            "avgMonthlyClicksPc": total_clicks_pc,
            "avgMonthlyClicksMobile": total_clicks_mobile,
            "avgMonthlyClicksTotal": total_clicks,
            "estimatedCtrPercent": overall_ctr,
            "mobileShare": round(total_mobile / total_searches, 4) if total_searches > 0 else None,
        },
        "competitionCounts": competition_counts,
        "topSeedsBySearches": [
            {
                "keyword": r.get("keyword"),
                "seedKeyword": r.get("seedKeyword"),
                "monthlySearchesTotal": r.get("monthlySearchesTotal"),
                "competition": r.get("competition"),
            }
            for r in top_seeds
        ],
        "topKeywordsBySearches": [
            {
                "keyword": r.get("keyword"),
                "seedKeyword": r.get("seedKeyword"),
                "isSeed": r.get("isSeed"),
                "monthlySearchesTotal": r.get("monthlySearchesTotal"),
                "competition": r.get("competition"),
            }
            for r in top_keywords
        ],
        "notes": (
            "MOCK MODE: numbers are synthetic sample data, not Naver data."
            if mode == "mock"
            else "Monthly search counts are Naver's rolling 30-day sums. '< 10' values are counted as 0 "
                 "and flagged with *LowVolume. Competition is Naver's PC ad competition index (compIdx)."
        ),
    }


# ---------------------------------------------------------------------------
# Input parsing and validation
# ---------------------------------------------------------------------------

def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _as_int(value: Any, default: int, *, name: str, minimum: int, maximum: int) -> int:
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise InputError(f"'{name}' must be an integer (got {value!r}).") from None
    if number < minimum or number > maximum:
        raise InputError(f"'{name}' must be between {minimum} and {maximum} (got {number}).")
    return number


def parse_keywords(raw: Any) -> list[str]:
    """Accept an array of strings (or one newline/comma separated string)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        candidates = raw.replace("\r", "\n").split("\n")
    elif isinstance(raw, (list, tuple)):
        candidates = []
        for entry in raw:
            if entry is None:
                continue
            text = str(entry)
            if "\n" in text or "\r" in text:
                candidates.extend(text.replace("\r", "\n").split("\n"))
            else:
                candidates.append(text)
    else:
        raise InputError("'keywords' must be an array of keyword strings (one keyword per line).")

    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        text = str(candidate).strip()
        if not text:
            continue
        if "," in text:
            raise InputError(
                f"Keyword {text!r} contains a comma. Naver's hintKeywords parameter is comma-separated, "
                "so put each keyword on its own line and remove commas."
            )
        normalized = normalize_keyword(text)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(text)
    return result


def parse_input(
    actor_input: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
) -> tuple[str, list[str], RunOptions, dict[str, str]]:
    """Validate Actor input and return (mode, keywords, options, credentials)."""
    import os

    env = env if env is not None else dict(os.environ)
    if not isinstance(actor_input, dict):
        raise InputError("Actor input must be a JSON object.")

    mode = str(actor_input.get("mode") or "live").strip().lower()
    if mode not in ("live", "mock"):
        raise InputError("'mode' must be either 'live' or 'mock'.")

    keywords = parse_keywords(actor_input.get("keywords"))
    if mode == "live" and not keywords:
        raise InputError(
            "No keywords provided. Enter at least one seed keyword in 'keywords' (one per line), "
            "or set 'mode' to 'mock' to try the Actor with bundled sample data and no API key."
        )
    if len(keywords) > MAX_KEYWORDS:
        raise InputError(f"Too many keywords ({len(keywords)}). The maximum is {MAX_KEYWORDS} per run.")

    sort_by = str(actor_input.get("sortRelatedBy") or "volume").strip().lower()
    if sort_by not in ("volume", "relevance"):
        raise InputError("'sortRelatedBy' must be 'volume' or 'relevance'.")

    options = RunOptions(
        include_related=_as_bool(actor_input.get("includeRelated"), True),
        max_related_per_keyword=_as_int(
            actor_input.get("maxRelatedPerKeyword"), DEFAULT_MAX_RELATED,
            name="maxRelatedPerKeyword", minimum=0, maximum=MAX_RELATED_PER_KEYWORD,
        ),
        sort_related_by=sort_by,
        related_must_contain_seed=_as_bool(actor_input.get("relatedMustContainSeed"), False),
        min_monthly_searches=_as_int(
            actor_input.get("minMonthlySearches"), 0,
            name="minMonthlySearches", minimum=0, maximum=10_000_000,
        ),
        include_low_volume=_as_bool(actor_input.get("includeLowVolume"), True),
        request_delay_ms=_as_int(
            actor_input.get("requestDelayMs"), 250,
            name="requestDelayMs", minimum=0, maximum=10_000,
        ),
        max_retries=_as_int(
            actor_input.get("maxRetries"), 4,
            name="maxRetries", minimum=0, maximum=8,
        ),
    )

    credentials = {
        "customer_id": str(
            actor_input.get("naverCustomerId") or env.get("NAVER_AD_CUSTOMER_ID") or ""
        ).strip(),
        "access_license": str(
            actor_input.get("naverAccessLicense") or env.get("NAVER_AD_ACCESS_LICENSE") or ""
        ).strip(),
        "secret_key": str(
            actor_input.get("naverSecretKey") or env.get("NAVER_AD_SECRET_KEY") or ""
        ).strip(),
    }

    if mode == "live":
        missing = []
        if not credentials["customer_id"]:
            missing.append("Customer ID (naverCustomerId)")
        if not credentials["access_license"]:
            missing.append("Access license (naverAccessLicense)")
        if not credentials["secret_key"]:
            missing.append("Secret key (naverSecretKey)")
        if missing:
            raise InputError(
                "Naver SearchAd API credentials are missing: " + ", ".join(missing) + ". "
                "Open searchad.naver.com → Tools (도구) → API Manager (API 사용 관리), create an API license, "
                "and paste the Customer ID, Access license and Secret key into the Actor input "
                "(or set NAVER_AD_CUSTOMER_ID, NAVER_AD_ACCESS_LICENSE, NAVER_AD_SECRET_KEY environment variables "
                "for your own runs). To try the Actor without credentials, set 'mode' to 'mock'. "
                "Use the data only for managing your own or a delegated advertiser's Naver search ads."
            )

    return mode, keywords, options, credentials
