"""Link extraction from one HTML page (standard library only, streaming-friendly)."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

# Browsers strip ASCII tab / newline characters from URLs before resolving them.
_STRIP_IN_URL = re.compile(r'[\t\r\n]')


class LinkExtractor(HTMLParser):
    """Collects raw `<a href>` (and optionally `<img src>`) values while HTML is fed in chunks."""

    def __init__(self, *, include_images: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self._include_images = include_images
        self.base_href: str | None = None
        self.raw_links: list[tuple[str, str]] = []  # (element, raw attribute value)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'a':
            value = _attr(attrs, 'href')
            if value is not None:
                self.raw_links.append(('a', value))
        elif tag == 'img' and self._include_images:
            value = _attr(attrs, 'src')
            if value is not None:
                self.raw_links.append(('img', value))
        elif tag == 'base' and self.base_href is None:
            value = _attr(attrs, 'href')
            if value:
                self.base_href = value


def _attr(attrs: list[tuple[str, str | None]], name: str) -> str | None:
    for key, value in attrs:
        if key == name:
            return value
    return None


def is_http_url(url: str) -> bool:
    """True for an absolute http(s) URL with a host."""
    try:
        parts = urlsplit(url)
        # Accessing .port validates the port part (raises ValueError when it is not a number).
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme.lower() in ('http', 'https') and bool(parts.hostname)


def resolve_links(
    raw_links: list[tuple[str, str]],
    *,
    page_url: str,
    base_href: str | None,
) -> tuple[list[tuple[str, str]], dict[str, int]]:
    """Resolve raw attribute values against the page URL, drop non-http(s) targets and de-duplicate.

    Returns `(links, counts)` where `links` is an ordered list of `(absolute_url, element)` and `counts`
    reports how many raw values were found, skipped and removed as duplicates.
    """
    base = page_url
    if base_href:
        try:
            candidate = urljoin(page_url, _STRIP_IN_URL.sub('', base_href.strip()))
            if is_http_url(candidate):
                base = candidate
        except ValueError:
            pass

    seen: set[str] = set()
    links: list[tuple[str, str]] = []
    counts = {'raw': len(raw_links), 'skipped': 0, 'duplicates': 0}

    for element, raw in raw_links:
        value = _STRIP_IN_URL.sub('', raw.strip())
        # Empty values and same-page fragments ("#top") point at the page itself: nothing to check.
        if not value or value.startswith('#'):
            counts['skipped'] += 1
            continue
        try:
            absolute, _fragment = urldefrag(urljoin(base, value))
        except ValueError:
            counts['skipped'] += 1
            continue
        # mailto:, tel:, javascript:, data:, ftp: ... are not checkable over HTTP.
        if not is_http_url(absolute):
            counts['skipped'] += 1
            continue
        if absolute in seen:
            counts['duplicates'] += 1
            continue
        seen.add(absolute)
        links.append((absolute, element))

    return links, counts
