#!/usr/bin/env python3
"""Self-test for the Image Text Extractor (OCR) Actor.

Run with `python3 selftest.py` from this folder. It starts a local HTTP server on 127.0.0.1 with generated
fixtures, runs the Actor as a subprocess (`python -m src`) against local storage, and checks the results.
Nothing here touches the public internet. Prints `SELFTEST PASS n/n` and exits 0 when everything passes.
"""

from __future__ import annotations

import collections
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
SENTENCE = 'The quick brown fox jumps over the lazy dog'
KEY_WORDS = ['quick', 'brown', 'fox', 'jumps', 'lazy', 'dog']
PARAGRAPH = [
    'The quick brown fox jumps over the lazy dog.',
    'Pack my box with five dozen liquor jugs.',
    'Sphinx of black quartz, judge my vow.',
    'How vexingly quick daft zebras jump today.',
    'Invoices are due within thirty days of receipt.',
]
PARAGRAPH_KEY_WORDS = ['quick', 'liquor', 'Sphinx', 'quartz', 'zebras', 'Invoices', 'receipt']
SLOW_SECS = 4.0
STREAM_TOTAL_BYTES = 50 * 1024 * 1024

passed = 0
failed = 0
skipped = 0


def check(name: str, condition: bool, detail: object = '') -> bool:
    global passed, failed
    if condition:
        passed += 1
        print(f'  ok    {name}')
    else:
        failed += 1
        print(f'  FAIL  {name}  {detail!r}'[:1500])
    return bool(condition)


def skip(name: str, reason: str) -> None:
    global skipped
    skipped += 1
    print(f'  SKIPPED  {name}  ({reason})')


# ----------------------------------------------------------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------------------------------------------------------


def text_image(lines: list[str], size: tuple[int, int], font_px: int, mode: str = 'RGB') -> Image.Image:
    background = (255, 255, 255, 0) if mode == 'RGBA' else 'white'
    image = Image.new(mode, size, background)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(font_px)  # Pillow's built-in scalable font: the same on every machine
    y = font_px
    for line in lines:
        draw.text((font_px, y), line, fill=(0, 0, 0, 255) if mode == 'RGBA' else 'black', font=font)
        y += round(font_px * 1.7)
    return image


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)


def make_fixtures(root: Path) -> tuple[int, int, int, int]:
    """Write all fixture files; returns the pixel box of the sentence inside clear.png."""
    clear = text_image([SENTENCE], (1400, 150), 48)
    sentence_box = ImageDraw.Draw(clear).textbbox((48, 48), SENTENCE, font=ImageFont.load_default(48))
    clear.save(root / 'clear.png')
    clear.save(root / 'clear.jpg', quality=90)
    clear.save(root / 'clear.webp', quality=90)
    clear.save(root / 'clear.tif', compression='tiff_lzw')
    clear.save(root / 'clear.bmp')
    # Animated GIF: only the first frame has the sentence.
    other = text_image(['Second frame must be ignored'], (1400, 150), 48)
    clear.save(root / 'anim.gif', save_all=True, append_images=[other], duration=500, loop=0)
    # Transparent background (would be black on black if the alpha channel were simply dropped).
    text_image([SENTENCE], (1400, 150), 48, mode='RGBA').save(root / 'alpha.png')
    # Small, low-resolution version of the same sentence (text about 10 px high).
    clear.resize((350, 38), Image.Resampling.BILINEAR).save(root / 'lowres.png')
    Image.new('RGB', (600, 400), 'white').save(root / 'blank.png')
    # Multi-line page, upright and rotated (Pillow's ROTATE_n constants are counter-clockwise).
    para = text_image(PARAGRAPH, (1400, 520), 40)
    para.save(root / 'para.png')
    para.transpose(Image.Transpose.ROTATE_90).save(root / 'para_ccw90.png')
    para.transpose(Image.Transpose.ROTATE_180).save(root / 'para_180.png')
    para.transpose(Image.Transpose.ROTATE_270).save(root / 'para_ccw270.png')
    # Not an image at all, despite the extension.
    (root / 'notimage.png').write_text('<html><body>This is not an image.</body></html>\n' * 20)
    # A PNG cut off in the middle of its pixel data.
    buffer = io.BytesIO()
    text_image(PARAGRAPH, (1400, 520), 40).save(buffer, 'PNG')
    (root / 'truncated.png').write_bytes(buffer.getvalue()[: len(buffer.getvalue()) // 2])
    # Decompression bomb: a valid PNG header that claims 30000 x 30000 px (900 megapixels, 2.7 GB decoded) followed
    # by almost no pixel data. It can only be rejected quickly and with the pixel-limit message if the Actor
    # checks the header before decoding.
    header = struct.pack('>IIBBBBB', 30000, 30000, 8, 2, 0, 0, 0)
    bomb = b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', header) + png_chunk(b'IDAT', zlib.compress(b'\x00' * 4096))
    (root / 'bomb.png').write_bytes(bomb + png_chunk(b'IEND', b''))
    # Larger than the 1 MB file limit used in the test (random bytes, with a Content-Length).
    (root / 'bigfile.png').write_bytes(os.urandom(1024 * 1024 + 300_000))
    return sentence_box


# ----------------------------------------------------------------------------------------------------------------
# Local HTTP server
# ----------------------------------------------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    root: Path
    hits: collections.Counter = collections.Counter()
    stream_sent = 0
    lock = threading.Lock()

    def log_message(self, *args: object) -> None:  # keep the test output readable
        pass

    def _send_file(self, name: str) -> None:
        data = (self.root / name).read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str, code: int = 302) -> None:
        self.send_response(code)
        self.send_header('Location', location)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self) -> None:
        path = self.path.split('?', 1)[0]
        with Handler.lock:
            Handler.hits[path] += 1
            hit = Handler.hits[path]
        try:
            if path == '/slow.png':
                time.sleep(SLOW_SECS)
                self._send_file('clear.png')
            elif path == '/redirect.png':
                self._redirect('/clear.png')
            elif path == '/redirect2.png':
                self._redirect('/redirect.png', 301)
            elif path == '/loop.png':
                self._redirect('/loop.png')
            elif path == '/redirect-ftp.png':
                self._redirect('ftp://127.0.0.1/clear.png')
            elif path == '/always503.png' or (path == '/flaky.png' and hit <= 2):
                self.send_error(503)
            elif path == '/flaky.png':
                self._send_file('clear.png')
            elif path == '/bigstream.png':  # no Content-Length: the client has to count the bytes itself
                self.send_response(200)
                self.send_header('Content-Type', 'image/png')
                self.end_headers()
                block = b'\x00' * 65536
                while Handler.stream_sent < STREAM_TOTAL_BYTES:
                    self.wfile.write(block)
                    Handler.stream_sent += len(block)
            elif (self.root / path.lstrip('/')).is_file() and '/' not in path.lstrip('/'):
                self._send_file(path.lstrip('/'))
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client gave up, which is what several tests expect


# ----------------------------------------------------------------------------------------------------------------
# Stub engine (used when Tesseract is missing, and to test the OCR timeout)
# ----------------------------------------------------------------------------------------------------------------

STUB_SOURCE = r'''#!{python}
import os, sys, time
args = sys.argv[1:]
if '--version' in args:
    print('tesseract 0.0.0-stub'); sys.exit(0)
if '--list-langs' in args:
    print('List of available languages (3):\neng\nosd\nspa'); sys.exit(0)
time.sleep(float(os.environ.get('STUB_SLEEP_SECS', '0')))
if '--psm' in args and args[args.index('--psm') + 1] == '0':
    sys.stderr.write('Too few characters. Skipping this page\n'); sys.exit(1)
base = args[1]
open(base + '.txt', 'w').write('STUB TEXT\n\f')
open(base + '.tsv', 'w').write(
    'level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n'
    '5\t1\t1\t1\t1\t1\t10\t10\t40\t20\t91.5\tSTUB\n'
    '5\t1\t1\t1\t1\t2\t60\t10\t40\t20\t90.5\tTEXT\n')
'''


def write_stub(directory: Path) -> str:
    path = directory / 'tesseract-stub'
    path.write_text(STUB_SOURCE.replace('{python}', sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


# ----------------------------------------------------------------------------------------------------------------
# Running the Actor
# ----------------------------------------------------------------------------------------------------------------


class Run:
    def __init__(self, code: int, log: str, items: list[dict], charges: list[dict], has_charging_log: bool) -> None:
        self.code, self.log, self.items, self.charges = code, log, items, charges
        self.has_charging_log = has_charging_log
        self.by_url: dict[str, list[dict]] = collections.defaultdict(list)
        for item in items:
            self.by_url[item.get('url')].append(item)

    def one(self, url: str) -> dict:
        found = self.by_url.get(url, [])
        return found[0] if found else {}

    @property
    def result_events(self) -> int:
        return sum(c.get('charged_count', 0) for c in self.charges if c.get('event_name') == 'result')


def read_dataset(directory: Path) -> list[dict]:
    if not directory.is_dir():
        return []
    files = sorted(p for p in directory.glob('*.json') if not p.name.startswith('__'))
    return [json.loads(p.read_text()) for p in files]


def run_actor(workdir: Path, name: str, actor_input: dict, *, ppe: bool, extra_env: dict | None = None) -> Run:
    """Run `python -m src` the way the platform would, with its own local storage directory."""
    storage = workdir / name / 'storage'
    input_dir = storage / 'key_value_stores' / 'default'
    input_dir.mkdir(parents=True)
    (input_dir / 'INPUT.json').write_text(json.dumps(actor_input))
    env = {k: v for k, v in os.environ.items() if not k.startswith(('APIFY_', 'ACTOR_', 'CRAWLEE_'))}
    env.update({'APIFY_LOCAL_STORAGE_DIR': str(storage), 'CRAWLEE_STORAGE_DIR': str(storage)})
    if ppe:
        env.update({'ACTOR_TEST_PAY_PER_EVENT': 'true', 'ACTOR_USE_CHARGING_LOG_DATASET': 'true'})
    env.update(extra_env or {})
    proc = subprocess.run(
        [sys.executable, '-m', 'src'], cwd=HERE, env=env, capture_output=True, text=True, timeout=300, check=False
    )
    charging_dir = storage / 'datasets' / 'charging-log'
    return Run(
        proc.returncode,
        proc.stdout + proc.stderr,
        read_dataset(storage / 'datasets' / 'default'),
        read_dataset(charging_dir),
        charging_dir.is_dir(),
    )


def has_words(text: str | None, words: list[str]) -> bool:
    lowered = (text or '').lower()
    return all(word.lower() in lowered for word in words)


def find_word(item: dict, text: str) -> dict | None:
    for word in item.get('words') or []:
        if word['text'].strip('.,').lower() == text.lower():
            return word
    return None


def close(a: dict | None, b: tuple[int, int, int, int], tolerance: int = 6) -> bool:
    if not a:
        return False
    return all(abs(a[key] - value) <= tolerance for key, value in zip(('left', 'top', 'width', 'height'), b))


# ----------------------------------------------------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------------------------------------------------


def test_static_files() -> None:
    print('Static checks')
    actor_dir = HERE / '.actor'
    parsed = {}
    for name in ('actor.json', 'input_schema.json', 'dataset_schema.json', 'output_schema.json'):
        try:
            parsed[name] = json.loads((actor_dir / name).read_text())
            check(f'.actor/{name} is valid JSON', True)
        except (OSError, ValueError) as exc:
            check(f'.actor/{name} is valid JSON', False, exc)
            return
    actor, schema, dataset = parsed['actor.json'], parsed['input_schema.json'], parsed['dataset_schema.json']
    check('actor.json: actorSpecification 1, version 0.1, buildTag latest',
          (actor.get('actorSpecification'), actor.get('version'), actor.get('buildTag')) == (1, '0.1', 'latest'), actor)
    check('actor.json: name is a slug and a title is set',
          bool(re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', actor.get('name', ''))) and bool(actor.get('title')))
    links = [actor.get('dockerfile'), actor.get('readme'), actor.get('input'), actor.get('storages', {}).get('dataset')]
    check('actor.json: Dockerfile, README, input schema and dataset schema links point to existing files',
          all(isinstance(link, str) and (actor_dir / link).is_file() for link in links), links)
    check('dataset schema has a default table view',
          any(v.get('display', {}).get('component') == 'table' for v in dataset.get('views', {}).values()))
    properties = schema.get('properties', {})
    check('input schema: schemaVersion 1 and every field has a title and a description',
          schema.get('schemaVersion') == 1 and all(p.get('title') and p.get('description') for p in properties.values()))

    source = (HERE / 'src' / 'main.py').read_text()
    read_in_code = set(re.findall(r"raw\.get\(\s*'(\w+)'", source))
    read_in_code |= set(re.findall(r"_(?:int|bool)_field\(\s*raw,\s*'(\w+)'", source))
    check('every input field read in the code exists in the input schema',
          bool(read_in_code) and read_in_code <= set(properties), sorted(read_in_code - set(properties)))
    check('every input schema field is read in the code', set(properties) <= read_in_code,
          sorted(set(properties) - read_in_code))

    sys.path.insert(0, str(HERE))
    from src import main as actor_main

    settings = actor_main.parse_input({'imageUrls': ['http://127.0.0.1/x.png']}, 'tesseract')
    defaults = {
        'languages': settings.languages,
        'outputDetail': 'words' if settings.words else 'text',
        'autoRotate': settings.auto_rotate,
        'grayscale': settings.grayscale,
        'upscaleSmallImages': settings.upscale,
        'maxImageSizeMb': settings.max_bytes // (1024 * 1024),
        'maxMegapixels': settings.max_megapixels,
        'timeoutSecs': settings.timeout_secs,
        'maxConcurrency': settings.max_concurrency,
    }
    schema_defaults = {key: properties.get(key, {}).get('default') for key in defaults}
    check('defaults in the input schema match the defaults in the code', schema_defaults == defaults,
          (schema_defaults, defaults))
    check('defaults are the ones the task asked for', defaults == {
        'languages': ['eng'], 'outputDetail': 'text', 'autoRotate': False, 'grayscale': True,
        'upscaleSmallImages': True, 'maxImageSizeMb': 20, 'maxMegapixels': 40, 'timeoutSecs': 30, 'maxConcurrency': 4,
    }, defaults)

    # A word at (20, 10, 40x8) in the OCR image, which is the original (100 x 50, or 50 x 100 when turned a
    # quarter) upscaled 2x and turned clockwise. E.g. 90 clockwise maps original (x, y) to (200 - y, x).
    word = {'text': 'x', 'confidence': 90.0, 'left': 20, 'top': 10, 'width': 40, 'height': 8}
    expected = {0: (10, 5, 20, 4), 90: (5, 70, 4, 20), 180: (70, 41, 20, 4), 270: (41, 10, 4, 20)}
    mapped = {}
    for clockwise, (width, height) in {0: (100, 50), 90: (50, 100), 180: (100, 50), 270: (50, 100)}.items():
        box = actor_main.map_box(word, clockwise, width * 2, height * 2, 2.0, width, height)
        mapped[clockwise] = (box['left'], box['top'], box['width'], box['height'])
    check('word boxes are mapped back through rotation and upscaling', mapped == expected, mapped)
    check('OCR jobs follow the CPU share of the run (1 per 4 GB on the platform)',
          [actor_main.ocr_slots(4, mb) for mb in (512, 1024, 4096, 8192, 32768)] == [1, 1, 1, 2, 4]
          and actor_main.ocr_slots(1, None) == 1)

    text = '\n'.join((HERE / name).read_text() for name in ('Dockerfile', 'requirements.txt'))
    check('Dockerfile uses the Apify Python base image, installs tesseract-ocr with apt and runs python -m src',
          'FROM apify/actor-python:' in text and 'tesseract-ocr' in text and 'apt-get install' in text
          and '"python", "-m", "src"' in text)
    pins = [line for line in (HERE / 'requirements.txt').read_text().splitlines() if line and not line.startswith('#')]
    check('requirements.txt pins every dependency', bool(pins) and all('==' in line for line in pins), pins)
    imported = {'apify': 'apify', 'aiohttp': 'aiohttp', 'PIL': 'pillow'}
    from importlib import metadata

    installed = {f'{dist}=={metadata.version(dist)}' for dist in imported.values()}
    check('requirements.txt pins are the versions this test runs with', installed == set(pins), (installed, pins))


def validate_items(items: list[dict], label: str) -> None:
    """Check items against the `fields` JSON schema of the dataset schema (the platform validates pushes with it)."""
    try:
        import jsonschema
    except ImportError:
        skip(f'{label}: dataset items match the dataset schema', 'python package "jsonschema" not installed')
        return
    fields = json.loads((HERE / '.actor' / 'dataset_schema.json').read_text())['fields']
    validator = jsonschema.Draft7Validator(fields)
    errors = [f'{item.get("url")}: {error.message}' for item in items for error in validator.iter_errors(item)]
    check(f'{label}: all {len(items)} dataset items match the dataset schema', bool(items) and not errors, errors[:3])


def main() -> int:
    started = time.monotonic()
    real_engine = shutil.which('tesseract') is not None and os.environ.get('SELFTEST_FORCE_STUB') != '1'
    installed_langs: set[str] = set()
    if real_engine:
        listing = subprocess.run(['tesseract', '--list-langs'], capture_output=True, text=True, check=False)
        installed_langs = {line.strip() for line in (listing.stdout or listing.stderr).splitlines()[1:]}
        real_engine = 'eng' in installed_langs
    workdir = Path(tempfile.mkdtemp(prefix='ocr-selftest-'))
    stub = write_stub(workdir)
    engine_env = {} if real_engine else {'TESSERACT_CMD': stub}
    if not real_engine:
        print('\n' + '!' * 100)
        print('!!! SKIPPED: Tesseract (with English data) is not installed here. OCR-CONTENT ASSERTIONS ARE SKIPPED;')
        print('!!! everything else is tested with a stub engine. Install it with: apt-get install -y tesseract-ocr')
        print('!' * 100 + '\n')
    osd = real_engine and 'osd' in installed_langs

    def engine_check(name: str, condition_fn, detail_fn=lambda: '') -> None:
        if real_engine:
            check(name, condition_fn(), detail_fn())
        else:
            skip(name, 'needs the real Tesseract engine')

    fixtures = workdir / 'fixtures'
    fixtures.mkdir()
    sentence_box = make_fixtures(fixtures)
    Handler.root = fixtures
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_address[1]}'

    try:
        test_static_files()

        # ---- Run A: everything at once, pay-per-event test mode on ------------------------------------------------
        print('Run A: mixed good and bad URLs, pay-per-event test mode')
        good = ['clear.png', 'lowres.png', 'clear.jpg', 'clear.webp', 'clear.tif', 'clear.bmp', 'anim.gif',
                'alpha.png', 'redirect.png', 'redirect2.png', 'flaky.png', 'clear.png?again=1']
        expected_errors = {
            f'{base}/missing.png': 'HTTP 404',
            f'{base}/notimage.png': 'Not a supported image',
            f'{base}/truncated.png': 'Could not decode',
            f'{base}/bomb.png': 'megapixels',
            f'{base}/bigfile.png': 'over the limit of 1 MB',
            f'{base}/bigstream.png': 'larger than the limit of 1 MB',
            f'{base}/loop.png': 'Too many redirects',
            f'{base}/always503.png': 'HTTP 503',
            f'{base}/redirect-ftp.png': 'not http(s)',
            'ftp://127.0.0.1/clear.png': 'Only http:// and https://',
            'file:///etc/passwd': 'Only http:// and https://',
            'not a url': 'Only http:// and https://',
            'http:///nohost.png': 'no host',
        }
        urls_a = [f'{base}/{name}' for name in good] + [f'{base}/blank.png'] + list(expected_errors)
        input_a = {'imageUrls': urls_a, 'maxImageSizeMb': 1, 'timeoutSecs': 20}
        run_a = run_actor(workdir, 'a', input_a, ppe=True, extra_env=engine_env)
        check('run A exits 0', run_a.code == 0, run_a.log[-1500:])
        check('run A: exactly one dataset item per input URL',
              collections.Counter(i.get('url') for i in run_a.items) == collections.Counter(urls_a),
              (len(run_a.items), len(urls_a)))
        wrong = {u: (run_a.one(u).get('status'), run_a.one(u).get('error')) for u in urls_a
                 if run_a.one(u).get('status') != ('error' if u in expected_errors else 'ok')}
        check('run A: every fixture has the expected status', not wrong, wrong)
        wrong = {u: run_a.one(u).get('error') for u, part in expected_errors.items()
                 if part not in (run_a.one(u).get('error') or '')}
        check('run A: every failed item says why (404, not an image, truncated, pixel limit, size limit, redirects, '
              '503, bad scheme)', not wrong, wrong)
        check('run A: failed items carry no result', all(
            run_a.one(u).get('text') is None and run_a.one(u).get('word_count') is None for u in expected_errors))
        keys = {'url', 'status', 'error', 'text', 'mean_confidence', 'word_count', 'language', 'width', 'height',
                'processing_ms'}
        check('run A: every item has all output fields, and no "words" in text mode',
              all(keys <= set(i) and 'words' not in i and isinstance(i['processing_ms'], int) for i in run_a.items))
        validate_items(run_a.items, 'run A')

        for name in good:
            item = run_a.one(f'{base}/{name}')
            engine_check(f'run A: sentence recovered from {name}',
                         lambda item=item: has_words(item.get('text'), KEY_WORDS) and item.get('word_count', 0) >= 8
                         and (item.get('mean_confidence') or 0) > 50 and item.get('language') == 'eng',
                         lambda item=item: (item.get('text'), item.get('mean_confidence'), item.get('error')))
        engine_check('run A: only the first GIF frame is read',
                     lambda: 'ignored' not in (run_a.one(f'{base}/anim.gif').get('text') or '').lower())
        check('run A: width and height are those of the original image (small image is upscaled only internally)',
              (run_a.one(f'{base}/lowres.png').get('width'), run_a.one(f'{base}/lowres.png').get('height')) == (350, 38)
              and (run_a.one(f'{base}/clear.jpg').get('width'), run_a.one(f'{base}/clear.jpg').get('height'))
              == (1400, 150))
        blank = run_a.one(f'{base}/blank.png')
        engine_check('run A: blank image is "ok" with empty text, 0 words and no confidence',
                     lambda: (blank.get('status'), blank.get('text'), blank.get('word_count'),
                              blank.get('mean_confidence')) == ('ok', '', 0, None), lambda: blank)
        bomb = run_a.one(f'{base}/bomb.png')
        check('run A: 900-megapixel PNG refused from its header, without decoding (reports 30000x30000, fast)',
              (bomb.get('width'), bomb.get('height')) == (30000, 30000) and bomb.get('processing_ms', 10**9) < 5000,
              bomb)
        check('run A: endless download without Content-Length is cut off at the size limit',
              0 < Handler.stream_sent < STREAM_TOTAL_BYTES // 2, Handler.stream_sent)
        check('run A: transient 503 is retried (flaky.png: 3 requests, then ok; always503.png: 3 requests, then error)',
              Handler.hits['/flaky.png'] == 3 and Handler.hits['/always503.png'] == 3
              and '3 attempts' in (run_a.one(f'{base}/always503.png').get('error') or ''),
              (Handler.hits['/flaky.png'], Handler.hits['/always503.png']))
        check('run A: permanent errors are not retried (404 requested once)', Handler.hits['/missing.png'] == 1,
              Handler.hits['/missing.png'])
        ok_a = sum(1 for i in run_a.items if i.get('status') == 'ok')
        check('run A: number of charged "result" events equals the number of "ok" items',
              run_a.has_charging_log and run_a.result_events == ok_a == len(good) + 1, (run_a.result_events, ok_a))
        check('run A: progress is logged', 'Progress:' in run_a.log and 'Finished:' in run_a.log)
        times = sorted(i['processing_ms'] for i in run_a.items if i.get('status') == 'ok')
        if times:
            print(f'  info  processing_ms of ok items: min {times[0]}, median {times[len(times) // 2]}, max {times[-1]}')

        # ---- Run B: the same input without the pay-per-event variables --------------------------------------------
        print('Run B: same input, Actor not monetised')
        Handler.hits.clear()
        run_b = run_actor(workdir, 'b', input_a, ppe=False, extra_env=engine_env)
        check('run B exits 0 without the pay-per-event variables', run_b.code == 0, run_b.log[-1500:])
        check('run B: same items and statuses as run A, nothing charged',
              sorted((i.get('url'), i.get('status')) for i in run_b.items)
              == sorted((i.get('url'), i.get('status')) for i in run_a.items)
              and not run_b.charges and 'Ignored attempt to charge' not in run_b.log, len(run_b.items))

        # ---- Run C: word boxes and auto-rotate ----------------------------------------------------------------------
        print('Run C: word boxes and auto-rotate')
        names_c = ['para.png', 'para_ccw90.png', 'para_180.png', 'para_ccw270.png', 'lowres.png', 'blank.png']
        input_c = {'imageUrls': [f'{base}/{n}' for n in names_c], 'outputDetail': 'words', 'autoRotate': True}
        run_c = run_actor(workdir, 'c', input_c, ppe=True, extra_env=engine_env)
        check('run C exits 0 with one "ok" item per URL',
              run_c.code == 0 and sorted(i.get('url') for i in run_c.items) == sorted(input_c['imageUrls'])
              and all(i.get('status') == 'ok' for i in run_c.items), run_c.log[-1500:])
        check('run C: charged "result" events equal "ok" items', run_c.result_events == len(names_c),
              run_c.result_events)
        validate_items(run_c.items, 'run C')

        def boxes_ok(item: dict) -> bool:
            words = item.get('words')
            return isinstance(words, list) and len(words) == item.get('word_count') and all(
                set(w) == {'text', 'confidence', 'left', 'top', 'width', 'height'} and 0 <= w['confidence'] <= 100
                and w['left'] >= 0 and w['top'] >= 0 and w['width'] > 0 and w['height'] > 0
                and w['left'] + w['width'] <= item['width'] and w['top'] + w['height'] <= item['height']
                for w in words)

        check('run C: every item has a word list; every box has text, confidence and lies inside the image',
              all(boxes_ok(i) for i in run_c.items), [i.get('url') for i in run_c.items if not boxes_ok(i)])
        upright, low = run_c.one(f'{base}/para.png'), run_c.one(f'{base}/lowres.png')
        engine_check('run C: upright page read, rotation 0',
                     lambda: has_words(upright.get('text'), PARAGRAPH_KEY_WORDS) and upright.get('rotation') == 0,
                     lambda: (upright.get('text'), upright.get('rotation')))
        # lowres.png is clear.png at 1/4 size, so the sentence must start and end at 1/4 of where it was drawn.
        first, last = find_word(low, 'The') or {}, find_word(low, 'dog') or {}
        engine_check('run C: boxes of the upscaled small image are in original pixels (sentence start and end match)',
                     lambda: abs(first.get('left', -99) - sentence_box[0] / 4) <= 4
                     and abs(last.get('left', -99) + last.get('width', 0) - sentence_box[2] / 4) <= 4,
                     lambda: (first, last, sentence_box))
        engine_check('run C: blank image gives an empty word list', lambda: run_c.one(f'{base}/blank.png').get('words') == [])
        if osd:
            anchor = find_word(upright, 'Sphinx') or {}
            left, top, w, h = (anchor.get(k, -99) for k in ('left', 'top', 'width', 'height'))
            # Where the word "Sphinx" must be in each rotated file, given where it is in the upright 1400 x 520 page.
            cases = {
                'para_ccw90.png': (90, (top, 1400 - (left + w), h, w)),
                'para_180.png': (180, (1400 - (left + w), 520 - (top + h), w, h)),
                'para_ccw270.png': (270, (520 - (top + h), left, h, w)),
            }
            for name, (clockwise, box) in cases.items():
                item = run_c.one(f'{base}/{name}')
                check(f'run C: auto-rotate fixes {name} (turned {clockwise} clockwise, text recovered)',
                      item.get('rotation') == clockwise and has_words(item.get('text'), PARAGRAPH_KEY_WORDS),
                      (item.get('rotation'), item.get('text')))
                check(f'run C: word boxes of {name} are reported in the original, unrotated pixel coordinates',
                      close(find_word(item, 'Sphinx'), box), (find_word(item, 'Sphinx'), box))
        else:
            skip('run C: auto-rotate assertions (3 rotated pages, text and box positions)',
                 'needs the real Tesseract engine with "osd" data')

        # ---- Run D: slow response beyond the timeout, and total failure ----------------------------------------------
        print('Run D: slow response and total failure')
        Handler.hits.clear()
        input_d = {'imageUrls': [f'{base}/slow.png', f'{base}/missing.png'], 'timeoutSecs': 1}
        run_d = run_actor(workdir, 'd', input_d, ppe=True, extra_env=engine_env)
        slow = run_d.one(f'{base}/slow.png')
        check('run D: response slower than the timeout becomes an error item after 3 attempts',
              slow.get('status') == 'error' and 'Timed out after 1 s' in (slow.get('error') or '')
              and '3 attempts' in (slow.get('error') or '') and Handler.hits['/slow.png'] == 3,
              (slow, Handler.hits['/slow.png']))
        check('run D: when every image fails the run exits non-zero, still with one item per URL and no charge',
              run_d.code != 0 and len(run_d.items) == 2 and run_d.result_events == 0, (run_d.code, len(run_d.items)))

        # ---- Run E: the user's spending limit ------------------------------------------------------------------------
        print('Run E: maximum charge reached')
        input_e = {'imageUrls': [f'{base}/clear.png?n={n}' for n in range(6)]}
        run_e = run_actor(workdir, 'e', input_e, ppe=True, extra_env={**engine_env, 'ACTOR_MAX_TOTAL_CHARGE_USD': '4'})
        ok_e = sum(1 for i in run_e.items if i.get('status') == 'ok')
        check('run E: stops cleanly (exit 0, log line) once the maximum charge is reached, before all 6 images',
              run_e.code == 0 and 'maximum charge' in run_e.log and 0 < ok_e < 6, (run_e.code, ok_e, run_e.log[-800:]))
        check('run E: charged "result" events equal "ok" items', run_e.result_events == ok_e == len(run_e.items),
              (run_e.result_events, ok_e, len(run_e.items)))

        # ---- Run F: invalid input -----------------------------------------------------------------------------------
        print('Run F: invalid input')
        one_url = [f'{base}/clear.png']
        bad_inputs = {
            'no imageUrls': {},
            'empty imageUrls': {'imageUrls': []},
            'imageUrls not strings': {'imageUrls': [{'url': one_url[0]}]},
            'language not installed': {'imageUrls': one_url, 'languages': ['zzz']},
            'language code with path characters': {'imageUrls': one_url, 'languages': ['../eng']},
            'unknown outputDetail': {'imageUrls': one_url, 'outputDetail': 'pdf'},
            'maxConcurrency 0': {'imageUrls': one_url, 'maxConcurrency': 0},
            'timeoutSecs as text': {'imageUrls': one_url, 'timeoutSecs': 'soon'},
        }
        for number, (label, bad) in enumerate(bad_inputs.items()):
            run_f = run_actor(workdir, f'f{number}', bad, ppe=True, extra_env=engine_env)
            check(f'run F: {label} -> non-zero exit, clear message, no items',
                  run_f.code != 0 and 'Invalid input:' in run_f.log and not run_f.items
                  and 'Traceback' not in run_f.log, (run_f.code, run_f.log[-600:]))

        # ---- Run G: stub engine ---------------------------------------------------------------------------------------
        print('Run G: stub engine (OCR timeout; engine fallback used when Tesseract is missing)')
        stub_env = {'TESSERACT_CMD': stub}
        run_g = run_actor(workdir, 'g', {'imageUrls': [f'{base}/clear.png', f'{base}/missing.png'],
                                         'outputDetail': 'words', 'autoRotate': True}, ppe=True, extra_env=stub_env)
        stub_item = run_g.one(f'{base}/clear.png')
        check('run G: with the stub engine the pipeline still produces one ok and one error item and one charge',
              run_g.code == 0 and stub_item.get('text') == 'STUB TEXT' and stub_item.get('word_count') == 2
              and stub_item.get('mean_confidence') == 91.0 and len(run_g.items) == 2 and run_g.result_events == 1,
              (run_g.code, stub_item, run_g.log[-600:]))
        began = time.monotonic()
        run_h = run_actor(workdir, 'h', {'imageUrls': [f'{base}/clear.png'], 'timeoutSecs': 1}, ppe=True,
                          extra_env={**stub_env, 'STUB_SLEEP_SECS': '30'})
        timed_out = run_h.one(f'{base}/clear.png')
        check('run G: OCR that takes longer than the timeout is killed and reported as an error, not charged',
              timed_out.get('status') == 'error' and 'OCR timed out after 1 s' in (timed_out.get('error') or '')
              and run_h.result_events == 0 and time.monotonic() - began < 20, (timed_out, run_h.log[-600:]))

        if real_engine and 'spa' in installed_langs:
            print('Run I: two languages')
            run_i = run_actor(workdir, 'i', {'imageUrls': [f'{base}/clear.png'], 'languages': ['eng', 'spa']}, ppe=True)
            item = run_i.one(f'{base}/clear.png')
            check('run I: two languages are passed to Tesseract as "eng+spa"',
                  run_i.code == 0 and item.get('language') == 'eng+spa' and has_words(item.get('text'), KEY_WORDS), item)
        else:
            skip('run I: two languages', 'needs the real Tesseract engine with Spanish data')
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)

    total = passed + failed
    print(f'\n{skipped} check(s) skipped, {time.monotonic() - started:.1f} s')
    if failed:
        print(f'SELFTEST FAIL {passed}/{total}')
        return 1
    if not real_engine:
        print('!!! SKIPPED: engine-dependent assertions did not run (no Tesseract). See the note at the top.')
    print(f'SELFTEST PASS {passed}/{total}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
