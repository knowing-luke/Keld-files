"""Image Text Extractor (OCR) - Apify Actor.

Downloads the image URLs given in the input, runs the Tesseract command-line binary on each one
and pushes one dataset item per image. One `result` event is charged per image processed successfully.
"""

from __future__ import annotations

import asyncio
import math
import os
import random
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from apify import Actor
from PIL import Image, ImageOps

RESULT_EVENT = 'result'

# Download behaviour.
MAX_ATTEMPTS = 3  # 1 try + 2 retries for transient errors
BACKOFF_BASE_SECS = 0.5  # 0.5 s, 1 s (+ jitter) between attempts
RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
MAX_REDIRECTS = 5
CHUNK_BYTES = 64 * 1024
USER_AGENT = 'image-text-ocr-actor/0.1 (Apify Actor; fetches user-supplied image URLs)'

# Image handling.
ALLOWED_FORMATS = ('PNG', 'JPEG', 'WEBP', 'TIFF', 'BMP', 'GIF')
UPSCALE_BELOW_PX = 1200  # images whose longer side is below this are upscaled ...
UPSCALE_TARGET_PX = 1800  # ... so that the longer side reaches this ...
UPSCALE_MAX_FACTOR = 3.0  # ... but never by more than this factor
APIFY_MB_PER_CPU_CORE = 4096  # on the Apify platform a run gets one CPU core per 4 GB of memory
TESSERACT_MAX_SIDE_PX = 32767
OSD_MIN_CONFIDENCE = 1.5  # ignore orientation guesses Tesseract itself is unsure about

LOG_EVERY = 10
LANG_CODE_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{1,31}$')

# We do our own, earlier and clearer, pixel-count check (see _probe), so Pillow's own guard is not needed.
Image.MAX_IMAGE_PIXELS = None


class InputError(Exception):
    """The Actor input is invalid; the run fails."""


class ItemError(Exception):
    """One image could not be processed; the item gets status "error"."""


class _Transient(Exception):
    """A download error worth retrying."""


@dataclass(frozen=True)
class Settings:
    urls: list[str]
    languages: list[str]
    words: bool
    auto_rotate: bool
    grayscale: bool
    upscale: bool
    max_bytes: int
    max_megapixels: int
    timeout_secs: int
    max_concurrency: int
    tesseract_cmd: str

    @property
    def language(self) -> str:
        return '+'.join(self.languages)


# --------------------------------------------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------------------------------------------


def _int_field(raw: dict, key: str, default: int, low: int, high: int) -> int:
    value = raw.get(key, default)
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f'"{key}" must be a whole number between {low} and {high}, got {value!r}.')
    if not low <= value <= high:
        raise InputError(f'"{key}" must be between {low} and {high}, got {value}.')
    return value


def _bool_field(raw: dict, key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if value is None:
        value = default
    if not isinstance(value, bool):
        raise InputError(f'"{key}" must be true or false, got {value!r}.')
    return value


def parse_input(raw: Any, tesseract_cmd: str) -> Settings:
    """Validate the raw Actor input. Raises InputError with a message meant for the user."""
    if not isinstance(raw, dict):
        raise InputError('The input must be a JSON object with an "imageUrls" list.')

    urls = raw.get('imageUrls')
    if not isinstance(urls, list) or not urls:
        raise InputError('"imageUrls" is required and must be a non-empty list of image URLs.')
    for position, url in enumerate(urls):
        if not isinstance(url, str):
            raise InputError(f'"imageUrls" must contain only strings; item {position + 1} is {url!r}.')
    urls = [url.strip() for url in urls]

    languages = raw.get('languages') or ['eng']
    if not isinstance(languages, list) or not all(isinstance(code, str) for code in languages):
        raise InputError('"languages" must be a list of Tesseract language codes, for example ["eng", "spa"].')
    languages = list(dict.fromkeys(code.strip() for code in languages))
    for code in languages:
        if not LANG_CODE_RE.match(code) or code == 'osd':
            raise InputError(f'"{code}" is not a valid Tesseract language code (expected codes such as "eng").')

    detail = raw.get('outputDetail') or 'text'
    if detail not in ('text', 'words'):
        raise InputError(f'"outputDetail" must be "text" or "words", got {detail!r}.')

    return Settings(
        urls=urls,
        languages=languages,
        words=detail == 'words',
        auto_rotate=_bool_field(raw, 'autoRotate', False),
        grayscale=_bool_field(raw, 'grayscale', True),
        upscale=_bool_field(raw, 'upscaleSmallImages', True),
        max_bytes=_int_field(raw, 'maxImageSizeMb', 20, 1, 200) * 1024 * 1024,
        max_megapixels=_int_field(raw, 'maxMegapixels', 40, 1, 400),
        timeout_secs=_int_field(raw, 'timeoutSecs', 30, 1, 600),
        max_concurrency=_int_field(raw, 'maxConcurrency', 4, 1, 32),
        tesseract_cmd=tesseract_cmd,
    )


def check_url(url: str) -> None:
    """Reject anything that is not a plain http(s) URL (no network access happens here)."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError as exc:
        raise ItemError(f'Invalid URL: {exc}') from None
    if parts.scheme.lower() not in ('http', 'https'):
        raise ItemError('Only http:// and https:// URLs are supported.')
    if not host:
        raise ItemError('Invalid URL: no host name.')


# --------------------------------------------------------------------------------------------------------------
# Tesseract (command-line binary)
# --------------------------------------------------------------------------------------------------------------


def _tesseract_env() -> dict[str, str]:
    # One thread per Tesseract process: we parallelise across images instead, and it avoids oversubscribing CPUs.
    return {**os.environ, 'OMP_THREAD_LIMIT': '1'}


async def _run(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    """Run a command, kill it on timeout or cancellation, return (exit code, stdout, stderr)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_tesseract_env(),
    )
    try:
        async with asyncio.timeout(timeout):
            out, err = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode or 0, out.decode('utf-8', 'replace'), err.decode('utf-8', 'replace')


async def probe_engine(tesseract_cmd: str) -> tuple[str, set[str]]:
    """Return (version string, installed language codes). Raises InputError if Tesseract cannot run."""
    if shutil.which(tesseract_cmd) is None:
        raise InputError(f'The Tesseract binary "{tesseract_cmd}" was not found in this image.')
    try:
        _, out, err = await _run([tesseract_cmd, '--version'], 20)
        version = ((out or err).strip().splitlines() or ['unknown'])[0].replace('tesseract', '').strip()
        code, out, err = await _run([tesseract_cmd, '--list-langs'], 20)
    except (OSError, TimeoutError) as exc:
        raise InputError(f'The Tesseract binary "{tesseract_cmd}" could not be started: {exc}') from None
    installed = {line.strip() for line in (out or err).splitlines()[1:] if line.strip()}
    if code != 0 or not installed:
        raise InputError(f'Tesseract reported no installed languages: {(err or out).strip()[:300]}')
    return version, installed


def _error_lines(stderr: str) -> str:
    """The informative part of Tesseract's stderr (it also prints resolution notices there)."""
    noise = ('Estimating resolution', 'Warning. Invalid resolution')
    lines = [line.strip() for line in stderr.splitlines() if line.strip() and not line.startswith(noise)]
    return ' / '.join(lines[-3:])[:300] if lines else 'no error output'


async def detect_rotation(image_path: Path, s: Settings) -> int:
    """Ask Tesseract's orientation detection how far the image must be turned clockwise. 0 when unsure."""
    code, out, _ = await _run([s.tesseract_cmd, str(image_path), 'stdout', '--psm', '0'], s.timeout_secs)
    if code != 0:  # typically "Too few characters": not an error, just no orientation information
        return 0
    rotate = re.search(r'^Rotate:\s*(\d+)', out, re.M)
    confidence = re.search(r'^Orientation confidence:\s*([\d.]+)', out, re.M)
    if not rotate or not confidence or float(confidence.group(1)) < OSD_MIN_CONFIDENCE:
        return 0
    degrees = int(rotate.group(1))
    return degrees if degrees in (90, 180, 270) else 0


async def recognise(image_path: Path, workdir: Path, s: Settings) -> tuple[str, list[dict]]:
    """Run OCR. Returns (plain text, words) with word boxes in the coordinates of `image_path`."""
    base = workdir / 'out'
    cmd = [
        s.tesseract_cmd, str(image_path), str(base), '-l', s.language, '--psm', '3',
        '-c', 'tessedit_create_txt=1', '-c', 'tessedit_create_tsv=1',
    ]  # fmt: skip
    code, _, err = await _run(cmd, s.timeout_secs)
    txt_path, tsv_path = Path(f'{base}.txt'), Path(f'{base}.tsv')
    if code != 0 or not tsv_path.exists():
        raise ItemError(f'Tesseract failed (exit code {code}): {_error_lines(err)}')
    text = txt_path.read_text('utf-8', 'replace') if txt_path.exists() else ''
    return text.replace('\f', '').strip(), parse_tsv(tsv_path.read_text('utf-8', 'replace'))


def parse_tsv(tsv: str) -> list[dict]:
    """Extract word rows (level 5) from Tesseract's TSV output."""
    words: list[dict] = []
    for line in tsv.splitlines()[1:]:
        cols = line.split('\t', 11)
        if len(cols) < 12 or cols[0] != '5':
            continue
        text = cols[11].strip()
        try:
            left, top, width, height = (int(value) for value in cols[6:10])
            confidence = float(cols[10])
        except ValueError:
            continue
        if not text or confidence < 0:
            continue
        words.append(
            {
                'text': text,
                'confidence': round(confidence, 2),
                'left': left,
                'top': top,
                'width': width,
                'height': height,
            }
        )
    return words


# --------------------------------------------------------------------------------------------------------------
# Image preparation (Pillow; runs in a worker thread)
# --------------------------------------------------------------------------------------------------------------


def _probe(path: Path, max_megapixels: int) -> tuple[int, int]:
    """Read only the image header and enforce the pixel limit before any pixel data is decoded."""
    try:
        with Image.open(path, formats=ALLOWED_FORMATS) as im:
            width, height = im.size
    except Exception as exc:  # Pillow raises many different errors for broken files
        raise ItemError(f'Not a supported image (PNG, JPEG, WebP, TIFF, BMP, GIF): {_short(exc)}') from None
    megapixels = width * height / 1_000_000
    if megapixels > max_megapixels:
        raise _TooManyPixels(
            f'Image is {width}x{height} px ({megapixels:.1f} megapixels), over the limit of {max_megapixels} megapixels.',
            width,
            height,
        )
    if max(width, height) > TESSERACT_MAX_SIDE_PX:
        raise ItemError(
            f'Image is {width}x{height} px; Tesseract cannot read images with a side over {TESSERACT_MAX_SIDE_PX} px.'
        )
    return width, height


class _TooManyPixels(ItemError):
    def __init__(self, message: str, width: int, height: int) -> None:
        super().__init__(message)
        self.width, self.height = width, height


def _short(exc: BaseException) -> str:
    return (str(exc) or type(exc).__name__).splitlines()[0][:200]


def _upscale_factor(width: int, height: int, enabled: bool) -> float:
    longer = max(width, height)
    if not enabled or longer >= UPSCALE_BELOW_PX:
        return 1.0
    return min(UPSCALE_MAX_FACTOR, UPSCALE_TARGET_PX / longer)


def _prepare(src: Path, dst: Path, s: Settings) -> tuple[int, int, float]:
    """Decode the first frame, normalise it for OCR and save it as PNG.

    Returns (width, height, scale): the image size as displayed (EXIF orientation applied) and the upscaling factor.
    """
    try:
        with Image.open(src, formats=ALLOWED_FORMATS) as im:
            if im.format == 'JPEG':
                im.draft('L' if s.grayscale else 'RGB', im.size)  # decode straight to the mode we need
            im.load()
            im = ImageOps.exif_transpose(im)
            if im.mode in ('RGBA', 'LA', 'PA') or (im.mode == 'P' and 'transparency' in im.info):
                rgba = im.convert('RGBA')
                im = Image.new('RGB', rgba.size, 'white')
                im.paste(rgba, mask=rgba.getchannel('A'))  # transparent areas become white paper
            elif im.mode.startswith(('I', 'F')):  # 16/32-bit grayscale: stretch to 8 bits instead of clipping
                im = im.convert('F')
                low, high = im.getextrema()
                span = (high - low) or 1.0
                im = im.point(lambda v, a=255.0 / span, b=-low * 255.0 / span: v * a + b).convert('L')
            elif im.mode not in ('L', 'RGB'):
                im = im.convert('RGB')
            if s.grayscale and im.mode != 'L':
                im = im.convert('L')
            width, height = im.size
            scale = _upscale_factor(width, height, s.upscale)
            if scale > 1.0:
                im = im.resize((round(width * scale), round(height * scale)), Image.Resampling.LANCZOS)
            im.save(dst, format='PNG', compress_level=1)
            return width, height, scale
    except ItemError:
        raise
    except Exception as exc:
        raise ItemError(f'Could not decode the image: {_short(exc)}') from None


_TRANSPOSE_FOR_CLOCKWISE = {
    90: Image.Transpose.ROTATE_270,  # Pillow's constants are counter-clockwise
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}


def _rotate_file(path: Path, clockwise: int) -> None:
    with Image.open(path) as im:
        rotated = im.transpose(_TRANSPOSE_FOR_CLOCKWISE[clockwise])
    rotated.save(path, format='PNG', compress_level=1)


def map_box(word: dict, clockwise: int, scaled_w: int, scaled_h: int, scale: float, width: int, height: int) -> dict:
    """Map a word box from the OCR image (rotated and upscaled) back to the original image's pixel coordinates.

    `scaled_w`/`scaled_h` are the size of the OCR image before rotation; `width`/`height` the original size.
    """
    left, top, w, h = word['left'], word['top'], word['width'], word['height']
    if clockwise == 90:
        left, top, w, h = top, scaled_h - (left + w), h, w
    elif clockwise == 180:
        left, top = scaled_w - (left + w), scaled_h - (top + h)
    elif clockwise == 270:
        left, top, w, h = scaled_w - (top + h), left, h, w
    x0 = min(max(round(left / scale), 0), width)
    y0 = min(max(round(top / scale), 0), height)
    x1 = min(max(round((left + w) / scale), 0), width)
    y1 = min(max(round((top + h) / scale), 0), height)
    return {**word, 'left': x0, 'top': y0, 'width': x1 - x0, 'height': y1 - y0}


def ocr_slots(max_concurrency: int, memory_mbytes: int | None) -> int:
    """How many images may be decoded and recognised at the same time.

    OCR is CPU-bound, so running more Tesseract processes than there are CPU cores only makes every image slower
    (risking the per-image timeout) and multiplies memory use. Downloads still use the full `maxConcurrency`.
    """
    if memory_mbytes:  # on the platform the CPU share follows the memory of the run
        cores = math.ceil(memory_mbytes / APIFY_MB_PER_CPU_CORE)
    else:
        try:
            cores = len(os.sched_getaffinity(0))
        except AttributeError:  # not available on every OS
            cores = os.cpu_count() or 1
    return max(1, min(max_concurrency, cores))


# --------------------------------------------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------------------------------------------


async def download(session: aiohttp.ClientSession, url: str, dest: Path, s: Settings) -> None:
    """Stream the URL to `dest`, enforcing the size limit and the per-attempt timeout, retrying transient errors."""
    limit_mb = s.max_bytes // (1024 * 1024)
    last = 'unknown error'
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            async with asyncio.timeout(s.timeout_secs):
                async with session.get(url, allow_redirects=True, max_redirects=MAX_REDIRECTS) as resp:
                    if resp.status in RETRY_STATUSES:
                        raise _Transient(f'HTTP {resp.status}')
                    if resp.status != 200:
                        raise ItemError(f'HTTP {resp.status} {resp.reason or ""}'.strip())
                    if resp.content_length is not None and resp.content_length > s.max_bytes:
                        raise ItemError(
                            f'File is {resp.content_length / 1024 / 1024:.1f} MB, over the limit of {limit_mb} MB.'
                        )
                    size = 0
                    with dest.open('wb') as fh:
                        async for chunk in resp.content.iter_chunked(CHUNK_BYTES):
                            size += len(chunk)
                            if size > s.max_bytes:
                                raise ItemError(f'File is larger than the limit of {limit_mb} MB.')
                            fh.write(chunk)
                    if size == 0:
                        raise ItemError('The server returned an empty file.')
                    return
        except TimeoutError:
            last = f'Timed out after {s.timeout_secs} s'
        except _Transient as exc:
            last = str(exc)
        except aiohttp.TooManyRedirects:
            raise ItemError(f'Too many redirects (more than {MAX_REDIRECTS}).') from None
        except aiohttp.NonHttpUrlClientError as exc:
            raise ItemError(f'Redirect to a URL that is not http(s) was refused: {_short(exc)}') from None
        except (
            aiohttp.InvalidURL,
            aiohttp.RedirectClientError,
            aiohttp.ClientResponseError,
            aiohttp.ClientSSLError,
        ) as exc:  # retrying cannot fix these
            raise ItemError(f'Request failed: {_short(exc)}') from None
        except aiohttp.ClientError as exc:  # connection refused/reset, DNS failure, broken body ...
            last = f'Connection error: {_short(exc)}'
        except OSError as exc:
            last = f'I/O error: {_short(exc)}'
        if attempt < MAX_ATTEMPTS:
            await asyncio.sleep(BACKOFF_BASE_SECS * 2 ** (attempt - 1) + random.uniform(0, 0.25))
    raise ItemError(f'{last} (gave up after {MAX_ATTEMPTS} attempts).')


# --------------------------------------------------------------------------------------------------------------
# One image
# --------------------------------------------------------------------------------------------------------------


async def process_image(session: aiohttp.ClientSession, url: str, s: Settings, slots: asyncio.Semaphore) -> dict:
    """Download and OCR one image. Always returns a dataset item; never raises for per-image problems."""
    started = time.monotonic()
    waited = 0.0
    item: dict[str, Any] = {
        'url': url,
        'status': 'error',
        'error': None,
        'text': None,
        'mean_confidence': None,
        'word_count': None,
        'language': s.language,
        'width': None,
        'height': None,
        'rotation': None,
    }
    if s.words:
        item['words'] = None
    try:
        check_url(url)
        with tempfile.TemporaryDirectory(prefix='ocr-') as tmp:
            workdir = Path(tmp)
            source, prepared = workdir / 'download.bin', workdir / 'page.png'
            await download(session, url, source, s)
            try:
                width, height = await asyncio.to_thread(_probe, source, s.max_megapixels)
            except _TooManyPixels as exc:
                item['width'], item['height'] = exc.width, exc.height
                raise
            queued = time.monotonic()
            async with slots:
                waited = time.monotonic() - queued
                width, height, scale = await asyncio.to_thread(_prepare, source, prepared, s)
                item['width'], item['height'] = width, height
                source.unlink(missing_ok=True)
                rotation = 0
                try:
                    if s.auto_rotate:
                        rotation = await detect_rotation(prepared, s)
                        if rotation:
                            await asyncio.to_thread(_rotate_file, prepared, rotation)
                    text, words = await recognise(prepared, workdir, s)
                except TimeoutError:
                    raise ItemError(f'OCR timed out after {s.timeout_secs} s.') from None
        item['status'] = 'ok'
        item['text'] = text
        item['word_count'] = len(words)
        if words:
            item['mean_confidence'] = round(sum(word['confidence'] for word in words) / len(words), 2)
        item['rotation'] = rotation
        if s.words:
            scaled_w, scaled_h = round(width * scale), round(height * scale)
            item['words'] = [map_box(word, rotation, scaled_w, scaled_h, scale, width, height) for word in words]
    except ItemError as exc:
        item['error'] = str(exc)
    except Exception as exc:  # anything unexpected still becomes one error item instead of killing the run
        Actor.log.exception('Unexpected error while processing %s', url)
        item['error'] = f'Unexpected error: {type(exc).__name__}: {_short(exc)}'
    # Time spent on this image (download, decoding, OCR), not counting the wait for a free OCR slot.
    item['processing_ms'] = math.ceil((time.monotonic() - started - waited) * 1000)
    return item


# --------------------------------------------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------------------------------------------


async def main() -> None:
    async with Actor:
        tesseract_cmd = os.environ.get('TESSERACT_CMD') or 'tesseract'
        try:
            settings = parse_input(await Actor.get_input() or {}, tesseract_cmd)
            version, installed = await probe_engine(tesseract_cmd)
            missing = [code for code in settings.languages if code not in installed]
            if missing:
                available = ', '.join(sorted(installed - {'osd'}))
                raise InputError(
                    f'Language data not installed for: {", ".join(missing)}. Available languages: {available}.'
                )
            if settings.auto_rotate and 'osd' not in installed:
                raise InputError('"autoRotate" needs Tesseract\'s "osd" data, which is not installed in this image.')
        except InputError as exc:
            Actor.log.error('Invalid input: %s', exc)
            await Actor.fail(status_message=f'Invalid input: {exc}')
            return

        total = len(settings.urls)
        parallel_ocr = ocr_slots(settings.max_concurrency, Actor.configuration.memory_mbytes)
        Actor.log.info(
            'Tesseract %s, language(s) %s, %d image(s), %d download(s) and %d OCR job(s) at a time.',
            version, settings.language, total, settings.max_concurrency, parallel_ocr,
        )  # fmt: skip

        charging = Actor.get_charging_manager()
        pay_per_event = charging.get_pricing_info().is_pay_per_event
        counts = {'ok': 0, 'error': 0}
        limit_reached = False

        def budget_allows(in_flight: int) -> bool:
            """True if the user's spending limit still covers one more image on top of those in progress."""
            if not pay_per_event:
                return True
            if charging.is_event_charge_limit_reached(RESULT_EVENT):
                return False
            return in_flight < charging.compute_push_data_limit(total, RESULT_EVENT, is_default_dataset=True)

        async def handle(url: str) -> None:
            nonlocal limit_reached
            item = await process_image(session, url, settings, slots)
            if item['status'] == 'ok' and pay_per_event:
                result = await Actor.push_data(item, charged_event_name=RESULT_EVENT)
                if result.event_charge_limit_reached:
                    limit_reached = True
            else:
                await Actor.push_data(item)  # failed items are never charged the `result` event
            counts[item['status']] += 1
            done = counts['ok'] + counts['error']
            if item['status'] == 'error':
                Actor.log.warning('Failed: %s - %s', url, item['error'])
            if done % LOG_EVERY == 0 or done == total:
                Actor.log.info('Progress: %d/%d done (%d ok, %d failed).', done, total, counts['ok'], counts['error'])

        slots = asyncio.Semaphore(parallel_ocr)
        connector = aiohttp.TCPConnector(limit=settings.max_concurrency)
        async with aiohttp.ClientSession(
            connector=connector,
            headers={'User-Agent': USER_AGENT, 'Accept': 'image/*,*/*;q=0.5'},
            timeout=aiohttp.ClientTimeout(total=None),  # each attempt is bounded by asyncio.timeout instead
            trust_env=False,  # never pick up proxy settings from the environment
        ) as session:
            pending: set[asyncio.Task] = set()
            next_index = 0
            try:
                while True:
                    while next_index < total and len(pending) < settings.max_concurrency and not limit_reached:
                        if not budget_allows(len(pending)):
                            if not pending:
                                limit_reached = True
                            break
                        pending.add(asyncio.create_task(handle(settings.urls[next_index])))
                        next_index += 1
                    if not pending:
                        break
                    finished, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    for task in finished:
                        task.result()
            finally:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

        done = counts['ok'] + counts['error']
        summary = f'{counts["ok"]} ok, {counts["error"]} failed out of {total} image(s)'
        if done < total:
            Actor.log.warning(
                'The maximum charge set for this run was reached; stopping. %d image(s) were not processed.',
                total - done,
            )
            await Actor.exit(status_message=f'Stopped at the spending limit: {summary}.')
        elif counts['ok'] == 0:
            Actor.log.error('No image could be processed: %s.', summary)
            await Actor.fail(status_message=f'All images failed: {summary}.')
        else:
            Actor.log.info('Finished: %s.', summary)
            await Actor.exit(status_message=f'Finished: {summary}.')
