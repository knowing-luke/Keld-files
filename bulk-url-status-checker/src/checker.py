"""HTTP status checks: manual redirect following, HEAD-then-GET strategy, retries, timeouts.

Nothing here downloads a response body, except `want_page=True` checks (mode "pageLinks"), which stream
one HTML page through the link extractor up to a byte limit.
"""

from __future__ import annotations

import asyncio
import codecs
import errno
import random
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp

from .links import LinkExtractor, is_http_url, resolve_links

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# Statuses that are usually temporary; retried with backoff before being reported.
RETRY_STATUSES = frozenset({429, 502, 503, 504})
HTML_TYPES = frozenset({'text/html', 'application/xhtml+xml'})
_CHUNK = 64 * 1024
# A HEAD request gets at most this long: some servers accept the connection and then never answer HEAD,
# and waiting the full timeout before trying GET would make those URLs very slow.
HEAD_TIMEOUT_CAP_SECS = 10.0


class ResponseTimeout(asyncio.TimeoutError):
    """The connection was established but the server did not answer in time."""


@dataclass(frozen=True)
class CheckConfig:
    timeout_secs: float
    retries: int
    follow_redirects: bool
    max_redirects: int
    head_first: bool
    user_agent: str
    max_concurrency_per_host: int
    include_images: bool
    max_page_bytes: int


@dataclass
class PageData:
    """Links extracted from one fetched page."""

    links: list[tuple[str, str]] = field(default_factory=list)  # (absolute url, element)
    counts: dict[str, int] = field(default_factory=lambda: {'raw': 0, 'skipped': 0, 'duplicates': 0})
    notes: list[str] = field(default_factory=list)


@dataclass
class _Response:
    status: int
    content_type: str | None
    content_length: int | None
    location: str | None
    retry_after: float | None
    elapsed: float
    page: PageData | None = None


@dataclass
class _Outcome:
    method: str
    final_url: str
    chain: list[dict[str, Any]]
    elapsed: float
    response: _Response | None = None
    error: str | None = None
    retryable: bool = False
    retry_after: float | None = None
    too_many_redirects: bool = False


def _short(text: object, limit: int = 200) -> str:
    value = ' '.join(str(text).split())
    return value if len(value) <= limit else value[: limit - 1] + '…'


def classify_exception(exc: BaseException, timeout_secs: float) -> tuple[str, bool, bool]:
    """Map a request exception to `(error message, retryable, worth retrying with GET after a HEAD)`."""
    if isinstance(exc, ResponseTimeout):
        # Connected, then silence: for a HEAD request it is worth asking again with GET.
        return f'timeout: no response within {timeout_secs:g} s', True, True
    if isinstance(exc, asyncio.TimeoutError):
        return f'timeout: no response within {timeout_secs:g} s', True, False
    if isinstance(exc, aiohttp.InvalidURL):
        return f'invalid_url: {_short(exc)}', False, False
    if isinstance(exc, aiohttp.ClientConnectorDNSError):
        return 'dns_error: host name could not be resolved', True, False
    if isinstance(exc, (aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError)):
        return f'ssl_error: {_short(exc)}', False, False
    if isinstance(exc, aiohttp.ClientConnectorError):
        os_error = getattr(exc, 'os_error', None)
        refused = isinstance(os_error, ConnectionRefusedError) or getattr(os_error, 'errno', None) == errno.ECONNREFUSED
        if refused or 'refused' in str(exc).lower():
            return 'connection_refused: the server refused the connection', True, False
        return f'connection_error: {_short(exc)}', True, False
    if isinstance(exc, aiohttp.ClientResponseError):
        return f'invalid_response: {_short(exc.message or exc)}', False, True
    if isinstance(exc, (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError)):
        return f'connection_error: {_short(exc) or type(exc).__name__}', True, True
    if isinstance(exc, aiohttp.ClientError):
        return f'request_error: {type(exc).__name__}: {_short(exc)}', False, True
    if isinstance(exc, (ValueError, UnicodeError)):
        return f'invalid_url: {_short(exc)}', False, False
    return f'unexpected_error: {type(exc).__name__}: {_short(exc)}', False, False


def _clean(text: str | None) -> str | None:
    """Header values may carry undecodable bytes (as surrogates); make them safe to store as JSON/UTF-8."""
    if text is None:
        return None
    return text.encode('utf-8', 'replace').decode('utf-8')


def _parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    value = value.strip()
    return int(value) if value.isdigit() else None


def _backoff(attempt: int, retry_after: float | None) -> float:
    delay = min(0.5 * (2 ** (attempt - 1)), 8.0) + random.uniform(0, 0.25)
    if retry_after is not None:
        delay = max(delay, min(retry_after, 10.0))
    return delay


def invalid_url_item(url: str, *, source_page: str | None, item_type: str, element: str | None) -> dict[str, Any]:
    return _item(
        url=url,
        source_page=source_page,
        item_type=item_type,
        element=element,
        error='invalid_url: only absolute http:// and https:// URLs are supported',
    )


def _item(
    *,
    url: str,
    source_page: str | None,
    item_type: str,
    element: str | None,
    error: str | None = None,
    outcome: _Outcome | None = None,
    attempts: int = 0,
) -> dict[str, Any]:
    response = outcome.response if outcome else None
    http_status = response.status if response else None
    too_many = bool(outcome and outcome.too_many_redirects)
    chain = outcome.chain if outcome else []
    return {
        'url': url,
        'source_page': source_page,
        'item_type': item_type,
        'element': element,
        # "ok" means the check itself worked (an HTTP status was obtained) - see `is_broken` for the verdict.
        'status': 'ok' if http_status is not None else 'error',
        'http_status': http_status,
        'ok': http_status is not None and 200 <= http_status < 300 and not too_many,
        'is_broken': http_status is None or http_status >= 400 or too_many,
        'redirected': bool(chain),
        'redirect_chain': chain,
        'final_url': outcome.final_url if outcome else None,
        'response_time_ms': round(outcome.elapsed * 1000) if outcome else None,
        'content_type': response.content_type if response else None,
        'content_length': response.content_length if response else None,
        'method': outcome.method if outcome else None,
        'attempts': attempts,
        'links_found': None,
        'links_checked': None,
        'note': None,
        'error': (outcome.error if outcome else None) or error,
        'checked_at': datetime.now(UTC).isoformat(timespec='seconds'),
    }


class Checker:
    """Checks URLs with one shared aiohttp session. Stateless between URLs: no cookies, no proxy."""

    def __init__(self, config: CheckConfig) -> None:
        self._cfg = config
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}
        # Hosts that connected but never answered a HEAD request: further URLs on them go straight to GET,
        # so a site that ignores HEAD costs one HEAD wait, not one per link.
        self._head_ignored_by: set[str] = set()
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> Checker:
        # Record when a connection is ready, to tell "cannot connect" from "connected but no answer".
        trace = aiohttp.TraceConfig()

        async def mark_connected(_session: object, context: Any, _params: object) -> None:
            if isinstance(context.trace_request_ctx, dict):
                context.trace_request_ctx['connected'] = True

        trace.on_connection_create_end.append(mark_connected)
        trace.on_connection_reuseconn.append(mark_connected)

        self._session = aiohttp.ClientSession(
            trace_configs=[trace],
            # Concurrency is bounded by the worker pool and the per-host semaphores, so the pool itself is
            # unlimited: waiting for a pooled connection would otherwise eat into the request timeout.
            connector=aiohttp.TCPConnector(limit=0, ttl_dns_cache=300),
            timeout=aiohttp.ClientTimeout(total=self._cfg.timeout_secs, sock_connect=self._cfg.timeout_secs),
            headers={'User-Agent': self._cfg.user_agent, 'Accept': '*/*'},
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,  # never pick up proxy settings from the environment
            max_line_size=32768,
            max_field_size=32768,
        )
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    @staticmethod
    def _host_key(url: str) -> str:
        try:
            return urlsplit(url).netloc.lower()
        except ValueError:
            return ''

    def _host_semaphore(self, url: str) -> asyncio.Semaphore:
        host = self._host_key(url)
        semaphore = self._host_semaphores.get(host)
        if semaphore is None:
            semaphore = self._host_semaphores[host] = asyncio.Semaphore(self._cfg.max_concurrency_per_host)
        return semaphore

    async def _read_page(self, resp: aiohttp.ClientResponse, page_url: str) -> PageData:
        """Stream the body through the link extractor, never holding more than one chunk in memory."""
        page = PageData()
        media_type = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if media_type and media_type not in HTML_TYPES:
            page.notes.append(f'Not an HTML page (Content-Type: {media_type}); no links extracted.')
            return page

        try:
            decoder = codecs.getincrementaldecoder(resp.charset or 'utf-8')(errors='replace')
        except LookupError:
            decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        extractor = LinkExtractor(include_images=self._cfg.include_images)
        limit = self._cfg.max_page_bytes
        total = 0
        truncated = False
        try:
            async for chunk in resp.content.iter_chunked(_CHUNK):
                room = limit - total
                if len(chunk) > room:
                    chunk = chunk[:room]
                    truncated = True
                total += len(chunk)
                extractor.feed(decoder.decode(chunk))
                if truncated:
                    break
            if not truncated:
                extractor.close()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            message, _, _ = classify_exception(exc, self._cfg.timeout_secs)
            page.notes.append(f'Page body could not be read completely ({message}); links come from the part received.')
        except Exception as exc:  # noqa: BLE001 - a parser failure must not lose the links found so far
            page.notes.append(f'HTML could not be parsed completely ({type(exc).__name__}); links come from the part parsed.')
        if truncated:
            page.notes.append(
                f'Page is larger than the {limit} byte limit; only links in the first {limit} bytes were extracted.'
            )

        page.links, page.counts = resolve_links(extractor.raw_links, page_url=page_url, base_href=extractor.base_href)
        return page

    def _limit(self, method: str) -> float:
        """Seconds allowed for one request."""
        if method == 'HEAD':
            return min(self._cfg.timeout_secs, HEAD_TIMEOUT_CAP_SECS)
        return self._cfg.timeout_secs

    async def _send(self, method: str, url: str, *, want_page: bool) -> _Response:
        assert self._session is not None  # noqa: S101
        limit = self._limit(method)
        progress: dict[str, bool] = {}
        async with self._host_semaphore(url):
            started = time.perf_counter()
            try:
                async with self._session.request(
                    method,
                    url,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=limit, sock_connect=limit),
                    trace_request_ctx=progress,
                ) as resp:
                    headers_elapsed = time.perf_counter() - started
                    page = None
                    if want_page and method == 'GET' and 200 <= resp.status < 300:
                        page = await self._read_page(resp, url)
                    retry_after = _parse_int(resp.headers.get('Retry-After'))
                    result = _Response(
                        status=resp.status,
                        content_type=_clean(resp.headers.get('Content-Type')),
                        content_length=_parse_int(resp.headers.get('Content-Length')),
                        location=_clean(resp.headers.get('Location')),
                        retry_after=float(retry_after) if retry_after is not None else None,
                        elapsed=headers_elapsed,
                        page=page,
                    )
                    if method != 'HEAD':
                        # Only the status line and headers are needed: drop the connection instead of
                        # downloading the body.
                        resp.close()
                    return result
            except asyncio.TimeoutError as exc:
                if progress.get('connected'):
                    raise ResponseTimeout from exc
                raise

    async def _follow(self, url: str, method: str, *, want_page: bool) -> _Outcome:
        """One attempt: request `url`, following redirects by hand so that every hop is recorded."""
        cfg = self._cfg
        chain: list[dict[str, Any]] = []
        visited = {url}
        loop_url: str | None = None
        current = url
        elapsed = 0.0  # time to headers of the requests that count: redirect hops plus the final answer
        head_response: _Response | None = None  # an inconclusive HEAD answer for `current`, kept as a fallback

        while True:
            if method == 'HEAD' and self._host_key(current) in self._head_ignored_by:
                method = 'GET'
            try:
                response = await self._send(method, current, want_page=want_page)
            except Exception as exc:  # noqa: BLE001 - every request failure becomes a reported result
                limit = self._limit(method)
                message, retryable, try_get = classify_exception(exc, limit)
                if method == 'HEAD' and try_get:
                    # HEAD got no usable answer (dropped connection, garbage, or silence after connecting).
                    if isinstance(exc, ResponseTimeout):
                        self._head_ignored_by.add(self._host_key(current))
                    method = 'GET'
                    continue
                if head_response is not None:
                    # GET failed on the network, but HEAD did get an HTTP status for this URL: report that.
                    elapsed += head_response.elapsed
                    return _Outcome(method='HEAD', final_url=current, chain=chain, elapsed=elapsed, response=head_response)
                if isinstance(exc, asyncio.TimeoutError):
                    elapsed += limit
                return _Outcome(
                    method=method, final_url=current, chain=chain, elapsed=elapsed, error=message, retryable=retryable
                )

            # Many servers answer HEAD wrongly (405, 403, 501, 404, 400, 5xx...) while GET works: confirm with GET.
            if method == 'HEAD' and response.status >= 400 and response.status != 429:
                head_response = response
                method = 'GET'
                continue
            head_response = None
            elapsed += response.elapsed

            if response.status in REDIRECT_STATUSES and response.location:
                try:
                    target = urljoin(current, response.location.strip())
                except ValueError:
                    target = response.location.strip()
                chain.append({'url': current, 'status': response.status, 'location': target})
                if not cfg.follow_redirects:
                    return _Outcome(method=method, final_url=current, chain=chain, elapsed=elapsed, response=response)
                if not is_http_url(target):
                    return _Outcome(
                        method=method,
                        final_url=current,
                        chain=chain,
                        elapsed=elapsed,
                        response=response,
                        error=f'redirect_not_followed: target is not an http(s) URL ({_short(target, 120)})',
                    )
                if len(chain) > cfg.max_redirects:
                    looping = loop_url or (target if target in visited else None)
                    detail = f' (redirect loop: {_short(looping, 120)} repeats)' if looping else ''
                    return _Outcome(
                        method=method,
                        final_url=current,
                        chain=chain,
                        elapsed=elapsed,
                        response=response,
                        too_many_redirects=True,
                        error=f'too_many_redirects: stopped after following {cfg.max_redirects} redirects{detail}',
                    )
                if target in visited and loop_url is None:
                    loop_url = target
                visited.add(target)
                current = target
                continue

            return _Outcome(
                method=method,
                final_url=current,
                chain=chain,
                elapsed=elapsed,
                response=response,
                retryable=response.status in RETRY_STATUSES,
                retry_after=response.retry_after,
            )

    async def check(
        self,
        url: str,
        *,
        source_page: str | None = None,
        item_type: str = 'url',
        element: str | None = None,
        want_page: bool = False,
    ) -> tuple[dict[str, Any], PageData | None]:
        """Check one URL (with retries) and return its dataset item, plus page links when `want_page`."""
        if not is_http_url(url):
            return invalid_url_item(url, source_page=source_page, item_type=item_type, element=element), None

        cfg = self._cfg
        method = 'GET' if (want_page or not cfg.head_first) else 'HEAD'
        attempts = 0
        while True:
            attempts += 1
            outcome = await self._follow(url, method, want_page=want_page)
            if not outcome.retryable or attempts > cfg.retries:
                break
            if outcome.response is None:
                # No answer at all (timeout, dropped connection): the retry uses GET in case HEAD was the problem.
                method = 'GET'
            await asyncio.sleep(_backoff(attempts, outcome.retry_after))

        item = _item(
            url=url, source_page=source_page, item_type=item_type, element=element, outcome=outcome, attempts=attempts
        )
        page = outcome.response.page if outcome.response else None
        return item, page
