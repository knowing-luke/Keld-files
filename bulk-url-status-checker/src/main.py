"""Bulk URL Status & Broken Link Checker - Apify Actor entry point.

Mode "list":      every URL in `urls` is checked once -> one dataset item per input URL.
Mode "pageLinks": every URL in `urls` is fetched as a page (that one page only, no crawling), its links are
                  extracted, resolved, de-duplicated and checked -> one item per page plus one per checked link.

Pay per event: one `result` event for every item for which an HTTP status was obtained (a 404 counts,
a DNS failure or timeout does not).
"""

from __future__ import annotations

import asyncio
import itertools
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from apify import Actor

from .checker import CheckConfig, Checker, invalid_url_item

EVENT_NAME = 'result'
DEFAULT_USER_AGENT = 'Mozilla/5.0 (compatible; BulkUrlStatusChecker/0.1)'
MODES = ('list', 'pageLinks')

BATCH_SIZE = 50  # dataset items per push
FLUSH_SECS = 1.0  # ...or whatever is buffered after this long
LOG_EVERY = 100  # progress log line every N stored items
OUT_QUEUE_MAX = 2000  # back-pressure between checking and storing

PRIORITY_LINK = 0  # links of already fetched pages are checked before the next page is fetched
PRIORITY_INPUT = 1

_SENTINEL = object()


class InputError(ValueError):
    """The Actor input is unusable; the message is shown to the user."""


@dataclass(frozen=True)
class Settings:
    urls: list[str]
    mode: str
    max_concurrency: int
    max_links_per_page: int
    dedupe_across_pages: bool
    check: CheckConfig


def _int(raw: dict[str, Any], key: str, default: int, minimum: int, maximum: int) -> int:
    value = raw.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f'"{key}" must be a whole number, got {value!r}.')
    if not minimum <= value <= maximum:
        raise InputError(f'"{key}" must be between {minimum} and {maximum}, got {value}.')
    return value


def _bool(raw: dict[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise InputError(f'"{key}" must be true or false, got {value!r}.')
    return value


def parse_input(raw: object) -> Settings:
    """Validate the input and apply defaults. Raises InputError with a message meant for the user."""
    if not isinstance(raw, dict):
        raise InputError('Input must be a JSON object with at least a "urls" list.')

    raw_urls = raw.get('urls')
    if not isinstance(raw_urls, list):
        raise InputError('"urls" is required and must be a list of URLs, e.g. ["https://example.com/"].')
    urls: list[str] = []
    for position, entry in enumerate(raw_urls):
        # Accept plain strings and {"url": "..."} objects (the shape produced by Apify's URL list editor).
        value = entry.get('url') if isinstance(entry, dict) else entry
        if not isinstance(value, str):
            raise InputError(f'"urls" item {position + 1} must be a string URL, got {entry!r}.')
        value = value.strip()
        if value:  # blank lines from pasted lists are ignored
            urls.append(value)
    if not urls:
        raise InputError('"urls" is empty. Provide at least one http:// or https:// URL.')

    mode = raw.get('mode')
    if mode is None:
        mode = 'list'
    if mode not in MODES:
        raise InputError(f'"mode" must be one of {", ".join(MODES)}, got {mode!r}.')

    user_agent = raw.get('userAgent')
    if user_agent is not None and not isinstance(user_agent, str):
        raise InputError(f'"userAgent" must be a string, got {user_agent!r}.')
    user_agent = (user_agent or '').strip() or DEFAULT_USER_AGENT
    if any(ch in user_agent for ch in '\r\n'):
        raise InputError('"userAgent" must be a single line.')

    max_concurrency = _int(raw, 'maxConcurrency', 20, 1, 200)
    return Settings(
        urls=urls,
        mode=mode,
        max_concurrency=max_concurrency,
        max_links_per_page=_int(raw, 'maxLinksPerPage', 500, 1, 10000),
        dedupe_across_pages=_bool(raw, 'dedupeAcrossPages', True),
        check=CheckConfig(
            timeout_secs=float(_int(raw, 'timeoutSecs', 20, 1, 300)),
            retries=_int(raw, 'retries', 1, 0, 5),
            follow_redirects=_bool(raw, 'followRedirects', True),
            max_redirects=_int(raw, 'maxRedirects', 10, 0, 50),
            head_first=_bool(raw, 'headFirst', True),
            user_agent=user_agent,
            max_concurrency_per_host=min(_int(raw, 'maxConcurrencyPerHost', 5, 1, 200), max_concurrency),
            include_images=_bool(raw, 'includeImages', False),
            max_page_bytes=_int(raw, 'maxPageSizeMb', 5, 1, 50) * 1024 * 1024,
        ),
    )


@dataclass
class Stats:
    stored: int = 0  # items written to the dataset
    with_status: int = 0  # ...of which an HTTP status was obtained (status "ok")
    failed: int = 0  # ...of which no HTTP status was obtained (status "error")
    broken: int = 0
    charged: int = 0
    dropped: int = 0  # results produced but not stored because the charge limit was reached
    limit_reached: bool = False
    last_logged: int = 0
    started: float = field(default_factory=time.monotonic)


class Run:
    def __init__(self, settings: Settings, checker: Checker, *, pay_per_event: bool) -> None:
        self.settings = settings
        self.checker = checker
        self.pay_per_event = pay_per_event
        self.stats = Stats()
        self.jobs: asyncio.PriorityQueue[tuple[int, int, tuple[str, str, str | None, str | None]]] = asyncio.PriorityQueue()
        self.out: asyncio.Queue[Any] = asyncio.Queue(maxsize=OUT_QUEUE_MAX)
        self.stop = asyncio.Event()
        self.fatal: BaseException | None = None
        self._sequence = itertools.count()
        self._seen_links: set[str] = set()
        # Input URLs are queued a few at a time, so memory does not grow with the length of the input list.
        self._input_slots = asyncio.Semaphore(max(settings.max_concurrency * 2, 10))

    def _enqueue(self, priority: int, kind: str, url: str, source_page: str | None = None, element: str | None = None) -> None:
        self.jobs.put_nowait((priority, next(self._sequence), (kind, url, source_page, element)))

    async def _feed(self) -> None:
        kind = 'url' if self.settings.mode == 'list' else 'page'
        for url in self.settings.urls:
            await self._input_slots.acquire()
            if self.stop.is_set():
                break
            self._enqueue(PRIORITY_INPUT, kind, url)

    async def execute(self) -> Stats:
        writer = asyncio.create_task(self._writer())
        workers = [asyncio.create_task(self._worker()) for _ in range(self.settings.max_concurrency)]
        try:
            await self._feed()
            await self.jobs.join()
            await self.out.put(_SENTINEL)
            await writer
        finally:
            for task in (*workers, writer):
                task.cancel()
            await asyncio.gather(*workers, writer, return_exceptions=True)
        if self.fatal is not None:
            raise self.fatal
        return self.stats

    async def _worker(self) -> None:
        while True:
            _priority, _sequence, (kind, url, source_page, element) = await self.jobs.get()
            try:
                if not self.stop.is_set():
                    if kind == 'page':
                        await self._check_page(url)
                    else:
                        item, _ = await self.checker.check(url, source_page=source_page, item_type=kind, element=element)
                        await self.out.put(item)
            except Exception as exc:  # noqa: BLE001 - one bad URL must never take the whole run down
                Actor.log.exception(f'Unexpected error while checking {url}')
                item = invalid_url_item(url, source_page=source_page, item_type=kind, element=element)
                item['error'] = f'unexpected_error: {type(exc).__name__}: {exc}'
                await self.out.put(item)
            finally:
                if kind != 'link':
                    self._input_slots.release()
                self.jobs.task_done()

    async def _check_page(self, page_url: str) -> None:
        item, page = await self.checker.check(page_url, item_type='page', want_page=True)
        notes: list[str] = []
        if page is not None:
            notes.extend(page.notes)
            found = len(page.links)
            limit = self.settings.max_links_per_page
            candidates = page.links[:limit]
            if found > limit:
                notes.append(f'Page has {found} unique links; only the first {limit} were checked (maxLinksPerPage).')
            to_check: list[tuple[str, str]] = []
            already = 0
            for link, element in candidates:
                if self.settings.dedupe_across_pages:
                    if link in self._seen_links:
                        already += 1
                        continue
                    self._seen_links.add(link)
                to_check.append((link, element))
            if already:
                notes.append(f'{already} link(s) were already checked for an earlier page and were not checked again.')
            if page.counts['skipped']:
                notes.append(f'{page.counts["skipped"]} link(s) skipped (empty, #fragment, mailto:, tel:, javascript: or other non-http).')
            item['links_found'] = found
            item['links_checked'] = len(to_check)
            for link, element in to_check:
                self._enqueue(PRIORITY_LINK, 'link', link, page_url, element)
        item['note'] = ' '.join(notes) or None
        await self.out.put(item)

    async def _writer(self) -> None:
        """Single consumer that stores results in small batches and charges for the successful ones."""
        buffer: list[dict[str, Any]] = []
        first_buffered = 0.0
        finished = False
        while not finished:
            try:
                entry = await asyncio.wait_for(self.out.get(), timeout=FLUSH_SECS)
            except TimeoutError:
                entry = None
            if entry is _SENTINEL:
                finished = True
            elif entry is not None:
                if not buffer:
                    first_buffered = time.monotonic()
                buffer.append(entry)
            if buffer and (finished or len(buffer) >= BATCH_SIZE or time.monotonic() - first_buffered >= FLUSH_SECS):
                batch, buffer = buffer, []
                if self.stop.is_set():
                    self.stats.dropped += len(batch)
                    continue
                try:
                    await self._flush(batch)
                except Exception as exc:  # noqa: BLE001 - keep draining so workers are not blocked, then re-raise
                    self.fatal = exc
                    self.stop.set()

    async def _flush(self, batch: list[dict[str, Any]]) -> None:
        stats = self.stats
        successes = [item for item in batch if item['status'] == 'ok']
        failures = [item for item in batch if item['status'] != 'ok']

        stored: list[dict[str, Any]] = []
        if successes:
            if self.pay_per_event:
                result = await Actor.push_data(successes, charged_event_name=EVENT_NAME)
                limit_hit = result.event_charge_limit_reached or result.charged_count < len(successes)
                # When the budget runs out the SDK stores only the items that fit; never count more than it charged
                # unless everything went through.
                kept = len(successes) if not limit_hit else result.charged_count
                stats.charged += result.charged_count
                stored.extend(successes[:kept])
                if limit_hit:
                    stats.limit_reached = True
                    stats.dropped += len(successes) - kept
            else:
                await Actor.push_data(successes)
                stored.extend(successes)

        if failures:
            if stats.limit_reached:
                stats.dropped += len(failures)
            else:
                await Actor.push_data(failures)  # failed checks are stored but never charged
                stored.extend(failures)

        stats.stored += len(stored)
        stats.with_status += sum(1 for item in stored if item['status'] == 'ok')
        stats.failed += sum(1 for item in stored if item['status'] != 'ok')
        stats.broken += sum(1 for item in stored if item['is_broken'])

        if stats.limit_reached:
            self.stop.set()
            Actor.log.warning(
                'Charge limit reached: the maximum total charge set for this run does not allow more results. '
                f'Stopping cleanly after {stats.stored} stored items; the remaining URLs are not checked.'
            )
            return

        if stats.stored - stats.last_logged >= LOG_EVERY:
            stats.last_logged = stats.stored
            message = (
                f'Progress: {stats.stored} items stored ({stats.with_status} with an HTTP status, {stats.failed} failed, '
                f'{stats.broken} broken), {self.jobs.qsize()} queued.'
            )
            Actor.log.info(message)
            await Actor.set_status_message(message)


async def main() -> None:
    async with Actor:
        raw = await Actor.get_input()
        try:
            settings = parse_input(raw)
        except InputError as exc:
            Actor.log.error(f'Invalid input: {exc}')
            await Actor.fail(status_message=f'Invalid input: {exc}')
            return

        charging = Actor.get_charging_manager()
        pay_per_event = charging.get_pricing_info().is_pay_per_event
        if pay_per_event:
            remaining = charging.calculate_max_event_charge_count_within_limit(EVENT_NAME)
            Actor.log.info(
                f'Pay-per-event run: one "{EVENT_NAME}" event per URL that returns an HTTP status'
                + ('.' if remaining is None else f'; the charge limit allows about {remaining} more.')
            )
            if charging.is_event_charge_limit_reached(EVENT_NAME):
                message = 'Charge limit reached before any URL was checked: nothing to do.'
                Actor.log.warning(message)
                await Actor.exit(status_message=message)
                return

        # DNS lookups run in the default thread pool; size it so that slow lookups of dead domains cannot
        # delay (and time out) the lookups of healthy ones.
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(max_workers=settings.max_concurrency + 4, thread_name_prefix='worker')
        )

        cfg = settings.check
        Actor.log.info(
            f'Mode "{settings.mode}": {len(settings.urls)} input URL(s), concurrency {settings.max_concurrency} '
            f'({cfg.max_concurrency_per_host} per host), timeout {cfg.timeout_secs:g} s, retries {cfg.retries}, '
            f'{"HEAD then GET" if cfg.head_first else "GET only"}, '
            f'{f"up to {cfg.max_redirects} redirects" if cfg.follow_redirects else "redirects not followed"}.'
        )

        async with Checker(cfg) as checker:
            stats = await Run(settings, checker, pay_per_event=pay_per_event).execute()

        seconds = time.monotonic() - stats.started
        summary = (
            f'Finished in {seconds:.1f} s: {stats.stored} items stored, {stats.with_status} with an HTTP status, '
            f'{stats.failed} failed without one, {stats.broken} broken.'
        )
        if pay_per_event:
            summary += f' Charged {stats.charged} "{EVENT_NAME}" event(s).'
        if stats.limit_reached:
            summary += f' Stopped early: charge limit reached ({stats.dropped} result(s) not stored).'
        Actor.log.info(summary)

        if stats.with_status == 0 and not stats.limit_reached:
            # Total failure: not a single URL produced an HTTP status (all invalid, or no network at all).
            message = f'No URL returned an HTTP status. {summary}'
            Actor.log.error(message)
            await Actor.fail(status_message=message)
            return

        await Actor.exit(status_message=summary)
