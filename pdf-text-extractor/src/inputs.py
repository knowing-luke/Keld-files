"""Input parsing and validation. Pure functions, no I/O.

Every input field is read through `_field(raw, '<name>')` so that the self-test can check the code against
`.actor/input_schema.json`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

OUTPUT_FORMATS = ('text', 'markdown')

# Bounds; the same numbers appear in .actor/input_schema.json.
MAX_FILE_SIZE_MB_RANGE = (1, 500)
MAX_PAGES_RANGE = (1, 10000)
TIMEOUT_SECS_RANGE = (1, 600)
MAX_CONCURRENCY_RANGE = (1, 20)

_RANGE_PART = re.compile(r'^(\d+)(?:\s*-\s*(\d*))?$')


class InputError(ValueError):
    """The Actor input is invalid; the message is shown to the user."""


@dataclass(frozen=True)
class Config:
    urls: list[Any]
    output_format: str
    per_page: bool
    page_range: str | None
    page_ranges: list[tuple[int, int | None]] | None
    max_file_size_bytes: int
    max_pages: int
    timeout_secs: int
    max_concurrency: int
    include_metadata: bool


def _field(raw: dict, name: str, default: Any = None) -> Any:
    value = raw.get(name)
    return default if value is None else value


def _integer(raw: dict, name: str, default: int, bounds: tuple[int, int]) -> int:
    value = _field(raw, name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f'"{name}" must be a whole number, got {value!r}.')
    low, high = bounds
    if not low <= value <= high:
        raise InputError(f'"{name}" must be between {low} and {high}, got {value}.')
    return value


def _boolean(raw: dict, name: str, default: bool) -> bool:
    value = _field(raw, name, default)
    if not isinstance(value, bool):
        raise InputError(f'"{name}" must be true or false, got {value!r}.')
    return value


def parse_page_range(value: str) -> list[tuple[int, int | None]]:
    """Parse "1-5,8" or "10-" into [(1, 5), (8, 8)] / [(10, None)]. Pages are 1-based and inclusive."""
    ranges: list[tuple[int, int | None]] = []
    for part in value.split(','):
        part = part.strip()
        if not part:
            raise InputError(f'"pageRange" has an empty part in {value!r}. Example of a valid value: "1-5,8".')
        match = _RANGE_PART.match(part)
        if not match:
            raise InputError(
                f'"pageRange" part {part!r} is not valid. Use page numbers and ranges such as "1-5,8" or "10-".'
            )
        start = int(match.group(1))
        if match.group(2) is None:
            end: int | None = start
        elif match.group(2) == '':
            end = None
        else:
            end = int(match.group(2))
        if start < 1:
            raise InputError(f'"pageRange" part {part!r} is not valid: page numbers start at 1.')
        if end is not None and end < start:
            raise InputError(f'"pageRange" part {part!r} is not valid: the range end is before its start.')
        ranges.append((start, end))
    return ranges


def check_url(value: Any) -> tuple[str, str | None]:
    """Return (url as a string for the output item, error message or None)."""
    if isinstance(value, dict):  # tolerate the {"url": "..."} shape used by other Actors
        value = value.get('url')
    if not isinstance(value, str) or not value.strip():
        return (str(value) if value is not None else '', 'URL is empty or not a string')
    url = value.strip()
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError as exc:
        return url, f'URL is malformed: {exc}'
    if parts.scheme.lower() not in ('http', 'https'):
        return url, f'Only http and https URLs are supported (got scheme {parts.scheme or "none"!r})'
    if not host:
        return url, 'URL has no host name'
    return url, None


def parse_input(raw: Any) -> Config:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise InputError('The input must be a JSON object.')

    urls = _field(raw, 'urls')
    if isinstance(urls, str):
        urls = [line for line in urls.splitlines() if line.strip()]
    if not isinstance(urls, list) or not urls:
        raise InputError('"urls" is required: provide a list with at least one PDF URL (http or https).')

    output_format = _field(raw, 'outputFormat', 'text')
    if output_format not in OUTPUT_FORMATS:
        raise InputError(f'"outputFormat" must be "text" or "markdown", got {output_format!r}.')

    page_range = _field(raw, 'pageRange')
    if page_range is not None and not isinstance(page_range, str):
        raise InputError(f'"pageRange" must be a string such as "1-5,8", got {page_range!r}.')
    page_range = page_range.strip() if page_range else None
    page_ranges = parse_page_range(page_range) if page_range else None

    return Config(
        urls=urls,
        output_format=output_format,
        per_page=_boolean(raw, 'perPage', False),
        page_range=page_range,
        page_ranges=page_ranges,
        max_file_size_bytes=_integer(raw, 'maxFileSizeMb', 50, MAX_FILE_SIZE_MB_RANGE) * 1024 * 1024,
        max_pages=_integer(raw, 'maxPages', 500, MAX_PAGES_RANGE),
        timeout_secs=_integer(raw, 'timeoutSecs', 60, TIMEOUT_SECS_RANGE),
        max_concurrency=_integer(raw, 'maxConcurrency', 5, MAX_CONCURRENCY_RANGE),
        include_metadata=_boolean(raw, 'includeMetadata', True),
    )
