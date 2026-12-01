#!/usr/bin/env python3
"""puppeteer_scraper.py — pyppeteer engine, parity copy of
playwright_scraper.py (same flags, same exit codes and status semantics —
see output_writer.finish_run). Not the primary engine (Playwright is); kept
for parity, and because it — like Playwright, unlike Selenium — CAN open an
authenticated `ws://login:pass@host:port` CDP session, so it is the second
engine able to use the Scraping Browser API's own `Captcha.setAutoSolve`.

Named and shaped like stockx-scraper's / skyscanner-scraper's own
`puppeteer_scraper.py` (Python + pyppeteer, not a separate Node.js file) —
this repo follows that family convention for the same reason: one shared
output contract and one set of family modules across all three engines.

pyppeteer itself is effectively unmaintained (its own README points at
Playwright) — this file exists for parity/completeness, not as a
recommendation to prefer it.

Chromium binary: sourced from `PYPPETEER_EXECUTABLE_PATH` /
`PUPPETEER_EXECUTABLE_PATH` if set (handy for reusing an existing
Playwright/system Chromium instead of pyppeteer's own bundled download),
otherwise pyppeteer's own default — except on Apple Silicon, where that
default is an x86_64 Chromium that dies on launch with "Browser closed
unexpectedly" (pyppeteer 2.0, confirmed 2026-10-18), so an installed
Google Chrome is used instead when there is one.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import platform
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

try:
    from pyppeteer import connect as pyppeteer_connect
    from pyppeteer import launch as pyppeteer_launch
    from pyppeteer.errors import NetworkError, PageError, TimeoutError as PyppeteerTimeoutError
except ImportError as _IMPORT_ERROR:  # pragma: no cover — exercised by smoke_test's no-engine path
    pyppeteer_launch = None
    pyppeteer_connect = None
    NetworkError = PageError = PyppeteerTimeoutError = Exception
    _PYPPETEER_IMPORT_ERROR = _IMPORT_ERROR
else:
    _PYPPETEER_IMPORT_ERROR = None

import env_config
import lidl_parser as lp
import run_policy as rp
from captcha_solver import SolveBudget, detect_from_html
from lidl_stores import Store, StoreApiError
from output_writer import EXIT_BAD_USAGE, EXIT_CRASH, EXIT_REMOTE_API_ERROR, Product, finish_run, sku_key as _sku_key
from fingerprint_client import fetch_fingerprint, refuse_if_cdp, user_agent_from
from proxy_pool import Proxy, ProxyPool, ProxyParseError, is_proxy_dead_error, load_proxies, redact_credentials
from scraper_api_client import TwoCaptchaClient

ENGINE_NAME = "puppeteer"
NAV_TIMEOUT_MS = 30_000
READINESS_WAIT_S = 3.0
# Closing what is left of a browser that died mid-run must not hang the run.
CLOSE_TIMEOUT_S = 10.0
# A page read is quick; past this the connection is checked. With the
# browser killed between two calls, page.content() can never settle
# (measured 2026-11-27).
READ_TIMEOUT_S = 15.0
# pyppeteer's connect() never returns when the endpoint refuses the
# WebSocket: the Scraping Browser API answers 500 "profile_locked" while
# another session still holds the profile, pyppeteer's receive loop dies
# on it, and connect() waits forever (confirmed 2026-10-18).
CDP_CONNECT_TIMEOUT_S = 30.0

log = logging.getLogger("puppeteer_scraper")

_MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
_APPLE_SILICON = sys.platform == "darwin" and platform.machine() == "arm64"
_CHROMIUM_EXECUTABLE = (
    os.environ.get("PYPPETEER_EXECUTABLE_PATH") or os.environ.get("PUPPETEER_EXECUTABLE_PATH")
    or (_MAC_CHROME if _APPLE_SILICON and os.path.exists(_MAC_CHROME) else None)
)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="lidl.com grocery product scraper — pyppeteer (Puppeteer) engine",
        epilog="Credentials belong in .env / LIDL_PROXY / TWOCAPTCHA_KEY — never on this command line.",
    )
    p.add_argument("--url", default=None)
    p.add_argument("--query", default=None)
    p.add_argument("--category", default=None)
    p.add_argument("--zip", dest="zip_code", default=None)
    p.add_argument("--store-id", default=None)
    p.add_argument("--sort", choices=lp.SORT_VALUES, default="relevance")
    p.add_argument("--max-results", type=rp.positive_int, default=30)
    p.add_argument("--max-scrolls", type=rp.positive_int, default=None)
    p.add_argument("--stall-rounds", type=rp.positive_int, default=4)
    p.add_argument("--scroll-delay", type=rp.nonnegative_float, default=1.5)
    p.add_argument("--format", choices=["json", "csv"], default="json")
    p.add_argument("--out", default=None)
    p.add_argument("--retries", type=rp.nonnegative_int, default=2)
    p.add_argument("--retry-delay", type=rp.nonnegative_float, default=3.0)
    p.add_argument("--proxy", default=None)
    p.add_argument("--proxy-file", default=None)
    p.add_argument("--proxy-shuffle", action="store_true")
    p.add_argument("--proxy-block-retries", type=rp.nonnegative_int, default=3)
    p.add_argument("--twocaptcha-key", default=None)
    p.add_argument("--captcha-api", default=None, help="Override the 2Captcha API base URL (testing only)")
    p.add_argument("--solve-captcha", choices=["off", "when-blocked", "always"], default="when-blocked")
    p.add_argument("--min-score", type=rp.unit_float, default=0.3, help="Minimum acceptable reCAPTCHA v3 score (2Captcha's minScore task field)")
    p.add_argument("--fingerprint", action="store_true", help="Fetch and apply a 2Captcha Fingerprint API profile's user agent (ignored with --cdp-endpoint — see fingerprint_client.refuse_if_cdp)")
    p.add_argument("--fp-tags", default=None, help="Fingerprint API filter, e.g. 'Windows'")
    p.add_argument("--fp-country", default=None, help="Fingerprint API filter, e.g. 'us'")
    p.add_argument("--cdp-endpoint", default=None)
    p.add_argument("--allow-empty", action="store_true")
    p.add_argument("--dump-html", action="store_true")
    p.add_argument("--headless", dest="headless", action="store_true", default=True)
    p.add_argument("--headful", dest="headless", action="store_false")
    return p


def _default_out(fmt: str) -> str:
    return f"lidl_results.{fmt}"


def _resolve_start_url(args: argparse.Namespace) -> Optional[str]:
    return rp.resolve_start_url(args)


async def _read(browser, awaitable):
    """One bounded call into the page. A read still pending after
    READ_TIMEOUT_S on a dropped CDP connection is a closed browser."""
    try:
        return await asyncio.wait_for(awaitable, READ_TIMEOUT_S)
    except asyncio.TimeoutError:
        connection = getattr(browser, "_connection", None)
        if connection is not None and not getattr(connection, "_connected", True):
            raise rp.BrowserClosed("the CDP connection dropped") from None
        raise


async def _close_quietly(closing) -> None:
    """Close what is left of a browser that may already be gone, bounded."""
    try:
        await asyncio.wait_for(closing, CLOSE_TIMEOUT_S)
    except Exception:  # noqa: BLE001 — the browser is gone; nothing left to close
        pass


def _dump_path(out_path: str) -> str:
    stem = Path(out_path).with_suffix("")
    return f"{stem}_debug.html"


async def _launch(*, headless: bool, proxy: Optional[Proxy], cdp_endpoint: Optional[str]):
    if cdp_endpoint:
        try:
            return await asyncio.wait_for(
                pyppeteer_connect(browserWSEndpoint=cdp_endpoint, defaultViewport=None), CDP_CONNECT_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"CDP connection failed: no answer within {CDP_CONNECT_TIMEOUT_S:.0f}s — the endpoint "
                "may have refused the WebSocket (the Scraping Browser API does that while another "
                "session still holds the profile)"
            ) from None
        except Exception as exc:
            raise RuntimeError(f"CDP connection failed: {redact_credentials(str(exc))}") from None
    args = ["--no-sandbox", "--disable-dev-shm-usage"]
    if proxy is not None:
        args.append(proxy.pyppeteer_launch_arg())
    kwargs = dict(headless=headless, args=args)
    if _CHROMIUM_EXECUTABLE:
        kwargs["executablePath"] = _CHROMIUM_EXECUTABLE
    elif _APPLE_SILICON:
        log.warning("pyppeteer's own Chromium download is x86_64 and does not start on Apple Silicon; "
                    "set PYPPETEER_EXECUTABLE_PATH to an installed Chrome if the launch fails.")
    return await pyppeteer_launch(**kwargs)


async def _authenticate_if_needed(page, proxy: Optional[Proxy]) -> None:
    # Not `page.authenticate()`: pyppeteer implements it with
    # Network.setRequestInterception, which current Chrome no longer has
    # ("'Network.setRequestInterception' wasn't found", seen live
    # 2026-10-19). The Fetch domain is what Puppeteer itself moved to.
    if proxy is None:
        return
    auth = proxy.pyppeteer_auth_dict()
    if not auth:
        return
    client = page._client

    async def _continue(event: dict) -> None:
        try:
            await client.send("Fetch.continueRequest", {"requestId": event["requestId"]})
        except Exception:  # noqa: BLE001 — the request may be gone by now
            pass

    async def _answer(event: dict) -> None:
        # Credentials go to the proxy only, never to a site's own challenge.
        if event.get("authChallenge", {}).get("source") == "Proxy":
            response = {"response": "ProvideCredentials", **auth}
        else:
            response = {"response": "Default"}
        try:
            await client.send("Fetch.continueWithAuth", {"requestId": event["requestId"], "authChallengeResponse": response})
        except Exception:  # noqa: BLE001
            pass

    client.on("Fetch.requestPaused", lambda e: asyncio.ensure_future(_continue(e)))
    client.on("Fetch.authRequired", lambda e: asyncio.ensure_future(_answer(e)))
    await client.send("Fetch.enable", {"handleAuthRequests": True, "patterns": [{"urlPattern": "*"}]})


async def _stop_proxy_auth(page, proxy: Optional[Proxy]) -> None:
    """Turn request interception off before the browser closes: a paused
    request answered while the target is going away leaves pyppeteer's own
    inner future with an unretrieved "Target closed" error on stderr (seen
    live in tipranks-scraper, 2026-10-19)."""
    if proxy is None or not proxy.pyppeteer_auth_dict():
        return
    try:
        await page._client.send("Fetch.disable")
    except Exception:  # noqa: BLE001 — closing anyway
        pass


async def _enable_scraping_browser_auto_solve(page) -> None:
    try:
        client = await page.target.createCDPSession()
        client.on("Captcha.detected", lambda *_: log.info("[Scraping Browser API] captcha detected"))
        client.on("Captcha.solveFinished", lambda *_: log.info("[Scraping Browser API] captcha solved"))
        client.on("Captcha.solveFailed", lambda *_: log.warning("[Scraping Browser API] captcha solve failed"))
        await client.send("Captcha.setAutoSolve", {"autoSolve": True, "options": [{"type": "*"}]})
    except Exception as exc:  # noqa: BLE001 — optional enhancement, never fatal
        log.warning("Captcha.setAutoSolve unavailable on this CDP session (continuing without it): %s", exc)


async def _maybe_solve_captcha(
    *, html: str, url: str, client: Optional[TwoCaptchaClient], policy: str, budget: SolveBudget,
    min_score: float = 0.3,
) -> Optional[dict]:
    return rp.captcha_step(html=html, url=url, client=client, policy=policy, min_score=min_score,
                           budget=budget, logger=log)


async def scrape_search(
    *, args: argparse.Namespace, start_url: str,
    proxy_pool: Optional[ProxyPool], client: Optional[TwoCaptchaClient], autosolve: bool = False,
    user_agent: Optional[str] = None, store: Optional[Store] = None,
) -> Tuple[List[Product], bool, bool, int, bool]:
    """Returns (products, blocked, remote_api_error, scroll_rounds_done,
    shortfall, stop_reason) — see playwright_scraper.scrape_search."""
    blocked = False
    remote_api_error = False
    scroll_error = False
    # One paid-solve allowance for this page, shared by every scroll round.
    budget = SolveBudget()

    proxy = proxy_pool.next() if proxy_pool else None
    log.info("Using proxy %s", proxy.masked() if proxy else "(no local proxy pool — direct connection, or a --cdp-endpoint session providing its own exit)")
    try:
        browser = await _launch(headless=args.headless, proxy=proxy, cdp_endpoint=args.cdp_endpoint)
    except RuntimeError as exc:
        log.error("CDP connection failed — treating as remote_api_error, not a crash: %s", exc)
        return [], False, True, 0, False, rp.STOP_CDP_CONNECT_FAILED
    page = await browser.newPage()
    if user_agent:
        await page.setUserAgent(user_agent)
    await _authenticate_if_needed(page, proxy)
    if store is not None:
        await page.setCookie(*[
            {"name": name, "value": value, "url": lp.BASE_URL, "path": "/", "secure": True}
            for name, value in store.cookies()
        ])
    if autosolve:
        await _enable_scraping_browser_auto_solve(page)

    last_error = None
    status = None
    for attempt in range(args.retries + 1):
        try:
            response = await page.goto(start_url, {"waitUntil": "domcontentloaded", "timeout": NAV_TIMEOUT_MS})
            await asyncio.sleep(READINESS_WAIT_S)
            status = response.status if response is not None else None
            if proxy_pool is not None and proxy is not None:
                proxy_pool.report_success(proxy)
            last_error = None
            break
        except (NetworkError, PageError, PyppeteerTimeoutError, Exception) as exc:  # noqa: BLE001
            message = str(exc)
            last_error = message
            dead = is_proxy_dead_error(message)
            if proxy_pool is not None and proxy is not None and dead:
                proxy_pool.report_failure(proxy, dead=True)
                log.warning("Proxy reported dead: %s", message)
            else:
                log.warning("Navigation attempt %d/%d failed: %s", attempt + 1, args.retries + 1, message)
            if attempt < args.retries:
                await asyncio.sleep(args.retry_delay)

    if last_error is not None:
        await _stop_proxy_auth(page, proxy)
        await browser.close()
        log.error("Search page permanently failed to load: %s", last_error)
        return [], False, True, 0, False, rp.STOP_NAVIGATION_FAILED

    first_html = await page.content() if status is not None and status >= 400 else ""
    if rp.status_means_blocked(status, first_html):
        log.warning("Search page returned HTTP %d — treating as blocked, not empty.", status)
        blocked = True

    seen_skus: set = set()
    merged: List[Product] = []
    stall = 0
    previous_height: Optional[int] = None
    clicked_last_round = False
    rounds = 0
    loop_reason = rp.STOP_MAX_SCROLLS

    # A browser that closes mid-run is a transport failure: the rows
    # gathered so far are kept (exit 6) instead of a crash (exit 1).
    loop_done = False
    try:
        for round_num in range(args.max_scrolls + 1):
            rounds = round_num
            html = await _read(browser, page.content())
            captcha_detected = detect_from_html(html, lp.BOT_CHALLENGE_MARKERS)
            cards_present = lp.count_result_cards(html) > 0
            if captcha_detected and not cards_present:
                blocked = True
            captcha_result = await _maybe_solve_captcha(
                html=html, url=start_url, client=client, policy=args.solve_captcha,
                budget=budget, min_score=args.min_score,
            )
            if captcha_result and captcha_result.get("action") in rp.UNSOLVED_ACTIONS:
                if lp.count_result_cards(html) == 0:
                    blocked = True

            result = lp.safe_parse_search_results(
                html, zip_code=args.zip_code, store_id=args.store_id, max_results=args.max_results,
            )
            round_skus = {_sku_key(p) for p in result.products}
            new_skus = round_skus - seen_skus
            page_height = await _read(browser, page.evaluate("() => document.body.scrollHeight"))
            if new_skus:
                for p in result.products:
                    if _sku_key(p) in new_skus:
                        merged.append(p)
                seen_skus |= new_skus
                stall = 0
            else:
                if previous_height == page_height:
                    stall += 1
                else:
                    stall = 0
            previous_height = page_height

            if result.products:
                blocked = False

            if len(merged) >= args.max_results:
                merged = merged[: args.max_results]
                loop_reason = rp.STOP_MAX_RESULTS
                break
            if round_num >= args.max_scrolls:
                loop_reason = rp.STOP_MAX_SCROLLS
                break

            try:
                load_more = await _read(browser, page.querySelector("button.s-load-more__button"))
                if not new_skus and stall > 0 and not clicked_last_round and load_more is not None:
                    await _read(browser, page.evaluate("(button) => button.click()", load_more))
                    clicked_last_round = True
                    stall = 0
                else:
                    if stall >= args.stall_rounds:
                        loop_reason = rp.STOP_STALLED
                        break
                    await _read(browser, page.evaluate(
                        "() => window.scrollBy(0, Math.max(Math.floor(window.innerHeight * 0.8), 600))"
                    ))
                    clicked_last_round = False
            except Exception as exc:  # noqa: BLE001 — a scroll failure ends the loop, not the run
                if rp.browser_gone(exc):
                    raise  # handled once, below the loop
                log.warning("Scroll failed, stopping pagination early: %s", exc)
                scroll_error = True
                break
            await asyncio.sleep(args.scroll_delay)

        loop_done = True
        final_html = await _read(browser, page.content())
    except Exception as exc:  # noqa: BLE001 — only a closed browser is handled here
        if not rp.browser_gone(exc):
            raise
        rp.log_browser_closed(exc, round_num=rounds, collected=len(merged), logger=log)
        await _close_quietly(browser.close())
        # Every round done and only the closing re-read lost: no failed round.
        return (merged[: args.max_results], blocked, True, rounds if loop_done else rounds - 1,
                not loop_done, rp.STOP_BROWSER_CLOSED)

    stop_reason, shortfall, _ = rp.end_of_run(
        final_html=final_html, collected=len(merged), max_results=args.max_results,
        blocked=blocked, loop_reason=loop_reason, scroll_failed=scroll_error,
    )
    rp.warn_if_nothing_found(collected=len(merged), blocked=blocked, stop_reason=stop_reason, logger=log)

    if args.dump_html:
        Path(_dump_path(args.out)).write_text(final_html, encoding="utf-8")

    await _stop_proxy_auth(page, proxy)
    await browser.close()
    return merged, blocked, remote_api_error, rounds, shortfall, stop_reason


async def run(args: argparse.Namespace) -> int:
    started_at = time.time()
    try:
        start_url = _resolve_start_url(args)
    except rp.UsageError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_BAD_USAGE
    if not start_url:
        print("Error: provide --url, --query, or --category", file=sys.stderr)
        return EXIT_BAD_USAGE
    if args.format not in ("json", "csv"):
        print(f"Error: unsupported --format {args.format!r}", file=sys.stderr)
        return EXIT_BAD_USAGE
    if pyppeteer_launch is None:
        print(f"Error: pyppeteer is not installed ({_PYPPETEER_IMPORT_ERROR}). "
              f"pip install -r requirements-puppeteer.txt", file=sys.stderr)
        return EXIT_CRASH
    args.out = args.out or _default_out(args.format)
    rp.apply_scroll_default(args)
    try:
        store = rp.resolve_store(args)
    except rp.UsageError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_BAD_USAGE
    except StoreApiError as exc:
        log.error("Could not look up the Lidl store to price against: %s", exc)
        return EXIT_REMOTE_API_ERROR

    try:
        proxies = load_proxies(args.proxy, args.proxy_file)
    except ProxyParseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_BAD_USAGE
    proxy_pool = ProxyPool(proxies, shuffle=args.proxy_shuffle, block_retries=args.proxy_block_retries) if proxies else None
    if args.cdp_endpoint and proxy_pool is not None:
        log.warning("Ignoring --proxy: a --cdp-endpoint session already carries its own exit IP.")
        proxy_pool = None

    client = None
    if args.twocaptcha_key and (args.solve_captcha != "off" or args.fingerprint):
        client = TwoCaptchaClient(args.twocaptcha_key, api_base=args.captcha_api)
    autosolve = bool(args.cdp_endpoint) and args.solve_captcha != "off"

    user_agent = None
    cdp_refused_fingerprint = args.fingerprint and refuse_if_cdp(args.cdp_endpoint)
    if args.fingerprint and not cdp_refused_fingerprint:
        if client is None:
            log.warning("--fingerprint requested but no --twocaptcha-key/TWOCAPTCHA_KEY set — continuing without one.")
        else:
            profile = fetch_fingerprint(client, tags=args.fp_tags, country=args.fp_country)
            if profile:
                user_agent = user_agent_from(profile)

    try:
        merged, blocked, remote_api_error, rounds, scroll_error, stop_reason = await scrape_search(
            args=args, start_url=start_url, proxy_pool=proxy_pool, client=client, autosolve=autosolve,
            user_agent=user_agent, store=store,
        )
        price_confirmed_pct = (sum(1 for p in merged if p.price is not None) / len(merged)) if merged else None
    except Exception:
        log.exception("Unhandled error — this is a crash, not a normal blocked/empty run")
        return EXIT_CRASH

    completed_rounds = rounds + 1
    failed_pages = [completed_rounds + 1] if scroll_error else None

    return finish_run(
        products=merged, out_path=args.out, fmt=args.format, engine=ENGINE_NAME, url=start_url,
        pages_requested=args.max_scrolls, pages_completed=completed_rounds, failed_pages=failed_pages,
        blocked=blocked, remote_api_error=remote_api_error, allow_empty=args.allow_empty,
        started_at=started_at, price_confirmed_pct=price_confirmed_pct,
        parser_failed=stop_reason == rp.STOP_PARSER_FOUND_NOTHING, stop_reason=stop_reason,
    )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = build_arg_parser().parse_args()
    args = env_config.apply_env(args)
    try:
        return asyncio.get_event_loop().run_until_complete(run(args))
    except KeyboardInterrupt:
        return EXIT_CRASH


if __name__ == "__main__":
    sys.exit(main())
