"""Apify Actor entry point for the Naver SearchAd Keyword Tool.

Run locally (with the Apify SDK installed and a local storage directory):
    APIFY_LOCAL_STORAGE_DIR=./storage python -m src.main
Run the unit tests:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Awaitable, Callable, Sequence

from apify import Actor

from .core import (
    DATA_SOURCE_LIVE,
    DATA_SOURCE_MOCK,
    InputError,
    NaverApiError,
    NaverSearchAdClient,
    RunOptions,
    collect_keyword_rows,
    mock_keyword_list,
    normalise_seeds,
    parse_input,
    summarize_rows,
    utc_now_iso,
)

PushRowsFn = Callable[[Sequence[dict[str, Any]]], Awaitable[None]]
SetSummaryFn = Callable[[dict[str, Any]], Awaitable[None]]
ChargeFn = Callable[[dict[str, Any]], Awaitable[bool]]
LogFn = Callable[[str], None]
FetchFn = Callable[[list[str]], list[dict[str, Any]]]

PUSH_CHUNK_SIZE = 500


def _log_noop(message: str) -> None:  # pragma: no cover - default logger for tests
    return None


async def process(
    input_data: dict[str, Any],
    *,
    push_rows: PushRowsFn,
    set_summary: SetSummaryFn,
    charge_found_row: ChargeFn | None = None,
    log: LogFn | None = None,
    fetch_fn: FetchFn | None = None,
    env: dict[str, str] | None = None,
    charging_configured: bool | None = None,
) -> dict[str, Any]:
    """Run the full pipeline for one Actor run and return the summary.

    The Apify-specific pieces are injected as callbacks so the pipeline can be
    tested without the SDK or the network.
    """
    log = log or _log_noop
    env = env if env is not None else dict(os.environ)
    started_at = utc_now_iso()

    mode, keywords, options, credentials = parse_input(input_data, env=env)
    seeds = normalise_seeds(keywords)
    if not seeds:
        raise InputError("No usable keywords were found after removing blanks and duplicates.")

    if fetch_fn is None:
        if mode == "mock":
            def fetch_fn(hints: list[str]) -> list[dict[str, Any]]:  # type: ignore[no-redef]
                items: list[dict[str, Any]] = []
                for hint in hints:
                    items.extend(mock_keyword_list(hint, include_related=options.include_related))
                return items
        else:
            client = NaverSearchAdClient(
                credentials["customer_id"],
                credentials["access_license"],
                credentials["secret_key"],
                max_retries=options.max_retries,
            )
            state = {"calls": 0}

            def live_fetch(hints: list[str]) -> list[dict[str, Any]]:  # type: ignore[no-redef]
                if state["calls"] > 0 and options.request_delay_ms > 0:
                    time.sleep(options.request_delay_ms / 1000.0)
                state["calls"] += 1
                return client.fetch_keyword_tool(hints)

            fetch_fn = live_fetch

    log(
        f"Starting Naver SearchAd Keyword Tool in {mode!r} mode: {len(seeds)} seed keyword(s), "
        f"includeRelated={options.include_related}, maxRelatedPerKeyword={options.max_related_per_keyword}."
    )

    rows, stats = collect_keyword_rows(
        seeds,
        options,
        fetch_fn=fetch_fn,
        fetched_at=utc_now_iso(),
        data_source=DATA_SOURCE_MOCK if mode == "mock" else DATA_SOURCE_LIVE,
        mock=(mode == "mock"),
    )

    # Push to the default dataset in chunks so large result sets stay responsive.
    for start in range(0, len(rows), PUSH_CHUNK_SIZE):
        await push_rows(rows[start:start + PUSH_CHUNK_SIZE])

    # Pay-per-event billing: only found keyword rows in live mode are billable.
    billing: dict[str, Any] = {
        "enabled": False,
        "billedEvents": 0,
        "limitReached": False,
    }
    if charging_configured is None:
        charging_configured = _charging_configured(env)
    should_charge = mode == "live" and charge_found_row is not None and charging_configured
    if should_charge and charge_found_row is not None:
        billing["enabled"] = True
        for row in rows:
            if not row.get("found"):
                continue
            keep_going = await charge_found_row(row)
            if keep_going is False:
                billing["limitReached"] = True
                log("Pay-per-event charge limit reached; stopping further charges.")
                break
            billing["billedEvents"] += 1
    elif mode == "live" and charge_found_row is not None:
        log("Pay-per-event pricing is not configured for this Actor; skipping charge calls.")

    finished_at = utc_now_iso()
    summary = summarize_rows(
        rows,
        stats=stats,
        mode=mode,
        started_at=started_at,
        finished_at=finished_at,
        options=options,
    )
    summary["billing"] = billing
    await set_summary(summary)

    log(
        "Finished: "
        f"{summary['stats']['totalRows']} row(s) pushed "
        f"(seeds found {summary['stats']['seedsFound']}/{summary['stats']['seedsRequested']}, "
        f"related {summary['stats']['relatedRows']}, api calls {summary['stats']['apiCalls']}). "
        f"Total monthly searches (PC+mobile): {summary['totals']['monthlySearchesTotal']}."
    )
    return summary


def _charging_configured(env: dict[str, str]) -> bool:
    """Fallback check for local runs / tests (env-var based)."""
    test_flag = str(env.get("ACTOR_TEST_PAY_PER_EVENT", "")).strip().lower() in ("1", "true", "yes", "on")
    if test_flag:
        return True
    pricing = env.get("APIFY_ACTOR_PRICING_INFO")
    if not pricing:
        return False
    stripped = pricing.strip()
    return stripped not in ("", "{}", "null")


def _actor_charging_configured() -> bool:
    """Ask the Apify SDK whether this run has pay-per-event pricing for our event."""
    try:
        pricing = Actor.get_charging_manager().get_pricing_info()
    except Exception:  # pragma: no cover - defensive
        return False
    if pricing is None or getattr(pricing, "pricing_model", None) != "PAY_PER_EVENT":
        return False
    pricing_per_event = getattr(pricing, "pricing_per_event", None)
    events = getattr(pricing_per_event, "actor_charge_events", None) or {}
    return "keyword-result" in events


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}
        if not isinstance(actor_input, dict):
            await Actor.fail(status_message="Actor input must be a JSON object.")
            return

        async def push_rows(batch: Sequence[dict[str, Any]]) -> None:
            await Actor.push_data(list(batch))

        async def set_summary(summary: dict[str, Any]) -> None:
            await Actor.set_value("SUMMARY", summary)

        async def charge_found_row(_row: dict[str, Any]) -> bool:
            result = await Actor.charge(event_name="keyword-result")
            return not getattr(result, "event_charge_limit_reached", False)

        try:
            summary = await process(
                actor_input,
                push_rows=push_rows,
                set_summary=set_summary,
                charge_found_row=charge_found_row,
                log=Actor.log.info,
                charging_configured=_actor_charging_configured(),
            )
            if summary.get("stats", {}).get("seedsNotFound", 0) and not summary.get("stats", {}).get("foundRows", 0):
                Actor.log.warning(
                    "No seed keyword was found by Naver. Check the spelling or try more common keywords."
                )
        except InputError as error:
            Actor.log.error("Input error: %s", error)
            await Actor.fail(status_message=str(error))
        except NaverApiError as error:
            message = error.user_message()
            Actor.log.error("%s", message)
            await Actor.fail(status_message=message)
        except Exception as error:  # pragma: no cover - last-resort guard
            Actor.log.exception("Unexpected error while running the Actor.")
            await Actor.fail(status_message=f"Unexpected error: {error!r}")


if __name__ == "__main__":
    asyncio.run(main())
