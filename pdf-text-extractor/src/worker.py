"""PDF extraction worker.

Runs as a separate, short-lived process (`python worker.py <job.json>`), one per PDF, so that a hostile
or broken PDF can only crash or stall this process. The parent enforces a hard time limit and reads the
result from the JSON file named in the job. This module must not import the Apify SDK (start-up cost) and
never touches the network.

Job file (JSON):
    pdf_path, out_path, output_format ("text" | "markdown"), page_ranges ([[start, end | null], ...] or null),
    max_pages (int), include_metadata (bool), time_limit_secs (number)

Result file (JSON):
    {"ok": true, "page_count", "pages": [{"page", "text"}], "pages_without_text", "truncated",
     "notes": [...], "metadata": {...} | null}
    {"ok": false, "code": "password" | "corrupt" | "empty" | "range" | "internal", "error": "..."}
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

# A page with fewer non-whitespace characters than this is looked at more closely: if it shows a picture, or
# has no text at all but many vector shapes (text converted to outlines), it counts as a page without a text
# layer. A page that is simply short ("Appendix B") or blank does not.
TEXTLESS_PAGE_CHARS = 20
OUTLINE_MIN_PATHS = 30
MAX_OBJECTS_INSPECTED = 3000
# Heading detection (markdown): a line is a heading when its font is this much larger than the body font.
# The level follows from how much larger it is: (minimum size ratio, markdown level), largest first.
HEADING_LEVELS = ((1.7, 1), (1.3, 2), (1.15, 3))
HEADING_MIN_DELTA_PT = 1.0
HEADING_MAX_CHARS = 150
# A vertical step between two lines larger than this many font sizes starts a new paragraph.
PARAGRAPH_GAP_RATIO = 1.45

_CONTROL_CHARS = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\uffff]')
_TRAILING_SPACE = re.compile(r'[ \t\u00a0]+\n')
_MANY_NEWLINES = re.compile(r'\n{3,}')
_SPACES = re.compile(r'\s+')
_BULLET = re.compile(r'^[\u2022\u2023\u25e6\u25aa\u25cf\u25cb\u2043\u2219\u00b7\uf0b7\u25a0]\s*')
_PDF_DATE = re.compile(
    r"^\s*(?:D:)?\s*(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?\s*(?:([Zz])|([+\-])\s*(\d{2})'?\s*(\d{2})?'?)?"
)


def clean_text(raw: str) -> str:
    """Normalise PDFium text: unix newlines, restored end-of-line hyphens, no control characters."""
    text = raw.replace('\r\n', '\n').replace('\r', '\n')
    # PDFium joins a word hyphenated across two lines and marks the spot with U+0002 / U+FFFE.
    # Put the hyphen and the line break back, which is what the page shows.
    text = text.replace('\x02', '-\n').replace('\ufffe', '-\n')
    text = _CONTROL_CHARS.sub('', text)
    text = _TRAILING_SPACE.sub('\n', text + '\n')
    text = _MANY_NEWLINES.sub('\n\n', text)
    return text.strip()


def count_non_space(text: str) -> int:
    return len(''.join(text.split()))


def parse_pdf_date(value: str) -> str:
    """Convert a PDF date (D:YYYYMMDDHHmmSSOHH'mm') to ISO 8601; return the input unchanged if unparseable."""
    match = _PDF_DATE.match(value)
    if not match:
        return value
    year, month, day, hour, minute, second, zulu, sign, tz_hour, tz_minute = match.groups()
    try:
        tzinfo = None
        if zulu:
            tzinfo = timezone.utc
        elif sign:
            offset = timedelta(hours=int(tz_hour or 0), minutes=int(tz_minute or 0))
            tzinfo = timezone(offset if sign == '+' else -offset)
        parsed = datetime(
            int(year), int(month or 1), int(day or 1), int(hour or 0), int(minute or 0), int(second or 0),
            tzinfo=tzinfo,
        )
    except (ValueError, OverflowError):
        return value
    return parsed.isoformat()


def read_metadata(doc) -> dict:
    """Return the document information dictionary with friendly keys; only non-empty values are included."""
    try:
        info = doc.get_metadata_dict(skip_empty=True)
    except Exception:  # noqa: BLE001 - metadata must never fail the extraction
        return {}
    mapping = (
        ('Title', 'title'), ('Author', 'author'), ('Subject', 'subject'), ('Keywords', 'keywords'),
        ('Creator', 'creator'), ('Producer', 'producer'),
        ('CreationDate', 'creation_date'), ('ModDate', 'modification_date'),
    )
    result = {}
    for pdf_key, key in mapping:
        value = info.get(pdf_key)
        if not isinstance(value, str):
            continue
        value = _CONTROL_CHARS.sub('', value).strip()[:2000]
        if not value:
            continue
        result[key] = parse_pdf_date(value) if key.endswith('_date') else value
    return result


def lacks_text_layer(page, non_space: int, pdfium_c) -> bool:
    """True when a page with (almost) no text is a picture of a page or outlined text, i.e. would need OCR."""
    paths = 0
    try:
        for seen, obj in enumerate(page.get_objects(max_depth=3)):
            if obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                return True
            if obj.type == pdfium_c.FPDF_PAGEOBJ_PATH:
                paths += 1
            if seen >= MAX_OBJECTS_INSPECTED:
                break
    except Exception:  # noqa: BLE001 - this is only a hint
        return False
    return non_space == 0 and paths >= OUTLINE_MIN_PATHS


def select_pages(page_ranges, page_count: int) -> list[int]:
    """Resolve [[start, end|None], ...] (1-based, inclusive) against the document; sorted, unique, in range."""
    if not page_ranges:
        return list(range(1, page_count + 1))
    selected = set()
    for start, end in page_ranges:
        last = page_count if end is None else min(end, page_count)
        if start <= last:
            selected.update(range(start, last + 1))
    return sorted(selected)


# --------------------------------------------------------------------------------------------------------------
# Markdown mode: read characters one by one to learn the font size and position of every line.
# --------------------------------------------------------------------------------------------------------------

def read_lines(textpage, pdfium_c) -> list[dict]:
    """Split a page into lines with their dominant font size and vertical position."""
    raw = textpage.raw
    get_unicode = pdfium_c.FPDFText_GetUnicode
    get_font_size = pdfium_c.FPDFText_GetFontSize
    lines: list[dict] = []
    buf: list[str] = []
    sizes: dict[float, int] = {}
    first_index = -1
    high_surrogate = 0

    def flush(hyphen: bool = False) -> None:
        nonlocal buf, sizes, first_index
        text = ''.join(buf)
        size = max(sizes.items(), key=lambda kv: (kv[1], kv[0]))[0] if sizes else 0.0
        top = bottom = None
        if first_index >= 0:
            try:
                _left, bottom, _right, top = textpage.get_charbox(first_index)
            except Exception:  # noqa: BLE001 - geometry is only a hint
                top = bottom = None
        lines.append({
            'text': text, 'size': size, 'chars': sum(sizes.values()), 'sizes': sizes,
            'top': top, 'bottom': bottom, 'hyphen': hyphen,
        })
        buf, sizes, first_index = [], {}, -1

    for index in range(textpage.count_chars()):
        code = get_unicode(raw, index)
        if code == 10:
            flush()
            continue
        if code in (2, 0xFFFE):  # PDFium's marker for a word hyphenated across lines
            buf.append('-')
            flush(hyphen=True)
            continue
        if 0xD800 <= code <= 0xDBFF:
            high_surrogate = code
            continue
        if 0xDC00 <= code <= 0xDFFF:
            if not high_surrogate:
                continue
            code = 0x10000 + ((high_surrogate - 0xD800) << 10) + (code - 0xDC00)
        high_surrogate = 0
        if (code < 32 and code != 9) or code in (0x7F, 0xFFFF) or code > 0x10FFFF:
            continue
        char = chr(code)
        buf.append(char)
        if not char.isspace():
            size = round(get_font_size(raw, index) * 2) / 2
            if size > 0:
                sizes[size] = sizes.get(size, 0) + 1
            if first_index < 0:
                first_index = index
    if buf:
        flush()
    return lines


def heading_level(line: dict, body_size: float) -> int:
    """Return the markdown heading level (1-3) of a line, or 0 when the line is body text."""
    size = line['size']
    if not body_size or size - body_size < HEADING_MIN_DELTA_PT:
        return 0
    text = line['text'].strip()
    if not (2 <= len(text) <= HEADING_MAX_CHARS and any(ch.isalpha() for ch in text)):
        return 0
    ratio = size / body_size
    for min_ratio, level in HEADING_LEVELS:
        if ratio >= min_ratio:
            return level
    return 0


def render_markdown(lines: list[dict], body_size: float) -> str:
    """Turn the lines of one page into markdown: headings by font size, paragraphs by vertical gaps, bullets."""
    blocks: list[dict] = []
    previous: dict | None = None
    for line in lines:
        text = _SPACES.sub(' ', line['text']).strip()
        if not text:
            previous = None
            continue
        pitch = None
        if previous is not None and previous['bottom'] is not None and line['bottom'] is not None:
            pitch = previous['bottom'] - line['bottom']
        size = line['size'] or body_size or 10.0

        level = heading_level(line, body_size)
        if level:
            last = blocks[-1] if blocks else None
            continues_heading = (
                last is not None and last['kind'] == 'heading' and last['size'] == line['size']
                and previous is not None and pitch is not None and 0 <= pitch <= 1.6 * size
            )
            if continues_heading:
                last['text'] += ('' if last['hyphen'] else ' ') + text
                last['hyphen'] = line['hyphen']
            else:
                blocks.append({'kind': 'heading', 'level': level, 'size': line['size'], 'text': text,
                               'hyphen': line['hyphen']})
            previous = line
            continue

        bullet = _BULLET.match(text)
        if bullet:
            text = '- ' + text[bullet.end():]
        last = blocks[-1] if blocks else None
        same_paragraph = (
            not bullet and last is not None and last['kind'] == 'para' and previous is not None
            and abs((previous['size'] or size) - size) < 1.0
            and (pitch is None or -0.5 * size <= pitch <= PARAGRAPH_GAP_RATIO * size)
        )
        if same_paragraph:
            last['text'] += ('' if last['hyphen'] else ' ') + text
            last['hyphen'] = line['hyphen']
        else:
            blocks.append({'kind': 'para', 'text': text, 'hyphen': line['hyphen']})
        previous = line

    parts = []
    for block in blocks:
        text = block['text']
        # Several large lines that add up to a long passage are a paragraph in a big font, not a heading.
        if block['kind'] == 'heading' and len(text) <= HEADING_MAX_CHARS:
            parts.append('#' * block['level'] + ' ' + text)
        else:
            # A body line that happens to start with '#' must not turn into a heading.
            parts.append('\\' + text if text.startswith('#') else text)
    return '\n\n'.join(parts)


# --------------------------------------------------------------------------------------------------------------

def extract(job: dict) -> dict:
    import pypdfium2 as pdfium  # noqa: PLC0415 - imported late so that a broken install becomes a clear error
    import pypdfium2.raw as pdfium_c  # noqa: PLC0415

    started = time.monotonic()
    time_limit = float(job.get('time_limit_secs') or 0)
    markdown = job.get('output_format') == 'markdown'

    try:
        doc = pdfium.PdfDocument(job['pdf_path'])
    except pdfium.PdfiumError as exc:
        if getattr(exc, 'err_code', None) == pdfium_c.FPDF_ERR_PASSWORD or 'password' in str(exc).lower():
            return {'ok': False, 'code': 'password',
                    'error': 'PDF is encrypted and requires a password (password-protected PDFs are not supported)'}
        return {'ok': False, 'code': 'corrupt', 'error': f'File is not a readable PDF (corrupt or truncated): {exc}'}

    try:
        page_count = len(doc)
        if page_count <= 0:
            return {'ok': False, 'code': 'empty', 'error': 'PDF has no pages'}

        selected = select_pages(job.get('page_ranges'), page_count)
        if not selected:
            return {'ok': False, 'code': 'range', 'page_count': page_count,
                    'error': f'Page range selects no pages: the PDF has {page_count} page(s)'}

        notes: list[str] = []
        truncated = False
        max_pages = int(job.get('max_pages') or 0)
        if max_pages and len(selected) > max_pages:
            notes.append(f'Only the first {max_pages} of {len(selected)} selected pages were extracted (maxPages).')
            selected = selected[:max_pages]
            truncated = True

        pages: list[dict] = []
        page_lines: list[list[dict]] = []
        size_histogram: dict[float, int] = {}
        failed_pages: list[int] = []
        textless = 0

        for number in selected:
            if time_limit and pages and time.monotonic() - started > time_limit:
                notes.append(
                    f'Extraction stopped after {len(pages)} of {len(selected)} selected pages: '
                    f'the {time_limit:g} s extraction time limit was reached.'
                )
                truncated = True
                break
            text = ''
            lines: list[dict] = []
            non_space = 0
            try:
                page = doc[number - 1]
                try:
                    textpage = page.get_textpage()
                    try:
                        if markdown:
                            lines = read_lines(textpage, pdfium_c)
                            for line in lines:
                                non_space += line['chars']
                                for size, count in line['sizes'].items():
                                    size_histogram[size] = size_histogram.get(size, 0) + count
                        else:
                            text = clean_text(textpage.get_text_range())
                            non_space = count_non_space(text)
                    finally:
                        textpage.close()
                    if non_space < TEXTLESS_PAGE_CHARS and lacks_text_layer(page, non_space, pdfium_c):
                        textless += 1
                finally:
                    page.close()
            except Exception:  # noqa: BLE001 - one unreadable page must not lose the rest of the document
                failed_pages.append(number)
            pages.append({'page': number, 'text': text})
            page_lines.append(lines)

        if failed_pages and len(failed_pages) == len(pages):
            return {'ok': False, 'code': 'corrupt', 'page_count': page_count,
                    'error': 'None of the selected pages could be read (corrupt page data)'}
        if failed_pages:
            shown = ', '.join(str(n) for n in failed_pages[:20]) + (' ...' if len(failed_pages) > 20 else '')
            notes.append(f'{len(failed_pages)} page(s) could not be read and are empty: {shown}.')

        if markdown:
            body_size = max(size_histogram.items(), key=lambda kv: (kv[1], -kv[0]))[0] if size_histogram else 0.0
            for entry, lines in zip(pages, page_lines):
                entry['text'] = render_markdown(lines, body_size)

        metadata = read_metadata(doc) if job.get('include_metadata') else None
        return {
            'ok': True, 'page_count': page_count, 'pages': pages, 'pages_without_text': textless,
            'truncated': truncated, 'notes': notes, 'metadata': metadata,
        }
    finally:
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write('usage: worker.py <job.json>\n')
        return 2
    # Make this process the first candidate if the container runs out of memory, so the Actor itself survives.
    try:
        with open('/proc/self/oom_score_adj', 'w', encoding='ascii') as handle:
            handle.write('1000')
    except OSError:
        pass
    with open(argv[1], encoding='utf-8') as handle:
        job = json.load(handle)
    try:
        result = extract(job)
    except MemoryError:
        result = {'ok': False, 'code': 'internal', 'error': 'Out of memory while reading the PDF'}
    except Exception as exc:  # noqa: BLE001 - report every failure to the parent as data
        result = {'ok': False, 'code': 'internal', 'error': f'PDF parser failed: {type(exc).__name__}: {exc}'}
    tmp_path = job['out_path'] + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as handle:
        json.dump(result, handle, ensure_ascii=False)
    os.replace(tmp_path, job['out_path'])
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
