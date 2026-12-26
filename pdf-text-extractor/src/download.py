"""Streaming, size-capped PDF download with retries.

The body is written to a file in chunks; it is never held in memory as a whole. The download is refused as
soon as it is known not to be a PDF (no `%PDF-` marker in the first kilobyte) or to be larger than the cap.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

import httpx2

USER_AGENT = 'pdf-text-extractor/0.1 (Apify Actor; +https://apify.com)'
CHUNK_BYTES = 64 * 1024
MAX_REDIRECTS = 10
# Attempts in total, including the first one.
MAX_ATTEMPTS = 3
MAX_ATTEMPTS_AFTER_TIMEOUT = 2
BACKOFF_BASE_SECS = 1.0
BACKOFF_MAX_SECS = 20.0
TRANSIENT_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
# The PDF header may be preceded by a little junk; readers accept it within the first 1024 bytes.
PDF_MAGIC = b'%PDF-'
PDF_MAGIC_WINDOW = 1024


class DownloadError(Exception):
    """A download failed. `transient` errors are retried, `timed_out` ones at most once."""

    def __init__(self, message: str, *, transient: bool = False, timed_out: bool = False,
                 retry_after: float | None = None) -> None:
        super().__init__(message)
        self.transient = transient
        self.timed_out = timed_out
        self.retry_after = retry_after


@dataclass(frozen=True)
class Download:
    size_bytes: int
    content_type: str | None
    attempts: int


def create_client(timeout_secs: float, max_concurrency: int) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        follow_redirects=True,
        max_redirects=MAX_REDIRECTS,
        timeout=httpx2.Timeout(timeout_secs),
        limits=httpx2.Limits(max_connections=max_concurrency, max_keepalive_connections=max_concurrency),
        headers={'User-Agent': USER_AGENT, 'Accept': 'application/pdf,*/*;q=0.8'},
        # No proxies, no .netrc credentials, no environment-driven behaviour.
        trust_env=False,
    )


def _status_text(code: int) -> str:
    try:
        return f'HTTP {code} {HTTPStatus(code).phrase}'
    except ValueError:
        return f'HTTP {code}'


def _megabytes(size: int) -> str:
    return f'{size / (1024 * 1024):.1f} MB'


def _retry_after(response: httpx2.Response) -> float | None:
    value = response.headers.get('retry-after', '').strip()
    return float(value) if value.isdigit() else None


async def _download_once(client: httpx2.AsyncClient, url: str, dest: Path, max_bytes: int) -> tuple[int, str | None]:
    async with client.stream('GET', url) as response:
        code = response.status_code
        if code in TRANSIENT_STATUS_CODES:
            raise DownloadError(_status_text(code), transient=True, retry_after=_retry_after(response))
        if not 200 <= code < 300:
            raise DownloadError(_status_text(code))

        content_type = response.headers.get('content-type')
        media_type = (content_type or '').split(';')[0].strip().lower() or None
        limit_text = f'the {_megabytes(max_bytes)} limit (maxFileSizeMb)'

        declared = response.headers.get('content-length', '')
        if declared.isdigit() and 'content-encoding' not in response.headers and int(declared) > max_bytes:
            raise DownloadError(f'File is too large: {_megabytes(int(declared))} exceeds {limit_text}')

        size = 0
        head = b''
        head_checked = False
        with dest.open('wb') as handle:
            async for chunk in response.aiter_bytes(CHUNK_BYTES):
                size += len(chunk)
                if size > max_bytes:
                    raise DownloadError(f'File is too large: download stopped after it exceeded {limit_text}')
                if not head_checked:
                    head += chunk[:PDF_MAGIC_WINDOW]
                    if len(head) >= PDF_MAGIC_WINDOW:
                        head_checked = True
                        if PDF_MAGIC not in head[:PDF_MAGIC_WINDOW]:
                            raise DownloadError(_not_a_pdf(media_type))
                handle.write(chunk)
        if size == 0:
            raise DownloadError('The server returned an empty response')
        if not head_checked and PDF_MAGIC not in head:
            raise DownloadError(_not_a_pdf(media_type))
        return size, media_type


def _not_a_pdf(media_type: str | None) -> str:
    described = f'content type {media_type}' if media_type else 'no content type'
    return f'Not a PDF: the response does not start with a %PDF header ({described})'


async def download_pdf(
    client: httpx2.AsyncClient, url: str, dest: Path, *, max_bytes: int, timeout_secs: float, log=None,
) -> Download:
    """Download `url` to `dest`. Raises DownloadError with a message meant for the user."""
    attempt = 0
    while True:
        attempt += 1
        try:
            try:
                async with asyncio.timeout(timeout_secs):
                    size, media_type = await _download_once(client, url, dest, max_bytes)
                return Download(size_bytes=size, content_type=media_type, attempts=attempt)
            except DownloadError:
                raise
            except (TimeoutError, httpx2.TimeoutException) as exc:
                raise DownloadError(
                    f'Download timed out after {timeout_secs:g} s (timeoutSecs)', transient=True, timed_out=True,
                ) from exc
            except httpx2.TooManyRedirects as exc:
                raise DownloadError(f'Too many redirects (more than {MAX_REDIRECTS})') from exc
            except (httpx2.UnsupportedProtocol, httpx2.InvalidURL, httpx2.LocalProtocolError) as exc:
                raise DownloadError(f'URL cannot be fetched: {exc}') from exc
            except httpx2.DecodingError as exc:
                raise DownloadError(f'Response body could not be decoded: {exc}') from exc
            except httpx2.TransportError as exc:
                detail = str(exc) or type(exc).__name__
                raise DownloadError(f'Network error: {detail}', transient=True) from exc
            except httpx2.HTTPError as exc:
                raise DownloadError(f'HTTP client error: {exc or type(exc).__name__}') from exc
            except OSError as exc:
                # Typically a full disk: the run's disk is twice its memory, shared by all parallel downloads.
                raise DownloadError(f'Could not save the downloaded file: {exc}') from exc
        except DownloadError as error:
            dest.unlink(missing_ok=True)
            max_attempts = MAX_ATTEMPTS_AFTER_TIMEOUT if error.timed_out else MAX_ATTEMPTS
            if not error.transient or attempt >= max_attempts:
                if attempt > 1:
                    raise DownloadError(f'{error} (after {attempt} attempts)') from error
                raise
            delay = min(BACKOFF_MAX_SECS, BACKOFF_BASE_SECS * 2 ** (attempt - 1)) * random.uniform(0.75, 1.25)
            if error.retry_after is not None:
                delay = min(BACKOFF_MAX_SECS, max(delay, error.retry_after))
            if log is not None:
                log.info(f'Retrying {url} in {delay:.1f} s (attempt {attempt} failed: {error})')
            await asyncio.sleep(delay)
