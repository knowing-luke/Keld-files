"""Bulk File Downloader - Apify Actor.

Downloads every URL the user supplies into the default key-value store and pushes one dataset
item per URL. One `result` event is charged per successfully stored file.

The Actor only touches the URLs given in the input. It does not crawl, use proxies or log in.
"""

from __future__ import annotations

import asyncio
import contextlib
import decimal
import errno
import hashlib
import json
import mimetypes
import os
import random
import re
import shutil
import tempfile
import time
import unicodedata
import warnings
import zipfile
from collections import deque
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import httpx2

from apify import Actor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# --------------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------------

EVENT_NAME = 'result'
"""Pay-per-event name charged once per successfully stored file."""

DATASET_ITEM_EVENT = 'apify-default-dataset-item'
"""Apify's own event, charged by the platform for every dataset item if the Actor's pricing includes it."""

OUTPUT_KEY = 'OUTPUT'
ZIP_KEY = 'ALL_FILES.zip'

CHUNK_SIZE = 64 * 1024
MAX_REDIRECTS = 10
MAX_URLS = 100_000
MAX_URL_LENGTH = 8192
MAX_URL_LIST_BYTES = 10 * 1024 * 1024
MAX_BACKOFF_SECS = 15.0
ZIP_DISK_RESERVE_BYTES = 16 * 1024 * 1024
USER_AGENT = 'Mozilla/5.0 (compatible; BulkFileDownloader/0.1; +https://apify.com)'

RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

DEFAULT_PATTERN = '{filename}'
PATTERN_PLACEHOLDERS = frozenset({'index', 'filename', 'name', 'ext', 'host', 'hash'})

# The characters Apify allows in key-value store keys (max 256 characters).
_KEY_FORBIDDEN = re.compile(r"[^a-zA-Z0-9!\-_.'()]")
_RESERVED_KEY_STEMS = frozenset({'input', 'output'})
_RESERVED_KEY_PREFIXES = ('apify_', 'crawlee_', 'sdk_', 'actor_')
_MAX_KEY_STEM = 180

_URL_IN_TEXT = re.compile(r'https?://[^\s"\'<>]+', re.IGNORECASE)
_CONTENT_TYPE_OK = re.compile(r'^[\w.+-]+/[\w.+-]+(\s*;[\x20-\x7e]*)?$')
_FILENAME_STAR = re.compile(r"filename\*\s*=\s*([\w!#$%&+\-^`{}~.]*)'[^']*'([^;]+)", re.IGNORECASE)

# Formats that are already compressed are stored in the ZIP without spending CPU on them again.
_COMPRESSED_EXTENSIONS = frozenset(
    {
        '.7z', '.aac', '.apk', '.avi', '.avif', '.br', '.bz2', '.docx', '.epub', '.flac', '.gif', '.gz',
        '.heic', '.jar', '.jpeg', '.jpg', '.m4a', '.m4v', '.mkv', '.mov', '.mp3', '.mp4', '.mpeg', '.mpg',
        '.odt', '.ogg', '.pdf', '.png', '.pptx', '.rar', '.tgz', '.webm', '.webp', '.woff', '.woff2',
        '.xlsx', '.xz', '.zip', '.zst',
    }
)  # fmt: skip


# The API client marks streamed uploads as experimental and says so on every run; keep user logs clean.
warnings.filterwarnings('ignore', message='Streaming a request body is experimental')


class InputError(ValueError):
    """The Actor input is invalid as a whole - the run fails before doing any work."""


class DownloadError(Exception):
    """A single download attempt failed."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        http_status: int | None = None,
        final_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.http_status = http_status
        self.final_url = final_url


# --------------------------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    entries: list[Any]
    pattern: str
    max_concurrency: int
    timeout_secs: int
    max_file_size_mb: int
    max_retries: int
    create_zip: bool

    @property
    def max_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024


def _int_field(raw: dict, name: str, default: int, minimum: int, maximum: int) -> int:
    value = raw.get(name)
    if value is None:
        return default
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f'"{name}" must be a whole number, got {value!r}.')
    if not minimum <= value <= maximum:
        raise InputError(f'"{name}" must be between {minimum} and {maximum}, got {value}.')
    return value


def _bool_field(raw: dict, name: str, default: bool) -> bool:
    value = raw.get(name)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise InputError(f'"{name}" must be true or false, got {value!r}.')
    return value


def _str_field(raw: dict, name: str, default: str) -> str:
    value = raw.get(name)
    if value is None:
        return default
    if not isinstance(value, str):
        raise InputError(f'"{name}" must be a text value, got {value!r}.')
    return value.strip() or default


def _list_field(raw: dict, name: str) -> list[Any]:
    value = raw.get(name)
    if value is None:
        raise InputError(f'"{name}" is required: provide a list of file URLs.')
    if not isinstance(value, list):
        raise InputError(f'"{name}" must be a list of URLs, got {type(value).__name__}.')
    if not value:
        raise InputError(f'"{name}" is empty: provide at least one file URL.')
    return value


def parse_input(raw: Any) -> Settings:
    """Validate the Actor input and return typed settings. Raises `InputError` with a clear message."""
    if raw is None:
        raise InputError('No input was provided. Provide "urls", a list of file URLs to download.')
    if not isinstance(raw, dict):
        raise InputError('The input must be a JSON object.')

    entries = _list_field(raw, 'urls')
    if len(entries) > MAX_URLS:
        raise InputError(f'"urls" has {len(entries)} entries, the maximum is {MAX_URLS}.')

    pattern = _str_field(raw, 'fileNamePattern', DEFAULT_PATTERN)
    if len(pattern) > 200:
        raise InputError('"fileNamePattern" is too long (maximum 200 characters).')
    unknown = sorted(set(re.findall(r'\{([^{}]*)\}', pattern)) - PATTERN_PLACEHOLDERS)
    if unknown:
        allowed = ', '.join('{' + name + '}' for name in sorted(PATTERN_PLACEHOLDERS))
        bad = ', '.join('{' + name + '}' for name in unknown)
        raise InputError(f'"fileNamePattern" uses unknown placeholder(s) {bad}. Allowed: {allowed}.')
    if '{' in re.sub(r'\{[^{}]*\}', '', pattern) or '}' in re.sub(r'\{[^{}]*\}', '', pattern):
        raise InputError('"fileNamePattern" has an unbalanced "{" or "}".')

    return Settings(
        entries=entries,
        pattern=pattern,
        max_concurrency=_int_field(raw, 'maxConcurrency', 10, 1, 50),
        timeout_secs=_int_field(raw, 'timeoutSecs', 60, 1, 3600),
        max_file_size_mb=_int_field(raw, 'maxFileSizeMb', 100, 1, 2000),
        max_retries=_int_field(raw, 'maxRetries', 2, 0, 10),
        create_zip=_bool_field(raw, 'createZip', False),
    )


def url_problem(url: Any) -> str | None:
    """Return why `url` cannot be downloaded, or None if it is a usable http(s) URL."""
    if not isinstance(url, str) or not url.strip():
        return 'Invalid URL: expected a non-empty text value.'
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        return f'Invalid URL: longer than {MAX_URL_LENGTH} characters.'
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        return 'Invalid URL: contains whitespace or control characters.'
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port
    except ValueError as exc:
        return f'Invalid URL: {exc}.'
    if parts.scheme.lower() not in ('http', 'https'):
        scheme = parts.scheme or 'none'
        return f'Unsupported URL scheme "{scheme}": only http:// and https:// URLs can be downloaded.'
    if not host:
        return 'Invalid URL: the host name is missing.'
    if parts.username or parts.password:
        return 'URLs with an embedded user name or password are not supported (this Actor does not log in).'
    return None


@dataclass
class Job:
    index: int
    """1-based position among the URLs to process."""

    ref: str
    """The URL exactly as it will be reported in the dataset item."""

    error: str | None = None
    """Set when the entry was rejected without any network request."""

    http_status: int | None = None


def _entry_ref(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()[:MAX_URL_LENGTH]
    try:
        return json.dumps(entry, ensure_ascii=False)[:500]
    except (TypeError, ValueError):
        return repr(entry)[:500]


async def expand_entries(entries: list[Any], client: httpx2.AsyncClient, settings: Settings) -> list[Job]:
    """Turn input entries (URL strings or request-list objects) into jobs, one per file URL."""
    jobs: list[Job] = []

    def add(ref: str, error: str | None = None, http_status: int | None = None) -> None:
        if len(jobs) >= MAX_URLS:
            raise InputError(f'The input expands to more than {MAX_URLS} URLs.')
        jobs.append(Job(index=len(jobs) + 1, ref=ref, error=error, http_status=http_status))

    for entry in entries:
        if isinstance(entry, str):
            add(_entry_ref(entry), url_problem(entry))
        elif isinstance(entry, dict) and isinstance(entry.get('url'), str):
            add(_entry_ref(entry['url']), url_problem(entry['url']))
        elif isinstance(entry, dict) and isinstance(entry.get('requestsFromUrl'), str):
            list_url = entry['requestsFromUrl'].strip()
            problem = url_problem(list_url)
            if problem:
                add(list_url[:MAX_URL_LENGTH], f'Could not load the URL list: {problem}')
                continue
            try:
                urls = await fetch_url_list(client, list_url, settings)
            except DownloadError as exc:
                add(list_url, f'Could not load the URL list: {exc.message}', exc.http_status)
                continue
            if not urls:
                add(list_url, 'The URL list contains no http(s) URLs.')
                continue
            Actor.log.info(f'Loaded {len(urls)} URL(s) from the list at {list_url}')
            for url in urls:
                add(url, url_problem(url))
        else:
            add(_entry_ref(entry), 'Invalid entry: expected a URL string or an object with a "url" field.')
    return jobs


async def fetch_url_list(client: httpx2.AsyncClient, list_url: str, settings: Settings) -> list[str]:
    """Download a user-supplied text file and return the http(s) URLs found in it."""
    chunks: list[bytes] = []
    total = 0
    try:
        async with asyncio.timeout(settings.timeout_secs):
            async with client.stream('GET', list_url) as response:
                if response.status_code != 200:
                    raise DownloadError(
                        f'HTTP {response.status_code} {response.reason_phrase}'.strip(),
                        retryable=False,
                        http_status=response.status_code,
                    )
                async for chunk in response.aiter_bytes(CHUNK_SIZE):
                    total += len(chunk)
                    if total > MAX_URL_LIST_BYTES:
                        raise DownloadError('the list is larger than 10 MB.', retryable=False)
                    chunks.append(chunk)
    except DownloadError:
        raise
    except TimeoutError:
        raise DownloadError(f'timed out after {settings.timeout_secs} s.', retryable=False) from None
    except (httpx2.HTTPError, httpx2.InvalidURL) as exc:
        raise DownloadError(f'{type(exc).__name__}: {exc}'.rstrip(': '), retryable=False) from None
    text = b''.join(chunks).decode('utf-8', errors='replace')
    return [match.rstrip('.,;)') for match in _URL_IN_TEXT.findall(text)]


# --------------------------------------------------------------------------------------------
# File names and keys
# --------------------------------------------------------------------------------------------


def _filename_from_content_disposition(value: str | None) -> str | None:
    if not value:
        return None
    # RFC 6266: the extended `filename*` parameter wins over the plain `filename`.
    star = _FILENAME_STAR.search(value)
    if star:
        charset = star.group(1) or 'utf-8'
        try:
            return unquote(star.group(2).strip().strip('"'), encoding=charset, errors='replace')
        except LookupError:
            return unquote(star.group(2).strip().strip('"'), errors='replace')
    message = Message()
    try:
        message['Content-Disposition'] = value
        name = message.get_filename()
    except Exception:  # noqa: BLE001 - a malformed header must never break a download
        return None
    return name if isinstance(name, str) else None


def _filename_from_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    name = unquote(path.rsplit('/', 1)[-1], errors='replace')
    return name or None


def sanitize_filename(name: str) -> str:
    """Make a file name safe to show and to save: no directories, no control characters."""
    name = unicodedata.normalize('NFC', name).replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    name = name.strip().strip('.').strip()
    if len(name) > 180:
        stem, ext = os.path.splitext(name)
        ext = ext[:20]
        name = stem[: 180 - len(ext)] + ext
    return name


def detect_filename(
    *, content_disposition: str | None, final_url: str | None, url: str, content_type: str | None
) -> str:
    """File name from Content-Disposition, else the final URL path, else the original URL path."""
    name = ''
    for candidate in (
        _filename_from_content_disposition(content_disposition),
        _filename_from_url(final_url),
        _filename_from_url(url),
    ):
        if candidate:
            name = sanitize_filename(candidate)
            if name:
                break
    name = name or 'file'
    if not os.path.splitext(name)[1] and content_type:
        mime = content_type.split(';', 1)[0].strip().lower()
        if mime and mime != 'application/octet-stream':
            name += mimetypes.guess_extension(mime) or ''
    return name


def render_pattern(pattern: str, *, index: int, total: int, filename: str, url: str, sha256: str) -> str:
    stem, ext = os.path.splitext(filename)
    try:
        host = urlsplit(url).hostname or 'unknown-host'
    except ValueError:
        host = 'unknown-host'
    values = {
        'index': str(index).zfill(max(4, len(str(total)))),
        'filename': filename,
        'name': stem,
        'ext': ext,
        'host': host,
        'hash': sha256[:12],
    }
    return re.sub(r'\{([^{}]*)\}', lambda match: values.get(match.group(1), ''), pattern)


def to_key(name: str) -> str:
    """Convert an output name to a valid key-value store key (not yet unique)."""
    stem, ext = os.path.splitext(name.replace('\\', '/').rsplit('/', 1)[-1])

    def clean(text: str) -> str:
        text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')
        return re.sub(r'_+', '_', _KEY_FORBIDDEN.sub('_', text))

    stem = clean(stem).strip('._')[:_MAX_KEY_STEM].strip('._') or 'file'
    ext = re.sub(r'[^a-zA-Z0-9]', '', clean(ext))[:16]
    key = f'{stem}.{ext}' if ext else stem
    lowered = key.lower()
    if lowered.split('.', 1)[0] in _RESERVED_KEY_STEMS or lowered.startswith(_RESERVED_KEY_PREFIXES):
        key = f'file-{key}'
    if lowered == ZIP_KEY.lower():
        key = f'file-{key}'
    return key


class KeyRegistry:
    """Hands out keys that never collide, compared case-insensitively."""

    def __init__(self) -> None:
        self._used: set[str] = {ZIP_KEY.lower(), OUTPUT_KEY.lower(), 'input'}

    def reserve(self, key: str) -> None:
        self._used.add(key.lower())

    def assign(self, name: str) -> str:
        key = to_key(name)
        stem, ext = os.path.splitext(key)
        candidate = key
        counter = 1
        while candidate.lower() in self._used:
            counter += 1
            candidate = f'{stem}-{counter}{ext}'
        self._used.add(candidate.lower())
        return candidate

    def release(self, key: str) -> None:
        self._used.discard(key.lower())


# --------------------------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------------------------


@dataclass
class Fetched:
    final_url: str
    http_status: int
    content_type: str | None
    content_disposition: str | None
    size_bytes: int
    sha256: str


def _size_error(settings: Settings, detail: str) -> str:
    return f'File is larger than the {settings.max_file_size_mb} MB limit ({detail}). It was not downloaded.'


async def fetch_once(client: httpx2.AsyncClient, url: str, dest: Path, settings: Settings) -> Fetched:
    """One download attempt, streamed to `dest`. The size cap is enforced while streaming."""
    http_status: int | None = None
    final_url: str | None = None

    def fail(message: str, *, retryable: bool) -> DownloadError:
        return DownloadError(message, retryable=retryable, http_status=http_status, final_url=final_url)

    try:
        async with asyncio.timeout(settings.timeout_secs):
            async with client.stream('GET', url) as response:
                http_status = response.status_code
                final_url = str(response.url)
                if http_status in RETRYABLE_STATUS:
                    raise fail(f'HTTP {http_status} {response.reason_phrase}'.strip(), retryable=True)
                if not 200 <= http_status < 300:
                    raise fail(f'HTTP {http_status} {response.reason_phrase}'.strip(), retryable=False)

                encoding = (response.headers.get('content-encoding') or 'identity').strip().lower()
                declared = response.headers.get('content-length')
                if encoding == 'identity' and declared and declared.strip().isdigit():
                    declared_bytes = int(declared)
                    if declared_bytes > settings.max_bytes:
                        raise fail(_size_error(settings, f'Content-Length is {declared_bytes} bytes'), retryable=False)

                digest = hashlib.sha256()
                size = 0
                with dest.open('wb') as file:
                    async for chunk in response.aiter_bytes(CHUNK_SIZE):
                        size += len(chunk)
                        if size > settings.max_bytes:
                            raise fail(_size_error(settings, f'stopped after {size} bytes'), retryable=False)
                        digest.update(chunk)
                        file.write(chunk)

                return Fetched(
                    final_url=final_url,
                    http_status=http_status,
                    content_type=response.headers.get('content-type'),
                    content_disposition=response.headers.get('content-disposition'),
                    size_bytes=size,
                    sha256=digest.hexdigest(),
                )
    except DownloadError:
        raise
    except (TimeoutError, httpx2.TimeoutException):
        raise fail(f'Timed out after {settings.timeout_secs} s', retryable=True) from None
    except httpx2.TooManyRedirects:
        raise fail(f'Too many redirects (more than {MAX_REDIRECTS})', retryable=False) from None
    except httpx2.UnsupportedProtocol as exc:
        raise fail(f'Redirected to an unsupported URL: {exc}', retryable=False) from None
    except httpx2.InvalidURL as exc:
        raise fail(f'Invalid URL: {exc}', retryable=False) from None
    except httpx2.DecodingError as exc:
        raise fail(f'Could not decode the response body: {exc}', retryable=False) from None
    except httpx2.TransportError as exc:
        detail = str(exc) or 'connection failed'
        if 'CERTIFICATE_VERIFY_FAILED' in detail:
            raise fail(f"The server's TLS certificate could not be verified: {detail}", retryable=False) from None
        raise fail(f'Network error ({type(exc).__name__}): {detail}', retryable=True) from None
    except httpx2.HTTPError as exc:
        raise fail(f'HTTP client error ({type(exc).__name__}): {exc}', retryable=False) from None
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            # Retryable: other downloads finishing in the meantime free their temporary files.
            raise fail(
                'Not enough disk space to download this file. Run the Actor with more memory '
                '(disk space grows with memory) or lower the concurrency.',
                retryable=True,
            ) from None
        raise fail(f'Could not write the file to disk: {exc}', retryable=False) from None


async def download(client: httpx2.AsyncClient, url: str, dest: Path, settings: Settings) -> Fetched:
    """Download with retries and exponential backoff for transient errors."""
    attempt = 0
    while True:
        try:
            return await fetch_once(client, url, dest, settings)
        except DownloadError as exc:
            dest.unlink(missing_ok=True)  # never keep a partial file around
            if not exc.retryable or attempt >= settings.max_retries:
                if attempt:
                    exc.message = f'{exc.message} (after {attempt + 1} attempts)'
                raise
            delay = min(MAX_BACKOFF_SECS, float(2**attempt)) + random.uniform(0, 0.5)  # noqa: S311
            Actor.log.debug(f'Attempt {attempt + 1} failed for {url}: {exc.message}. Retrying in {delay:.1f} s.')
            await asyncio.sleep(delay)
            attempt += 1


# --------------------------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------------------------


def normalize_content_type(header: str | None, filename: str) -> str:
    """A content type the storage API will accept: the server's, else guessed from the name."""
    if header:
        header = header.strip()
        if len(header) <= 200 and _CONTENT_TYPE_OK.match(header):
            return header
    return mimetypes.guess_type(filename)[0] or 'application/octet-stream'


async def store_file(kvs: Any, key: str, path: Path, content_type: str, *, streamed: bool) -> None:
    """Save a file from disk into the key-value store.

    On the Apify platform the open file is handed to the API client, which uploads it in chunks
    without loading it into memory. The local file-system storage only accepts bytes.
    """
    if streamed:
        with path.open('rb') as file:
            await kvs.set_value(key, file, content_type=content_type)
        return
    data = await asyncio.to_thread(path.read_bytes)
    # The local storage client would re-serialize bytes it is told are JSON, so keep them opaque.
    local_type = 'application/octet-stream' if 'application/json' in content_type else content_type
    await kvs.set_value(key, data, content_type=local_type)


async def copy_record_to_file(kvs: Any, key: str, dest: Path) -> None:
    """Write the raw bytes of a stored record to `dest` (used to rebuild the ZIP after a restart)."""
    if Actor.is_at_home():
        store_id = Actor.configuration.default_key_value_store_id
        if not store_id:
            raise RuntimeError('the default key-value store ID is not known')
        async with Actor.apify_client.key_value_store(store_id).stream_record(key) as record:
            if record is None:
                raise FileNotFoundError(f'record "{key}" does not exist')
            with dest.open('wb') as file:
                async for chunk in record['value'].aiter_bytes():
                    file.write(chunk)
        return
    url = await kvs.get_public_url(key)
    source = Path(unquote(urlsplit(url).path))
    await asyncio.to_thread(shutil.copyfile, source, dest)


class ZipBuilder:
    """Builds one ZIP on disk, file by file, so memory use stays flat."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.names: set[str] = set()
        self.error: str | None = None
        self._zip: zipfile.ZipFile | None = zipfile.ZipFile(path, 'w', allowZip64=True)
        self._lock = asyncio.Lock()

    async def add(self, name: str, source: Path) -> None:
        async with self._lock:
            if self.error or self._zip is None or name in self.names:
                return
            try:
                await asyncio.to_thread(self._add, name, source)
                self.names.add(name)
            except Exception as exc:  # noqa: BLE001 - the ZIP is optional, the run must go on
                self.abort(f'Could not build the ZIP: {exc}')

    def _add(self, name: str, source: Path) -> None:
        assert self._zip is not None  # noqa: S101
        size = source.stat().st_size
        free = shutil.disk_usage(self.path.parent).free
        if free < size + ZIP_DISK_RESERVE_BYTES:
            raise OSError(
                errno.ENOSPC,
                'not enough disk space. Run the Actor with more memory (disk space grows with memory)',
            )
        stored = os.path.splitext(name)[1].lower() in _COMPRESSED_EXTENSIONS
        self._zip.write(
            source,
            arcname=name,
            compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED,
            compresslevel=None if stored else 1,
        )

    def abort(self, message: str) -> None:
        self.error = message
        Actor.log.warning(f'{message}. The individual files are not affected.')
        with contextlib.suppress(Exception):
            if self._zip is not None:
                self._zip.close()
        self._zip = None
        self.path.unlink(missing_ok=True)

    async def close(self) -> None:
        async with self._lock:
            if self._zip is None:
                return
            try:
                await asyncio.to_thread(self._zip.close)
            except Exception as exc:  # noqa: BLE001
                self.abort(f'Could not finish the ZIP: {exc}')
            self._zip = None


# --------------------------------------------------------------------------------------------
# Charging
# --------------------------------------------------------------------------------------------


class Scheduler:
    """Hands out jobs to workers and never starts more downloads than the user's budget can pay for."""

    def __init__(self, jobs: list[Job], *, is_pay_per_event: bool) -> None:
        self._pending: deque[Job] = deque(jobs)
        self._in_flight = 0
        self._condition = asyncio.Condition()
        self._is_pay_per_event = is_pay_per_event
        self.limit_reached = False

    @staticmethod
    def result_cost() -> decimal.Decimal:
        """What one successful file costs the user: the `result` event plus Apify's per-item event, if priced."""
        prices = Actor.get_charging_manager().get_pricing_info().per_event_prices
        # Same rule as the SDK: an event without a configured price is free on the platform and
        # costs $1 in local pay-per-event test mode.
        unknown = decimal.Decimal(0) if Actor.is_at_home() else decimal.Decimal(1)
        return prices.get(EVENT_NAME, unknown) + prices.get(DATASET_ITEM_EVENT, unknown)

    def affordable(self, count: int) -> int:
        """How many of `count` results the rest of the user's budget pays for in full."""
        if not self._is_pay_per_event:
            return count
        cost = self.result_cost()
        if cost <= 0:
            return count
        manager = Actor.get_charging_manager()
        left = manager.get_max_total_charge_usd() - manager.calculate_total_charged_amount()
        if not left.is_finite():
            return count
        return max(0, min(count, int(left // cost)))

    async def next_job(self) -> Job | None:
        async with self._condition:
            while True:
                if self.limit_reached or not self._pending:
                    return None
                wanted = self._in_flight + 1
                if self.affordable(wanted) >= wanted:
                    self._in_flight += 1
                    return self._pending.popleft()
                if self._in_flight == 0:
                    self.limit_reached = True
                    self._condition.notify_all()
                    return None
                await self._condition.wait()

    async def job_finished(self) -> None:
        async with self._condition:
            self._in_flight -= 1
            self._condition.notify_all()

    async def stop_for_limit(self, unprocessed: Job | None = None) -> None:
        async with self._condition:
            if unprocessed is not None:
                self._pending.appendleft(unprocessed)
            self.limit_reached = True
            self._condition.notify_all()

    def remaining(self) -> list[Job]:
        return list(self._pending)


# --------------------------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------------------------


def make_item(
    url: str,
    *,
    status: str,
    final_url: str | None = None,
    http_status: int | None = None,
    content_type: str | None = None,
    size_bytes: int | None = None,
    sha256: str | None = None,
    key: str | None = None,
    record_url: str | None = None,
    filename: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """One dataset item. Every item has the same fields; unknown values are null."""
    return {
        'url': url,
        'final_url': final_url,
        'status': status,
        'http_status': http_status,
        'content_type': content_type,
        'size_bytes': size_bytes,
        'sha256': sha256,
        'key': key,
        'record_url': record_url,
        'filename': filename,
        'error': error[:1000] if error else None,
    }


class Run:
    def __init__(self, settings: Settings, jobs: list[Job], kvs: Any, tmp_dir: Path, state: Any) -> None:
        self.settings = settings
        self.jobs = jobs
        self.total = len(jobs)
        self.kvs = kvs
        self.tmp_dir = tmp_dir
        self.streamed_uploads = Actor.is_at_home()
        self.is_pay_per_event = Actor.get_charging_manager().get_pricing_info().is_pay_per_event
        self.keys = KeyRegistry()
        self.zip = ZipBuilder(tmp_dir / 'bundle.zip') if settings.create_zip else None
        self.local_upload_lock = asyncio.Lock()
        self.push_lock = asyncio.Lock()
        self.public_url_warned = False
        self.started = time.monotonic()
        self.progress_every = 10 if self.total <= 200 else 50

        # Finished work, kept in the Actor state so a migrated or restarted run does not download,
        # push and charge the same files again. Maps job index -> [key or None, size in bytes].
        self.done: dict[str, list[Any]] = state['done']
        self.ok = 0
        self.failed = 0
        self.total_bytes = 0
        for key, size in self.done.values():
            if key:
                self.keys.reserve(key)
                self.ok += 1
                self.total_bytes += int(size or 0)
            else:
                self.failed += 1
        self.resumed = len(self.done)
        todo = [job for job in jobs if str(job.index) not in self.done]
        self.scheduler = Scheduler(todo, is_pay_per_event=self.is_pay_per_event)
        if self.is_pay_per_event and Actor.is_at_home():
            prices = Actor.get_charging_manager().get_pricing_info().per_event_prices
            if EVENT_NAME not in prices:
                Actor.log.warning(
                    f'Pay-per-event is active, but this Actor has no flat price for the "{EVENT_NAME}" event. '
                    'Downloaded files will not be charged until the event is added to the Actor pricing.'
                )

    # -- bookkeeping -----------------------------------------------------------------------

    async def _record(self, job: Job, key: str | None, size: int) -> None:
        self.done[str(job.index)] = [key, size]
        if key:
            self.ok += 1
            self.total_bytes += size
        else:
            self.failed += 1
        finished = self.ok + self.failed
        if finished % self.progress_every == 0 or finished == self.total:
            elapsed = time.monotonic() - self.started
            progress = f'{finished}/{self.total} URLs done ({self.ok} downloaded, {self.failed} failed)'
            Actor.log.info(f'Progress: {progress} in {elapsed:.1f} s')
            if finished != self.total:
                with contextlib.suppress(Exception):  # the status message is cosmetic
                    await Actor.set_status_message(progress)

    @contextlib.asynccontextmanager
    async def _charging_section(self) -> AsyncIterator[None]:
        """In pay-per-event runs, dataset pushes happen one at a time, so a budget check stays true until the push."""
        if not self.is_pay_per_event:
            yield
            return
        async with self.push_lock:
            yield

    async def _push_error(self, job: Job, message: str, **fields: Any) -> None:
        Actor.log.warning(f'Failed: {job.ref} - {message}')
        async with self._charging_section():
            await Actor.push_data(make_item(job.ref, status='error', error=message, **fields))
        await self._record(job, None, 0)

    async def _public_url(self, key: str) -> str | None:
        try:
            return await self.kvs.get_public_url(key)
        except Exception as exc:  # noqa: BLE001 - the file is stored, only the link is missing
            if not self.public_url_warned:
                self.public_url_warned = True
                Actor.log.warning(f'Could not create public record URLs, "record_url" will be empty: {exc}')
            return None

    async def _store(self, key: str, path: Path, content_type: str) -> None:
        if self.streamed_uploads:
            try:
                await store_file(self.kvs, key, path, content_type, streamed=True)
            except TypeError as exc:
                # The installed API client cannot stream this value - fall back to an in-memory upload.
                Actor.log.warning(f'Streamed upload is not available ({exc}); uploading from memory instead.')
                self.streamed_uploads = False
            else:
                return
        async with self.local_upload_lock:
            await store_file(self.kvs, key, path, content_type, streamed=False)

    # -- one URL ---------------------------------------------------------------------------

    async def process(self, job: Job, client: httpx2.AsyncClient) -> None:
        if job.error:
            await self._push_error(job, job.error, http_status=job.http_status)
            return

        settings = self.settings
        part = self.tmp_dir / f'{job.index}.part'
        try:
            try:
                fetched = await download(client, job.ref, part, settings)
            except DownloadError as exc:
                await self._push_error(job, exc.message, http_status=exc.http_status, final_url=exc.final_url)
                return

            filename = detect_filename(
                content_disposition=fetched.content_disposition,
                final_url=fetched.final_url,
                url=job.ref,
                content_type=fetched.content_type,
            )
            content_type = normalize_content_type(fetched.content_type, filename)
            key = self.keys.assign(
                render_pattern(
                    settings.pattern,
                    index=job.index,
                    total=self.total,
                    filename=filename,
                    url=fetched.final_url,
                    sha256=fetched.sha256,
                )
            )
            common: dict[str, Any] = {
                'final_url': fetched.final_url,
                'http_status': fetched.http_status,
                'content_type': content_type,
                'filename': filename,
            }

            try:
                try:
                    await self._store(key, part, content_type)
                except Exception as exc:
                    # If the storage API refuses the record because of its content type (for example a body
                    # that is not what the server's Content-Type claims), keep the file as generic binary.
                    rejected = getattr(exc, 'status_code', None) in (400, 415)
                    if not rejected or content_type == 'application/octet-stream':
                        raise
                    Actor.log.warning(f'Storing {key} as {content_type} was rejected ({exc}); storing it as binary.')
                    content_type = common['content_type'] = 'application/octet-stream'
                    await self._store(key, part, content_type)
            except Exception as exc:  # noqa: BLE001 - report the storage failure for this URL and carry on
                self.keys.release(key)
                await self._push_error(job, f'Could not store the file: {type(exc).__name__}: {exc}', **common)
                return
            record_url = await self._public_url(key)

            item = make_item(
                job.ref,
                status='ok',
                size_bytes=fetched.size_bytes,
                sha256=fetched.sha256,
                key=key,
                record_url=record_url,
                **common,
            )
            async with self._charging_section():
                if self.scheduler.affordable(1) < 1:
                    # The budget ran out while this file was downloading. Do not hand over unpaid work.
                    with contextlib.suppress(Exception):
                        await self.kvs.delete_value(key)
                    self.keys.release(key)
                    await self.scheduler.stop_for_limit(job)
                    return
                # The file is stored and reachable, so it is charged now - one `result` event per file.
                charge = await Actor.push_data(
                    item, charged_event_name=EVENT_NAME if self.is_pay_per_event else None
                )
            if self.zip is not None:
                await self.zip.add(key, part)
            await self._record(job, key, fetched.size_bytes)
            if self.is_pay_per_event and charge.event_charge_limit_reached:
                await self.scheduler.stop_for_limit()
        finally:
            part.unlink(missing_ok=True)

    async def worker(self, client: httpx2.AsyncClient) -> None:
        while True:
            job = await self.scheduler.next_job()
            if job is None:
                return
            try:
                await self.process(job, client)
            except Exception as exc:  # noqa: BLE001 - one URL must never take the whole run down
                Actor.log.exception(f'Unexpected error while processing {job.ref}')
                if str(job.index) not in self.done:
                    with contextlib.suppress(Exception):
                        await self._push_error(job, f'Unexpected error: {type(exc).__name__}: {exc}')
            finally:
                await self.scheduler.job_finished()

    # -- finishing -------------------------------------------------------------------------

    async def finish_zip(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            'zip_key': None,
            'zip_url': None,
            'zip_size_bytes': None,
            'zip_file_count': None,
            'zip_error': None,
        }
        if self.zip is None:
            return result

        # Files stored before a restart are no longer on this container's disk: read them back.
        missing = [key for key, _size in self.done.values() if key and key not in self.zip.names]
        for position, key in enumerate(missing):
            if self.zip.error:
                break
            copy = self.tmp_dir / f'restored-{position}.part'
            try:
                await copy_record_to_file(self.kvs, key, copy)
                await self.zip.add(key, copy)
            except Exception as exc:  # noqa: BLE001
                self.zip.abort(f'Could not read the stored file "{key}" back for the ZIP: {exc}')
            finally:
                copy.unlink(missing_ok=True)

        await self.zip.close()
        if self.zip.error:
            result['zip_error'] = self.zip.error
            return result
        if not self.zip.names:
            self.zip.path.unlink(missing_ok=True)
            result['zip_error'] = 'No file was downloaded successfully, so no ZIP was created.'
            return result

        try:
            await self._store(ZIP_KEY, self.zip.path, 'application/zip')
        except Exception as exc:  # noqa: BLE001
            result['zip_error'] = f'Could not store the ZIP: {type(exc).__name__}: {exc}'
            Actor.log.warning(f'{result["zip_error"]}. The individual files are not affected.')
            return result
        result.update(
            zip_key=ZIP_KEY,
            zip_url=await self._public_url(ZIP_KEY),
            zip_size_bytes=self.zip.path.stat().st_size,
            zip_file_count=len(self.zip.names),
        )
        Actor.log.info(f'Stored {ZIP_KEY} with {len(self.zip.names)} file(s), {result["zip_size_bytes"]} bytes')
        return result

    async def execute(self, client: httpx2.AsyncClient) -> dict[str, Any]:
        if self.resumed:
            Actor.log.info(f'Resuming: {self.resumed} of {self.total} URLs were finished before a restart.')
        worker_count = min(self.settings.max_concurrency, max(1, self.total - self.resumed))
        await asyncio.gather(*(self.worker(client) for _ in range(worker_count)))

        not_processed = self.scheduler.remaining()
        if self.scheduler.limit_reached and not_processed:
            Actor.log.warning(
                f'Charge limit reached: the maximum cost set for this run does not cover more files. Stopping. '
                f'{len(not_processed)} URL(s) were not processed.'
            )
            message = 'Not processed: the maximum charge limit set for this run was reached.'
            items = [make_item(job.ref, status='error', error=message) for job in not_processed]
            try:
                for start in range(0, len(items), 500):
                    await Actor.push_data(items[start : start + 500])
            except Exception as exc:  # noqa: BLE001 - the run is ending; say what is missing and finish cleanly
                Actor.log.warning(f'Could not push dataset items for the URLs that were not processed: {exc}')

        summary: dict[str, Any] = {
            'total': self.total,
            'ok': self.ok,
            'failed': self.failed,
            'not_processed': len(not_processed),
            'total_bytes': self.total_bytes,
            'charge_limit_reached': self.scheduler.limit_reached,
        }
        summary.update(await self.finish_zip())
        await Actor.set_value(OUTPUT_KEY, summary)
        return summary


def jobs_fingerprint(jobs: list[Job]) -> str:
    digest = hashlib.sha256()
    for job in jobs:
        digest.update(job.ref.encode('utf-8', 'replace'))
        digest.update(b'\n')
    return digest.hexdigest()


async def main() -> None:
    async with Actor:
        try:
            settings = parse_input(await Actor.get_input())
        except InputError as exc:
            Actor.log.error(f'Invalid input: {exc}')
            await Actor.fail(status_message=f'Invalid input: {exc}')
            return

        tmp_dir = Path(tempfile.mkdtemp(prefix='bulk-file-downloader-'))
        try:
            async with httpx2.AsyncClient(
                follow_redirects=True,
                max_redirects=MAX_REDIRECTS,
                timeout=httpx2.Timeout(settings.timeout_secs, pool=None),
                limits=httpx2.Limits(
                    max_connections=settings.max_concurrency + 2,
                    max_keepalive_connections=settings.max_concurrency,
                ),
                headers={'User-Agent': USER_AGENT, 'Accept': '*/*', 'Accept-Encoding': 'identity'},
                trust_env=False,  # never pick up proxy settings from the environment
            ) as client:
                try:
                    jobs = await expand_entries(settings.entries, client, settings)
                except InputError as exc:
                    Actor.log.error(f'Invalid input: {exc}')
                    await Actor.fail(status_message=f'Invalid input: {exc}')
                    return

                state = await Actor.use_state({'fingerprint': None, 'done': {}})
                fingerprint = jobs_fingerprint(jobs)
                if state.get('fingerprint') != fingerprint or not isinstance(state.get('done'), dict):
                    state['fingerprint'] = fingerprint
                    state['done'] = {}

                Actor.log.info(
                    f'Downloading {len(jobs)} URL(s): concurrency {settings.max_concurrency}, '
                    f'timeout {settings.timeout_secs} s, max size {settings.max_file_size_mb} MB, '
                    f'retries {settings.max_retries}, ZIP {"on" if settings.create_zip else "off"}'
                )
                kvs = await Actor.open_key_value_store()
                run = Run(settings, jobs, kvs, tmp_dir, state)
                summary = await run.execute(client)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        message = f'Downloaded {summary["ok"]} of {summary["total"]} file(s), {summary["failed"]} failed'
        if summary['not_processed']:
            message += f', {summary["not_processed"]} not processed (charge limit reached)'
        if summary['zip_key']:
            message += f', ZIP stored as {summary["zip_key"]}'
        elif summary['zip_error']:
            message += f'. ZIP not created: {summary["zip_error"]}'
        Actor.log.info(message)

        # Total failure exits non-zero. Stopping because the user's charge limit was reached is not a failure.
        if summary['ok'] == 0 and summary['failed'] > 0 and not summary['charge_limit_reached']:
            await Actor.fail(status_message=f'All downloads failed. {message}')
            return
        await Actor.set_status_message(message)
