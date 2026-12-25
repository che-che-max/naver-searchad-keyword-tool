# Naver SearchAd Keyword Tool (네이버 검색광고 키워드)

Get **monthly Naver search volume (PC and mobile), ad competition, average monthly clicks, CTR and related keyword suggestions** for up to 1,000 Korean seed keywords, using Naver's official SearchAd keyword tool API (`GET /keywordstool`).

**Bring your own Naver SearchAd API key (BYOK).** No built-in operator key is used, so your SearchAd data stays on your own account. A free **mock / dry-run mode** lets you test the Actor without any Naver account.

> This is an independent tool and is not affiliated with, endorsed by, or sponsored by Naver Corporation.

---

## ⚠️ Please read first: allowed use of Naver SearchAd data

Naver's **Search Ad API Terms of Service (effective 2026-11-04)** limit how `/keywordstool` data may be used. Naver's official API team confirmed the following in public answers (naver/searchad-apidoc GitHub issues #1532, #1550, #1552, #1558, #1560, Nov–Dec 2026):

- API data may be used **only for managing search ads of your own advertiser account or an advertiser account you are authorized to manage** (Art. 2(15), 7(4), 9(4)).
- It may **not** be used for market research, product selection/sourcing, product-name or tag optimization, blog/SEO content planning, or industry/brand statistics — even internally or free of charge.
- It may **not** be provided, published or leaked to any third party, including external AI services (Art. 9(9)).
- Access licenses and secret keys must not be shared with third parties (Art. 5).
- Do not scrape the keyword tool web page; use the API only (Art. 7(6)).
- Rate limits apply per CUSTOMER_ID and per source IP; HTTP 429 is returned without `Retry-After` (Art. 10(6)). `hintKeywords` accepts at most **5** keywords per request.

**Use this Actor to pick and review keywords for your own Naver search ads (or delegated advertiser accounts).** If you need search demand for market research, product sourcing, SEO content or resale, Naver's SearchAd API is not the permitted source; use a licensed keyword data provider instead.

The Naver credentials you enter are marked as **secret inputs** (`isSecret: true`), are decrypted only inside your Actor run, are used only to sign the request for that run, and are never logged or written to the output. Nothing is sent anywhere except `https://api.searchad.naver.com`.

---

## What you get

- **Search volume**: monthly PC and mobile searches per keyword, plus the combined total
- **Low-volume handling**: Naver returns `"< 10"` for counts below 10; these are counted as 0 for math but preserved in `*Raw` fields and `pcLowVolume` / `mobileLowVolume` flags (so you never mistake "<10" for a real zero)
- **Ad metrics**: advertiser competition (`compIdx` → `low`/`medium`/`high` + 1–3 score), average monthly ad clicks (PC / mobile / total), Naver CTR (PC / mobile) and a weighted `estimatedCtrPercent`
- **Related keywords**: Naver's own suggestions per seed, with volume-sort or relevance-sort, long-tail filter (`relatedMustContainSeed`), minimum-volume filter, limits and dedupe
- **Bulk seeds**: up to 1,000 seed keywords per run
  - `includeRelated: false` → **5 seeds per Naver request** (max allowed), 5× fewer API calls
  - `includeRelated: true` → one request per seed so related keywords are attributed to the right seed
- **CSV / JSON / Excel friendly**: one flat row per keyword, stable English field names, no nested objects
- **Run summary** in the default key-value store under `SUMMARY`: totals, competition breakdown, top keywords by searches, API call count
- **Mock / dry-run mode**: deterministic sample data with no API key and no network call — every row is labeled `dataSource: "mock"` and `mock: true`
- **Clear error messages**: missing credentials tells you exactly which of the three values is missing and where to find it; 403 is never retried and explains what to check; 429 retries with exponential backoff + jitter and suggests raising `requestDelayMs`
- **Rate-limit friendly**: configurable delay between requests, capped exponential backoff, `hintKeywords` chunking

---

## Quick start

**First time here?** Run with `"mode": "mock"` — it needs no Naver account and shows the input form, output columns and `SUMMARY` record. When you are ready for real data, switch `"mode"` to `"live"` and paste your three Naver SearchAd API values in section 2 of the form (see step 2 below).

### 1) Try it without a Naver account (mock / dry-run)

```json
{
  "keywords": ["선크림", "캠핑의자", "여행용 캐리어"],
  "mode": "mock",
  "includeRelated": true,
  "maxRelatedPerKeyword": 10,
  "sortRelatedBy": "volume"
}
```

Every row in this mode is **synthetic sample data** (see the `mock: true` and `dataSource: "mock"` fields). Use it to check the input form, output columns and your downstream spreadsheet / API integration.

### 2) Live mode — get your own Naver SearchAd API license

1. Sign in at **https://searchad.naver.com** (Naver Search Ad advertiser center).
2. Open **도구 → API 사용 관리** (Tools → API Manager) and **create an API license** (API 라이선스 발급). API usage is free (Art. 14).
3. Copy the three values into the Actor input:
   - **Customer ID** → `naverCustomerId` (`X-Customer`)
   - **액세스 라이선스 / Access license** → `naverAccessLicense` (`X-API-KEY`)
   - **비밀 키 / Secret key** → `naverSecretKey` (used for `X-Signature`)
4. Enter your keywords, one per line, and start the run.

Request signing (implemented in `src/core.py`):

```
message   = "<X-Timestamp milliseconds>.GET./keywordstool"
X-Signature = base64(HMAC-SHA256(secretKey, message))
Headers   = X-Timestamp, X-API-KEY (access license), X-Customer (customer ID), X-Signature
```

The query string is **not** part of the signature. Keywords are sent with whitespace removed (Naver rejects spaces in `hintKeywords` with HTTP 400) and Latin letters upper-cased.

> You can also provide `NAVER_AD_CUSTOMER_ID`, `NAVER_AD_ACCESS_LICENSE`, `NAVER_AD_SECRET_KEY` as environment variables for your own scheduled runs. Input fields take precedence. Do not put an operator's key on a shared public Actor for other people's use — see the terms note above.

---

## Input

| Field | Type | Default | Description |
|---|---|---|---|
| `keywords` | string[] (stringList) | – | Seed keywords, one per line, up to **1,000**. Required in `live` mode. Whitespace is removed and duplicates merged. Commas are rejected (Naver uses commas as its separator). |
| `mode` | `"live"` \| `"mock"` | `"live"` | `mock` uses deterministic synthetic data; no key, no network call. |
| `includeRelated` | boolean | `true` | Include Naver's related keyword suggestions. `true` → 1 request per seed; `false` → up to 5 seeds per request. |
| `maxRelatedPerKeyword` | integer 0–500 | `20` | Related rows kept per seed after filtering and sorting. `0` keeps none. |
| `sortRelatedBy` | `"volume"` \| `"relevance"` | `"volume"` | Sort related keywords before limiting. |
| `relatedMustContainSeed` | boolean | `false` | Keep only long-tail variants containing the seed (spaces removed). |
| `minMonthlySearches` | integer ≥ 0 | `0` | Drop related keywords below this combined PC+mobile volume. Seeds are always returned. |
| `includeLowVolume` | boolean | `true` | When `false`, drop related keywords whose PC **and** mobile are both `"< 10"`. |
| `naverCustomerId` | string | – | Naver SearchAd `CUSTOMER_ID` (live mode). |
| `naverAccessLicense` | string (**secret**) | – | Access license, `X-API-KEY` (live mode). Encrypted secret input. |
| `naverSecretKey` | string (**secret**) | – | Secret key for `X-Signature` (live mode). Encrypted secret input. |
| `requestDelayMs` | integer 0–10000 | `250` | Pause between consecutive Naver requests (raise to ~1000 if you hit 429s). |
| `maxRetries` | integer 0–8 | `4` | Retries with exponential backoff + jitter on 429 / 5xx / network errors. 400 and 401/403 are never retried. |

## Output (dataset)

One row per keyword. Rows are ordered: seed row, then its related rows (volume-sorted when enabled), next seed, and so on.

| Field | Description |
|---|---|
| `keyword` | Keyword as Naver reports it: no spaces, Latin upper-cased |
| `seedKeyword` | Input seed keyword this row belongs to (as you entered it) |
| `isSeed` | `true` for your seeds, `false` for related suggestions |
| `found` | `false` if Naver returned no data for a seed (no counts; not billed) |
| `monthlySearchesPc` / `monthlySearchesMobile` | Monthly searches per device (`< 10` counted as 0, see flags) |
| `monthlySearchesTotal` | PC + mobile |
| `monthlySearchesPcRaw` / `monthlySearchesMobileRaw` | Raw Naver values, e.g. `"8130"` or `"< 10"` |
| `pcLowVolume` / `mobileLowVolume` / `lowVolume` | `true` when that device (or either device) is below 10 |
| `mobileShare` | Mobile share 0–1 (`null` when total is 0) |
| `avgMonthlyClicksPc` / `avgMonthlyClicksMobile` / `avgMonthlyClicksTotal` | Average monthly ad clicks |
| `ctrPc` / `ctrMobile` | Naver CTR in percent |
| `estimatedCtrPercent` | Weighted CTR = `avgMonthlyClicksTotal / monthlySearchesTotal × 100` |
| `competition` | `low` / `medium` / `high` / `unknown` (from `compIdx`, PC ad competition) |
| `competitionRaw` | Raw `compIdx` (낮음 / 중간 / 높음) |
| `competitionScore` | `low=1`, `medium=2`, `high=3` |
| `avgAdsShown` | Naver `plAvgDepth` (average ads shown on the PC results page) |
| `dataSource` | `naver-searchad-keywordstool` or `mock` |
| `mock` | `true` for synthetic mock rows |
| `fetchedAt` | UTC timestamp of the fetch |
| `note` | Present on not-found seed rows |

Example row (live data shape):

```json
{
  "keyword": "선크림",
  "seedKeyword": "선크림",
  "isSeed": true,
  "found": true,
  "monthlySearchesPc": 8130,
  "monthlySearchesMobile": 16000,
  "monthlySearchesTotal": 24130,
  "monthlySearchesPcRaw": "8130",
  "monthlySearchesMobileRaw": "16000",
  "pcLowVolume": false,
  "mobileLowVolume": false,
  "lowVolume": false,
  "mobileShare": 0.6631,
  "avgMonthlyClicksPc": 16.8,
  "avgMonthlyClicksMobile": 122.3,
  "avgMonthlyClicksTotal": 139.1,
  "ctrPc": 0.21,
  "ctrMobile": 0.76,
  "estimatedCtrPercent": 0.58,
  "competition": "medium",
  "competitionRaw": "중간",
  "competitionScore": 2,
  "avgAdsShown": 8.0,
  "dataSource": "naver-searchad-keywordstool",
  "mock": false,
  "fetchedAt": "2026-12-24T14:00:00.000Z"
}
```

### Run summary (key-value store `SUMMARY`)

`stats` (seeds requested/found/not found, seed/related/found/not-found/total rows, API calls), `totals` (monthly searches PC/mobile/total, average clicks PC/mobile/total, estimated CTR, mobile share), `competitionCounts`, `topSeedsBySearches`, `topKeywordsBySearches`, the applied options, and `billing` (`enabled`, `billedEvents`, `limitReached`).

---

## Pricing / monetization

The Actor is designed for Apify's **pay-per-event** model (events defined in `.actor/pay_per_event.json`):

| Event | Price | Charged when |
|---|---|---|
| `keyword-result` | **$0.002** per event | One **found** keyword row is produced in `live` mode |

- Mock mode, not-found seeds and errors are **not** charged.
- Users can set a maximum cost per run in Apify run options; the Actor stops charging cleanly when the limit is reached.
- You still pay standard Apify platform usage for the run (this Actor needs only 256 MB and finishes in seconds).

---

## Troubleshooting

| Symptom | Meaning / fix |
|---|---|
| `Naver SearchAd API credentials are missing: …` | Live mode needs all three values. Get them at searchad.naver.com → Tools (도구) → API Manager (API 사용 관리), or run with `mode: "mock"`. |
| `HTTP 403 … rejected the credentials` | Wrong Customer ID / access license / secret key, or SearchAd API usage is not activated for the account. Not retried. |
| `HTTP 429 … rate limit exceeded after all retries` | Naver's per-account / per-IP limit. Raise `requestDelayMs` (e.g. 1000), submit fewer keywords, or wait a minute and retry. |
| `HTTP 400` with `hintKeywords` | You sent a comma in a keyword. Put one keyword per line; spaces are removed automatically. |
| A seed is `found: false` | Naver's keyword tool had no entry for it. Try the more common spelling; not-found seeds are free. |
| All seeds `found: false` | Check spelling; very rare terms may not exist in Naver's keyword tool. |

---

## Local development

```bash
pip install -r requirements.txt          # apify SDK 4.x (only needed to run the Actor)
python -m unittest discover -s tests -v  # 43 unit / pipeline tests, stdlib-only for core

# Local mock run using the Apify SDK's local storage
mkdir -p storage/key_value_stores/default
cp tests/mock_input.json storage/key_value_stores/default/INPUT.json
APIFY_LOCAL_STORAGE_DIR=./storage python -m src.main
# -> dataset rows in storage/datasets/default/, summary in storage/key_value_stores/default/SUMMARY
```

Source layout:

```
.actor/actor.json           actor definition
.actor/input_schema.json    input UI + validation (credentials marked isSecret)
.actor/output_schema.json   output links (dataset results + SUMMARY record)
.actor/dataset_schema.json  dataset fields + table views
.actor/pay_per_event.json   pay-per-event pricing definition
Dockerfile                  apify/actor-python:3.12
requirements.txt            apify >= 4.4, < 5
src/core.py                 signing, API client, parsing, filtering, mock data, summary (stdlib only)
src/main.py                 Apify Actor entry point + pipeline
tests/                      unit tests, pipeline tests, mock input
```

Set `ACTOR_TEST_PAY_PER_EVENT=true` with the Apify SDK locally to see charge calls logged without billing.

---

## Limitations

- `monthlyPcQcCnt` / `monthlyMobileQcCnt` are Naver's **rolling last-30-day sums**, not calendar-month totals, and cannot be requested for a past period. Values below 10 are only disclosed as `"< 10"`.
- Competition (`compIdx`) is **PC ad competition**, not blog/content competition. `plAvgDepth` is the average number of ads on PC.
- **CPC bid estimates are not included.** Naver's bid estimate endpoint (`/estimate/average-position-bid`) requires separate API permissions and is outside this Actor's scope.
- Naver does not publish rate limits; they can change without notice. The Actor handles 429 with capped exponential backoff + jitter and a configurable delay.
- Mock mode data is synthetic and must never be presented as real search volume.
- Not affiliated with Naver Corporation. Data accuracy is Naver's responsibility; use per the SearchAd API Terms.

---

## 한국어 핵심 안내

**무엇을 하나요**: 네이버 검색광고 공식 키워드도구 API(`GET /keywordstool`)로 최대 1,000개 시드 키워드의 **월간 PC/모바일 검색수, 광고 경쟁도, 평균 클릭수, CTR, 연관 키워드**를 한 번에 조회해 평탄한 표(JSON/CSV/Excel)로 돌려줍니다.

**꼭 지켜야 할 약관 (2026-11-04 시행 네이버애즈 검색광고 API 이용약관)** — 네이버 검색광고 API 공식 답변 기준:
- `/keywordstool` 데이터는 **본인 또는 권한을 위탁받은 광고주의 검색광고를 관리하는 목적**으로만 쓸 수 있습니다.
- 상품 선정·시장조사·상품명/태그 최적화·블로그/SEO 콘텐츠 기획·통계 제공(무료·유료 불문, 가공해도 동일)에는 쓸 수 없습니다.
- API 데이터를 제3자(외부 AI 서비스 포함)에게 제공할 수 없습니다.
- 액세스 라이선스·비밀 키는 제3자에게 전달하면 안 됩니다. → **이 액터는 운영자 내장 키 없이 BYOK(사용자 본인 키) 방식만 사용합니다.**

**키 발급 (무료)**:
1. https://searchad.naver.com 로그인 → **도구 → API 사용 관리** → API 라이선스 발급
2. 세 값을 입력란에 붙여넣기: `naverCustomerId`(고객 ID), `naverAccessLicense`(액세스 라이선스), `naverSecretKey`(비밀 키)
   - 액세스 라이선스와 비밀 키는 `isSecret` 암호화 입력란으로 저장되고 로그·출력에 절대 남지 않습니다.

**먼저 무료로 테스트**: `mode`를 `mock`으로 두면 네이버 계정·키 없이도 합성 샘플 데이터로 실행됩니다. 모든 행에 `dataSource: "mock"`, `mock: true`가 찍힙니다. 절대 실제 검색량으로 오인하지 마세요.

**입력 요약**:

| 입력 | 기본값 | 설명 |
|---|---|---|
| `keywords` | – | 시드 키워드, 줄바꿈으로 구분, 최대 1,000개 (live 모드 필수) |
| `mode` | `live` | `live` = 네이버 API 호출(본인 키 필요) / `mock` = 합성 샘플 |
| `includeRelated` | `true` | 연관 키워드 포함. `false`면 5개 시드를 한 요청에 묶어 API 호출 5배 절약 |
| `maxRelatedPerKeyword` | `20` | 시드당 연관 키워드 최대 행 수 (0~500) |
| `sortRelatedBy` | `volume` | `volume`(검색량순) 또는 `relevance`(네이버 관련도순) |
| `relatedMustContainSeed` | `false` | 시드를 포함한 롱테일 변형만 남김 |
| `minMonthlySearches` | `0` | PC+모바일 합계 최소 검색수 |
| `includeLowVolume` | `true` | 끄면 PC·모바일 모두 "<10"인 관련 키워드 제외 |
| `requestDelayMs` | `250` | 요청 간 대기(ms). 429 발생 시 1000 등으로 올리기 |
| `maxRetries` | `4` | 429/5xx/네트워크 오류 재시도 횟수(지수 백오프+지터) |

**출력 필드 핵심**: `keyword`, `seedKeyword`, `isSeed`, `found`, `monthlySearchesPc/Mobile/Total`, `monthlySearchesPcRaw/MobileRaw`(원문 "< 10" 보존), `pcLowVolume/mobileLowVolume/lowVolume`, `mobileShare`, `avgMonthlyClicksPc/Mobile/Total`, `ctrPc/ctrMobile`, `estimatedCtrPercent`, `competition`(low/medium/high), `competitionRaw`, `competitionScore`(1~3), `avgAdsShown`, `dataSource`, `mock`, `fetchedAt`.

**참고**:
- 네이버 월간 검색수는 **조회 시점 기준 최근 30일 합계**이며, 10 미만은 `"< 10"`으로만 옵니다(합계 계산 시 0으로 처리하되 플래그·원문 보존).
- `hintKeywords`는 한 요청에 최대 5개, 공백이 있으면 400 오류 → 액터가 공백을 제거해 전송합니다.
- 경쟁도(`compIdx`)는 **PC 광고 경쟁도**이며 블로그/콘텐츠 경쟁도가 아닙니다.
- CPC 입찰가 추정(`/estimate/average-position-bid`)은 별도 API 권한이 필요해 이 액터에는 넣지 않았습니다.
- 요금(페이퍼 이벤트): live 모드에서 **찾은 키워드 행 1건당 $0.002**. mock 모드·미검색 시드·오류는 무료. 실행 옵션에서 최대 비용 상한을 설정할 수 있습니다.
- 네이버 공식 제품이 아닌 독립 도구입니다.
