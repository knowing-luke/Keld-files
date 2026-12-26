#!/usr/bin/env python3
"""Self-test for the PDF Text Extractor Actor.

Run from the Actor folder:  python3 selftest.py
Prints `SELFTEST PASS n/n` and exits 0 when every check passes.

What it does:
  * generates PDF fixtures in a temp directory (reportlab - a test-only dependency, see requirements-dev.txt),
  * serves them from a local HTTP server on 127.0.0.1 (no public internet is used),
  * runs the Actor as a subprocess (`python -m src`) against local storage, with and without the
    pay-per-event test variables, and checks dataset items, key-value store records and charged events,
  * validates the files in .actor/ and checks them against the code.
"""

from __future__ import annotations

import json
import os
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

MARKERS = ('ALPHA-PAGE-ONE-7391', 'BRAVO-PAGE-TWO-4826', 'CHARLIE-PAGE-THREE-1057')
HEADING = 'Self Test Heading'
META_TITLE = 'Selftest Metadata Title'
META_AUTHOR = 'Ada Selftest'
BIG_PAGES = 500
SLOW_SECS = 6.0
ISO_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}')

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: object = '') -> bool:
    CHECKS.append((name, bool(condition), str(detail)))
    if not condition:
        print(f'  FAIL  {name}  {detail}')
    return bool(condition)


# ------------------------------------------------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------------------------------------------------

def make_fixtures(folder: Path) -> dict[str, bytes]:
    from PIL import Image, ImageDraw
    from reportlab.lib import pdfencrypt
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    def three_pages(path: Path, encrypt=None, title: str | None = None, author: str | None = None) -> None:
        pdf = canvas.Canvas(str(path), pagesize=letter, encrypt=encrypt)
        if title:
            pdf.setTitle(title)
        if author:
            pdf.setAuthor(author)
        for number, marker in enumerate(MARKERS, start=1):
            if number == 1:
                pdf.setFont('Helvetica-Bold', 24)
                pdf.drawString(72, 720, HEADING)
            pdf.setFont('Helvetica', 11)
            pdf.drawString(72, 680, f'Marker {marker} appears on page {number}.')
            pdf.drawString(72, 666, 'This fixture line gives the page enough ordinary body text.')
            pdf.drawString(72, 630, 'A second paragraph follows after a larger vertical gap.')
            pdf.showPage()
        pdf.save()

    three_pages(folder / 'three_pages.pdf')
    three_pages(folder / 'metadata.pdf', title=META_TITLE, author=META_AUTHOR)
    three_pages(folder / 'protected.pdf',
                encrypt=pdfencrypt.StandardEncryption('user-secret', ownerPassword='owner-secret', strength=128))
    three_pages(folder / 'owner_only.pdf',
                encrypt=pdfencrypt.StandardEncryption('', ownerPassword='owner-secret', strength=128))

    # Image-only PDF: two pages, each a full-page picture and no text layer (what a scanner produces).
    picture = Image.new('RGB', (425, 550), (235, 235, 230))
    draw = ImageDraw.Draw(picture)
    for row in range(40, 500, 18):
        draw.rectangle((40, row, 380, row + 6), fill=(60, 60, 60))
    pdf = canvas.Canvas(str(folder / 'image_only.pdf'), pagesize=letter)
    for _ in range(2):
        pdf.drawImage(ImageReader(picture), 36, 36, width=540, height=720)
        pdf.showPage()
    pdf.save()

    # A real text PDF with very little text, a blank page, and a text page followed by a scanned page:
    # none of these may be reported as "probably scanned".
    pdf = canvas.Canvas(str(folder / 'short_text.pdf'), pagesize=letter)
    pdf.setFont('Helvetica', 11)
    pdf.drawString(72, 700, 'Hello PDF')
    pdf.showPage()
    pdf.save()
    pdf = canvas.Canvas(str(folder / 'blank.pdf'), pagesize=letter)
    pdf.showPage()
    pdf.save()
    pdf = canvas.Canvas(str(folder / 'mixed.pdf'), pagesize=letter)
    pdf.setFont('Helvetica', 11)
    pdf.drawString(72, 700, 'MIXED-TEXT-PAGE-5512 is an ordinary page with a text layer.')
    pdf.showPage()
    pdf.drawImage(ImageReader(picture), 36, 36, width=540, height=720)
    pdf.showPage()
    pdf.save()

    # A one-page document: the page range 2-3 selects nothing in it.
    pdf = canvas.Canvas(str(folder / 'single_page.pdf'), pagesize=letter)
    pdf.setFont('Helvetica', 11)
    pdf.drawString(72, 700, 'A single page document used for the page range test, with enough text.')
    pdf.showPage()
    pdf.save()

    # A large document: more than 5 MB of text, which must be moved to the key-value store.
    pdf = canvas.Canvas(str(folder / 'big.pdf'), pagesize=letter, pageCompression=1)
    filler = 'lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt ut labore '
    for page in range(1, BIG_PAGES + 1):
        text = pdf.beginText(36, 760)
        text.setFont('Courier', 7)
        text.setLeading(8)
        for line in range(90):
            text.textLine((f'L{page:04d}-{line:03d} ' + filler * 2)[:124])
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()

    (folder / 'corrupt.pdf').write_bytes(b'%PDF-1.4\n' + bytes(range(256)) * 64 + b'\n%%EOF\n')
    (folder / 'oversize.pdf').write_bytes(b'%PDF-1.4\n' + b'0' * (1536 * 1024))
    (folder / 'page.html').write_bytes(b'<!doctype html><html><body><h1>This is not a PDF</h1></body></html>')
    return {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}


# ------------------------------------------------------------------------------------------------------------
# Local HTTP server
# ------------------------------------------------------------------------------------------------------------

class FixtureServer:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.hits: Counter[str] = Counter()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_args) -> None:  # keep the test output quiet
                return

            def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split('?')[0]
                owner.hits[path] += 1
                try:
                    self._route(path)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _route(self, path: str) -> None:
                files = owner.files
                name = path.lstrip('/')
                if path == '/redirect':
                    self._send(302, b'', 'text/plain', {'Location': '/three_pages.pdf'})
                elif path == '/redirect-loop':
                    self._send(302, b'', 'text/plain', {'Location': '/redirect-loop'})
                elif path == '/flaky.pdf':
                    if owner.hits[path] == 1:
                        self._send(503, b'try again', 'text/plain')
                    else:
                        self._send(200, files['three_pages.pdf'], 'application/pdf')
                elif path == '/slow.pdf':
                    time.sleep(SLOW_SECS)
                    self._send(200, files['three_pages.pdf'], 'application/pdf')
                elif path == '/octet.pdf':
                    self._send(200, files['three_pages.pdf'], 'application/octet-stream')
                elif path == '/not-pdf.pdf':
                    self._send(200, files['page.html'], 'text/html; charset=utf-8')
                elif path == '/oversize-chunked.pdf':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/pdf')
                    self.send_header('Transfer-Encoding', 'chunked')
                    self.end_headers()
                    body = files['oversize.pdf']
                    for start in range(0, len(body), 65536):
                        chunk = body[start:start + 65536]
                        self.wfile.write(f'{len(chunk):x}\r\n'.encode() + chunk + b'\r\n')
                    self.wfile.write(b'0\r\n\r\n')
                elif name in files and name.endswith('.pdf'):
                    self._send(200, files[name], 'application/pdf')
                else:
                    self._send(404, b'not found', 'text/plain')

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        self.base = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


# ------------------------------------------------------------------------------------------------------------
# Running the Actor
# ------------------------------------------------------------------------------------------------------------

class Run:
    def __init__(self, name: str, storage: Path, returncode: int, log: str, seconds: float, cpu_seconds: float) -> None:
        self.name, self.storage, self.returncode, self.log = name, storage, returncode, log
        self.seconds, self.cpu_seconds = seconds, cpu_seconds

    def _dataset(self, name: str) -> list[dict]:
        folder = self.storage / 'datasets' / name
        if not folder.is_dir():
            return []
        return [json.loads(path.read_text(encoding='utf-8'))
                for path in sorted(folder.glob('*.json')) if not path.name.startswith('__')]

    @property
    def items(self) -> list[dict]:
        return self._dataset('default')

    @property
    def result_events(self) -> int:
        return sum(entry.get('charged_count', 0) for entry in self._dataset('charging-log')
                   if entry.get('event_name') == 'result')

    @property
    def has_charging_log(self) -> bool:
        return (self.storage / 'datasets' / 'charging-log').is_dir()

    def by_url(self) -> dict[str, dict]:
        return {item['url']: item for item in self.items}

    def record(self, key: str) -> Path:
        return self.storage / 'key_value_stores' / 'default' / key


def run_actor(name: str, base_dir: Path, actor_input: object, *, pay_per_event: bool, extra_env: dict | None = None,
              reuse_storage: bool = False, timeout: float = 300) -> Run:
    storage = base_dir / f'storage-{name}'
    if not reuse_storage:
        shutil.rmtree(storage, ignore_errors=True)
        input_dir = storage / 'key_value_stores' / 'default'
        input_dir.mkdir(parents=True)
        if actor_input is not None:
            (input_dir / 'INPUT.json').write_text(json.dumps(actor_input), encoding='utf-8')

    # A clean environment: nothing from the caller's Apify/proxy setup may influence the run.
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(('APIFY_', 'ACTOR_', 'CRAWLEE_'))
           and key.upper() not in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY')}
    env.update({
        'APIFY_LOCAL_STORAGE_DIR': str(storage),
        'CRAWLEE_STORAGE_DIR': str(storage),
        'PYTHONUNBUFFERED': '1',
    })
    if pay_per_event:
        env.update({'ACTOR_TEST_PAY_PER_EVENT': 'true', 'ACTOR_USE_CHARGING_LOG_DATASET': 'true'})
    env.update(extra_env or {})

    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.monotonic()
    completed = subprocess.run([sys.executable, '-m', 'src'], cwd=ROOT, env=env, capture_output=True, text=True,
                               timeout=timeout, check=False)
    seconds = time.monotonic() - started
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime)
    log = completed.stdout + completed.stderr
    if os.environ.get('SELFTEST_VERBOSE'):
        print(f'----- run {name} (exit {completed.returncode}, {seconds:.1f} s) -----\n{log}')
    return Run(name, storage, completed.returncode, log, seconds, cpu)


# ------------------------------------------------------------------------------------------------------------
# Schema helpers
# ------------------------------------------------------------------------------------------------------------

JSON_TYPES = {
    'string': str, 'integer': int, 'number': (int, float), 'boolean': bool, 'array': list, 'object': dict,
    'null': type(None),
}


def schema_errors(value: object, schema: dict, path: str = '$') -> list[str]:
    """A small JSON Schema validator covering what dataset_schema.json uses (type, enum, properties, items)."""
    errors: list[str] = []
    types = schema.get('type')
    if types is not None:
        allowed = [types] if isinstance(types, str) else types
        matches = any(
            isinstance(value, JSON_TYPES[name]) and not (name in ('integer', 'number') and isinstance(value, bool))
            for name in allowed
        )
        if not matches:
            return [f'{path}: expected {allowed}, got {type(value).__name__}']
    if 'enum' in schema and value not in schema['enum']:
        errors.append(f'{path}: {value!r} not in {schema["enum"]}')
    if isinstance(value, dict):
        for key in schema.get('required', []):
            if key not in value:
                errors.append(f'{path}: missing required {key!r}')
        properties = schema.get('properties', {})
        for key, sub_value in value.items():
            if key in properties:
                errors.extend(schema_errors(sub_value, properties[key], f'{path}.{key}'))
            elif schema.get('additionalProperties') is False:
                errors.append(f'{path}: unexpected property {key!r}')
    if isinstance(value, list) and 'items' in schema:
        for position, sub_value in enumerate(value):
            errors.extend(schema_errors(sub_value, schema['items'], f'{path}[{position}]'))
    return errors


def check_definition_files() -> dict:
    actor_dir = ROOT / '.actor'
    try:
        actor = json.loads((actor_dir / 'actor.json').read_text(encoding='utf-8'))
        check('actor.json is valid JSON', True)
    except (OSError, ValueError) as exc:
        check('actor.json is valid JSON', False, exc)
        return {}
    check('actor.json: actorSpecification is 1', actor.get('actorSpecification') == 1)
    check('actor.json: name is a slug', bool(re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', actor.get('name', ''))),
          actor.get('name'))
    check('actor.json: version "0.1" and buildTag "latest"',
          actor.get('version') == '0.1' and actor.get('buildTag') == 'latest')
    check('actor.json: title and description present', bool(actor.get('title')) and bool(actor.get('description')))
    references = {
        'dockerfile': actor.get('dockerfile'), 'readme': actor.get('readme'), 'input': actor.get('input'),
        'dataset': (actor.get('storages') or {}).get('dataset'), 'output': actor.get('output'),
    }
    for label, reference in references.items():
        exists = isinstance(reference, str) and (actor_dir / reference).resolve().is_file()
        check(f'actor.json: "{label}" points to an existing file', exists, reference)

    try:
        schema = json.loads((actor_dir / 'input_schema.json').read_text(encoding='utf-8'))
        check('input_schema.json is valid JSON', True)
    except (OSError, ValueError) as exc:
        check('input_schema.json is valid JSON', False, exc)
        return {}
    properties = schema.get('properties', {})
    check('input schema: title, type object, schemaVersion 1',
          bool(schema.get('title')) and schema.get('type') == 'object' and schema.get('schemaVersion') == 1)
    problems = []
    for key, spec in properties.items():
        if not spec.get('title') or not spec.get('description'):
            problems.append(f'{key}: title/description missing')
        if spec.get('type') not in ('string', 'array', 'object', 'boolean', 'integer', 'number'):
            problems.append(f'{key}: bad type')
        if spec.get('type') in ('string', 'array') and not spec.get('editor'):
            problems.append(f'{key}: editor is required for {spec.get("type")}')
        for keyword in ('default', 'prefill'):
            if keyword in spec and schema_errors(spec[keyword], {'type': spec.get('type')}):
                problems.append(f'{key}: {keyword} does not match type')
    check('input schema: every field has title, description, valid type and editor', not problems, problems)
    check('input schema: required fields are defined',
          set(schema.get('required', [])) <= set(properties) and 'urls' in schema.get('required', []))
    check('input schema: no field is both required and has a default',
          not [key for key in schema.get('required', []) if 'default' in properties.get(key, {})])

    # Every input field read in code exists in the schema, and the schema has no field the code ignores.
    source = ''.join(path.read_text(encoding='utf-8') for path in sorted((ROOT / 'src').glob('*.py')))
    read_in_code = set(re.findall(r"_(?:field|integer|boolean)\(\s*raw,\s*'([A-Za-z0-9_]+)'", source))
    check('input fields read in code exist in the schema', read_in_code and read_in_code <= set(properties),
          sorted(read_in_code - set(properties)))
    check('schema fields are all read in code', set(properties) <= read_in_code, sorted(set(properties) - read_in_code))
    check('raw input is read in one place only (_field)', source.count('raw.get(') == 1, source.count('raw.get('))

    from src.inputs import InputError, check_url, parse_input, parse_page_range

    cfg = parse_input({'urls': ['https://example.com/a.pdf']})
    defaults = {key: spec.get('default') for key, spec in properties.items()}
    check('schema defaults equal code defaults',
          (defaults.get('outputFormat'), defaults.get('perPage'), defaults.get('maxFileSizeMb'),
           defaults.get('maxPages'), defaults.get('timeoutSecs'), defaults.get('maxConcurrency'),
           defaults.get('includeMetadata'))
          == (cfg.output_format, cfg.per_page, cfg.max_file_size_bytes // (1024 * 1024), cfg.max_pages,
              cfg.timeout_secs, cfg.max_concurrency, cfg.include_metadata),
          defaults)
    check('pageRange parser: "1-5,8" and "10-"',
          parse_page_range('1-5, 8') == [(1, 5), (8, 8)] and parse_page_range('10-') == [(10, None)])
    bad_ranges = 0
    for bad in ('0', '5-2', 'a-b', '1,,2', '-3', '1-2-3'):
        try:
            parse_page_range(bad)
        except InputError:
            bad_ranges += 1
    check('pageRange parser rejects malformed ranges', bad_ranges == 6, bad_ranges)
    pattern = properties.get('pageRange', {}).get('pattern')
    check('pageRange schema pattern agrees with the parser',
          bool(pattern) and all(re.search(pattern, good) for good in ('1-5,8', '10-', ' 2 , 4-6 '))
          and not any(re.search(pattern, bad) for bad in ('a-b', '1,,2', '-3', '1-2-3')), pattern)
    check('URL check: http/https accepted, others rejected',
          check_url('https://example.com/a.pdf')[1] is None and check_url({'url': 'http://example.com/a.pdf'})[1] is None
          and all(check_url(bad)[1] for bad in ('ftp://example.com/a.pdf', 'file:///etc/passwd', 'example.com/a.pdf',
                                                '', None, 'http:///nohost.pdf')))

    try:
        dataset = json.loads((actor_dir / 'dataset_schema.json').read_text(encoding='utf-8'))
        check('dataset_schema.json is valid JSON', True)
    except (OSError, ValueError) as exc:
        check('dataset_schema.json is valid JSON', False, exc)
        return {}
    fields = dataset.get('fields', {}).get('properties', {})
    views = dataset.get('views', {})
    first_view = next(iter(views.values()), {})
    check('dataset schema: default view is a table', first_view.get('display', {}).get('component') == 'table')
    view_fields = [name for view in views.values() for name in view.get('transformation', {}).get('fields', [])]
    check('dataset schema: view fields are defined in "fields"', view_fields and set(view_fields) <= set(fields),
          sorted(set(view_fields) - set(fields)))
    try:
        output = json.loads((actor_dir / 'output_schema.json').read_text(encoding='utf-8'))
        check('output_schema.json is valid JSON with templates',
              output.get('actorOutputSchemaVersion') == 1
              and all('template' in spec and 'title' in spec for spec in output.get('properties', {}).values()))
    except (OSError, ValueError) as exc:
        check('output_schema.json is valid JSON with templates', False, exc)
    return dataset.get('fields', {})


def check_items_against_schema(label: str, items: list[dict], fields_schema: dict) -> None:
    errors: list[str] = []
    known = set(fields_schema.get('properties', {}))
    for item in items:
        errors.extend(schema_errors(item, fields_schema))
        errors.extend(f'undeclared field {key!r}' for key in item if key not in known)
    check(f'{label}: dataset items match dataset_schema.json fields', bool(items) and not errors, errors[:5])


def check_worker_limits(fixtures_dir: Path, work_dir: Path) -> None:
    """Direct checks of the extraction worker and of how the Actor supervises it (time limits, crashes)."""
    import asyncio

    from src import main as actor_main
    from src import worker
    from src.inputs import parse_input

    check('worker: PDF dates become ISO 8601, unparseable ones are kept',
          worker.parse_pdf_date("D:20240410211143+02'00'") == '2024-04-10T21:11:43+02:00'
          and worker.parse_pdf_date('D:20070223175637Z') == '2007-02-23T17:56:37+00:00'
          and worker.parse_pdf_date('D:2019') == '2019-01-01T00:00:00'
          and worker.parse_pdf_date('last tuesday') == 'last tuesday')
    check('worker: end-of-line hyphen markers and control characters are cleaned',
          worker.clean_text('trans\x02duction\r\nline two \r\n\x00\x07end') == 'trans-\nduction\nline two\nend')
    check('worker: page selection is sorted, unique and clipped to the document',
          worker.select_pages([[8, 8], [1, 3], [2, None]], 5) == [1, 2, 3, 4, 5]
          and worker.select_pages([[7, 9]], 5) == [] and worker.select_pages(None, 2) == [1, 2])

    job = {'pdf_path': str(fixtures_dir / 'three_pages.pdf'), 'output_format': 'text', 'page_ranges': None,
           'max_pages': 500, 'include_metadata': False, 'time_limit_secs': 1e-9}
    limited = worker.extract(job)
    check('worker: soft time limit returns the pages read so far, marked truncated',
          limited.get('ok') is True and len(limited['pages']) == 1 and limited['truncated'] is True
          and 'time limit' in ' '.join(limited['notes']) and MARKERS[0] in limited['pages'][0]['text'], limited)

    cfg = parse_input({'urls': ['http://127.0.0.1/x.pdf']})
    hang = work_dir / 'hang_worker.py'
    hang.write_text('import time\ntime.sleep(60)\n', encoding='utf-8')
    crash = work_dir / 'crash_worker.py'
    crash.write_text('import os, signal\nos.kill(os.getpid(), signal.SIGSEGV)\n', encoding='utf-8')
    broken = work_dir / 'broken_worker.py'
    broken.write_text('import sys\nsys.stderr.write("boom")\nsys.exit(3)\n', encoding='utf-8')

    began = time.monotonic()
    hung = asyncio.run(actor_main.run_worker(fixtures_dir / 'three_pages.pdf', cfg, work_dir, 901,
                                             time_limit=0.5, kill_grace=0.5, worker_path=hang))
    check('supervisor: a worker that hangs is killed at the hard limit and reported as an error',
          hung.get('ok') is False and hung.get('code') == 'timeout' and time.monotonic() - began < 10, hung)
    crashed = asyncio.run(actor_main.run_worker(fixtures_dir / 'three_pages.pdf', cfg, work_dir, 902,
                                                worker_path=crash))
    check('supervisor: a worker killed by a signal (parser crash) is reported as an error',
          crashed.get('ok') is False and 'signal 11' in crashed.get('error', ''), crashed)
    failed = asyncio.run(actor_main.run_worker(fixtures_dir / 'three_pages.pdf', cfg, work_dir, 903,
                                               worker_path=broken))
    check('supervisor: a worker that exits without a result is reported with its exit code',
          failed.get('ok') is False and 'code 3' in failed.get('error', '') and 'boom' in failed.get('error', ''),
          failed)
    leftovers = [path.name for path in work_dir.iterdir() if path.name.startswith('90')]
    check('supervisor: job and result files are removed', not leftovers, leftovers)
    env = actor_main.worker_env()
    check('supervisor: no Apify variables or secrets are passed to the parser process',
          not [key for key in env if key.startswith(('APIFY_', 'ACTOR_')) or 'TOKEN' in key.upper()])


# ------------------------------------------------------------------------------------------------------------
# The test
# ------------------------------------------------------------------------------------------------------------

def main() -> int:
    started = time.monotonic()
    fields_schema = check_definition_files()

    with tempfile.TemporaryDirectory(prefix='pdf-selftest-') as tmp:
        base_dir = Path(tmp)
        fixtures_dir = base_dir / 'fixtures'
        fixtures_dir.mkdir()
        files = make_fixtures(fixtures_dir)
        server = FixtureServer(files)
        base = server.base
        try:
            unit_dir = base_dir / 'unit'
            unit_dir.mkdir()
            check_worker_limits(fixtures_dir, unit_dir)

            # ---------------- Run A: the main mix, pay-per-event test mode ----------------
            expected = {
                f'{base}/three_pages.pdf': 'ok',
                f'{base}/metadata.pdf': 'ok',
                f'{base}/image_only.pdf': 'ok',
                f'{base}/short_text.pdf': 'ok',
                f'{base}/blank.pdf': 'ok',
                f'{base}/mixed.pdf': 'ok',
                f'{base}/owner_only.pdf': 'ok',
                f'{base}/octet.pdf': 'ok',
                f'{base}/redirect': 'ok',
                f'{base}/flaky.pdf': 'ok',
                f'{base}/protected.pdf': 'error',
                f'{base}/corrupt.pdf': 'error',
                f'{base}/not-pdf.pdf': 'error',
                f'{base}/missing.pdf': 'error',
                f'{base}/oversize.pdf': 'error',
                f'{base}/oversize-chunked.pdf': 'error',
                f'{base}/slow.pdf': 'error',
                f'{base}/redirect-loop': 'error',
                'ftp://127.0.0.1/file.pdf': 'error',
                'file:///etc/passwd': 'error',
            }
            main_input = {'urls': list(expected), 'timeoutSecs': 2, 'maxFileSizeMb': 1}
            ok_expected = sum(1 for status in expected.values() if status == 'ok')

            run_a = run_actor('a', base_dir, main_input, pay_per_event=True)
            items = run_a.by_url()
            check('A: exit code 0', run_a.returncode == 0, run_a.log[-1500:])
            check('A: one dataset item per input URL',
                  len(run_a.items) == len(expected) and set(items) == set(expected), len(run_a.items))
            wrong = {url: items.get(url, {}).get('status') for url, status in expected.items()
                     if items.get(url, {}).get('status') != status}
            check('A: status is correct for every fixture', not wrong, wrong)
            check('A: charged `result` events equal the number of ok items',
                  run_a.result_events == ok_expected == sum(1 for item in run_a.items if item['status'] == 'ok'),
                  f'events={run_a.result_events} ok={ok_expected}')
            check('A: error items carry an error message, ok items do not',
                  all(bool(item['error']) == (item['status'] == 'error') for item in run_a.items))
            check_items_against_schema('A', run_a.items, fields_schema)

            good = items.get(f'{base}/three_pages.pdf', {})
            text = good.get('text') or ''
            positions = [text.find(marker) for marker in MARKERS]
            check('A: 3-page PDF - all known strings present, in page order',
                  all(position >= 0 for position in positions) and positions == sorted(positions), positions)
            check('A: 3-page PDF - page_count 3, pages_extracted 3, char_count matches text',
                  (good.get('page_count'), good.get('pages_extracted'), good.get('char_count')) == (3, 3, len(text)),
                  good.get('char_count'))
            check('A: 3-page PDF - not scanned, not truncated, size_bytes exact, no pages list by default',
                  good.get('is_probably_scanned') is False and good.get('truncated') is False
                  and good.get('size_bytes') == len(files['three_pages.pdf']) and 'pages' not in good
                  and good.get('output_format') == 'text')

            meta = items.get(f'{base}/metadata.pdf', {}).get('metadata') or {}
            check('A: metadata - title, author and ISO creation date',
                  meta.get('title') == META_TITLE and meta.get('author') == META_AUTHOR
                  and bool(ISO_DATE.match(meta.get('creation_date', ''))), meta)

            scanned = items.get(f'{base}/image_only.pdf', {})
            check('A: image-only PDF - status ok, is_probably_scanned true, empty text, clear note',
                  scanned.get('status') == 'ok' and scanned.get('is_probably_scanned') is True
                  and scanned.get('text') == '' and scanned.get('char_count') == 0
                  and scanned.get('pages_without_text') == 2 and 'OCR' in (scanned.get('note') or ''), scanned)

            short = items.get(f'{base}/short_text.pdf', {})
            check('A: text PDF with very little text is not reported as scanned',
                  short.get('text') == 'Hello PDF' and short.get('is_probably_scanned') is False
                  and short.get('pages_without_text') == 0 and short.get('note') is None, short)
            blank = items.get(f'{base}/blank.pdf', {})
            check('A: blank PDF - ok, empty text, not scanned, note says no text was found',
                  blank.get('status') == 'ok' and blank.get('text') == '' and blank.get('is_probably_scanned') is False
                  and 'No text' in (blank.get('note') or ''), blank)
            mixed = items.get(f'{base}/mixed.pdf', {})
            check('A: one text page + one scanned page - not "probably scanned", but the note reports the page',
                  mixed.get('is_probably_scanned') is False and mixed.get('pages_without_text') == 1
                  and 'MIXED-TEXT-PAGE-5512' in (mixed.get('text') or '') and '1 of 2' in (mixed.get('note') or ''),
                  mixed)

            def error_of(path: str) -> str:
                return (items.get(path, {}).get('error') or '')

            check('A: password-protected PDF - error mentions the password',
                  'password' in error_of(f'{base}/protected.pdf').lower(), error_of(f'{base}/protected.pdf'))
            check('A: owner-password-only PDF (opens without a password) is extracted',
                  MARKERS[1] in (items.get(f'{base}/owner_only.pdf', {}).get('text') or ''))
            check('A: corrupt file with a .pdf name - error says it is not a readable PDF',
                  'not a readable PDF' in error_of(f'{base}/corrupt.pdf'), error_of(f'{base}/corrupt.pdf'))
            check('A: non-PDF content type - error names the content type',
                  'Not a PDF' in error_of(f'{base}/not-pdf.pdf') and 'text/html' in error_of(f'{base}/not-pdf.pdf'),
                  error_of(f'{base}/not-pdf.pdf'))
            check('A: PDF served as application/octet-stream is accepted',
                  MARKERS[0] in (items.get(f'{base}/octet.pdf', {}).get('text') or ''))
            check('A: 404 - error says HTTP 404, fetched once (no retry)',
                  'HTTP 404' in error_of(f'{base}/missing.pdf') and server.hits['/missing.pdf'] == 1,
                  f'{error_of(f"{base}/missing.pdf")} hits={server.hits["/missing.pdf"]}')
            check('A: oversize file (Content-Length) - rejected as too large',
                  'too large' in error_of(f'{base}/oversize.pdf'), error_of(f'{base}/oversize.pdf'))
            check('A: oversize file (chunked, no length) - download stopped at the limit',
                  'too large' in error_of(f'{base}/oversize-chunked.pdf'), error_of(f'{base}/oversize-chunked.pdf'))
            check('A: slow response - timed out, retried once',
                  'timed out' in error_of(f'{base}/slow.pdf') and server.hits['/slow.pdf'] == 2,
                  f'{error_of(f"{base}/slow.pdf")} hits={server.hits["/slow.pdf"]}')
            check('A: redirect is followed', MARKERS[2] in (items.get(f'{base}/redirect', {}).get('text') or ''))
            check('A: redirect loop - error', 'redirect' in error_of(f'{base}/redirect-loop').lower(),
                  error_of(f'{base}/redirect-loop'))
            check('A: transient 503 is retried and then succeeds',
                  items.get(f'{base}/flaky.pdf', {}).get('status') == 'ok' and server.hits['/flaky.pdf'] == 2,
                  server.hits['/flaky.pdf'])
            check('A: non-http(s) URLs are rejected without a request',
                  'http' in error_of('ftp://127.0.0.1/file.pdf') and 'http' in error_of('file:///etc/passwd'))
            check('A: progress is logged', 'Processed 10/' in run_a.log and f'Processed {len(expected)}/' in run_a.log)

            # ---------------- Run B: the same input without the pay-per-event variables ----------------
            for path in ('/flaky.pdf',):
                server.hits[path] = 0
            run_b = run_actor('b', base_dir, main_input, pay_per_event=False)
            items_b = run_b.by_url()
            check('B (not monetised): exit code 0', run_b.returncode == 0, run_b.log[-1500:])
            check('B (not monetised): same statuses as the pay-per-event run',
                  {url: item['status'] for url, item in items_b.items()} == expected)
            check('B (not monetised): nothing is charged', not run_b.has_charging_log and run_b.result_events == 0)
            check('B (not monetised): same text as in run A',
                  items_b.get(f'{base}/three_pages.pdf', {}).get('text') == text and bool(text))

            # ---------------- Run C: page range + per-page output ----------------
            run_c = run_actor('c', base_dir, {
                'urls': [f'{base}/three_pages.pdf', f'{base}/single_page.pdf'],
                'pageRange': '2-3', 'perPage': True, 'includeMetadata': False,
            }, pay_per_event=True)
            items_c = run_c.by_url()
            ranged = items_c.get(f'{base}/three_pages.pdf', {})
            pages = ranged.get('pages') or []
            check('C: page range 2-3 - page_count 3, pages_extracted 2, pages list is [2, 3]',
                  (ranged.get('page_count'), ranged.get('pages_extracted')) == (3, 2)
                  and [page.get('page') for page in pages] == [2, 3], ranged)
            check('C: known strings are on the right pages',
                  len(pages) == 2 and MARKERS[1] in pages[0].get('text', '') and MARKERS[2] in pages[1].get('text', '')
                  and MARKERS[2] not in pages[0].get('text', '') and MARKERS[1] not in pages[1].get('text', ''))
            ranged_text = ranged.get('text') or ''
            check('C: page 1 is excluded from the text',
                  MARKERS[1] in ranged_text and MARKERS[0] not in ranged_text and HEADING not in ranged_text)
            check('C: includeMetadata false gives metadata null', ranged.get('status') == 'ok' and ranged.get('metadata') is None)
            outside = items_c.get(f'{base}/single_page.pdf', {})
            check('C: a range outside the document is an error item, not charged',
                  outside.get('status') == 'error' and 'selects no pages' in (outside.get('error') or '')
                  and outside.get('page_count') == 1 and run_c.result_events == 1, outside)
            check('C: exit code 0', run_c.returncode == 0, run_c.log[-800:])
            check_items_against_schema('C', run_c.items, fields_schema)

            # ---------------- Run D: markdown, per-page, maxPages ----------------
            run_d = run_actor('d', base_dir, {
                'urls': [f'{base}/three_pages.pdf'], 'outputFormat': 'markdown', 'perPage': True, 'maxPages': 2,
            }, pay_per_event=True)
            md_item = (run_d.items or [{}])[0]
            markdown = md_item.get('markdown') or ''
            check('D: markdown output - heading detected from font size, "text" field absent',
                  f'# {HEADING}' in markdown.split('\n') and 'text' not in md_item
                  and md_item.get('output_format') == 'markdown', markdown[:200])
            check('D: markdown - lines of one paragraph are joined, paragraphs are separated',
                  f'Marker {MARKERS[0]} appears on page 1. This fixture line gives the page enough ordinary body text.'
                  in markdown.split('\n\n') and 'A second paragraph follows after a larger vertical gap.'
                  in markdown.split('\n\n'), markdown[:300])
            check('D: maxPages 2 - pages_extracted 2, truncated true, note explains',
                  md_item.get('pages_extracted') == 2 and md_item.get('truncated') is True
                  and 'maxPages' in (md_item.get('note') or '') and MARKERS[2] not in markdown, md_item.get('note'))
            check('D: per-page markdown entries',
                  [sorted(page) for page in md_item.get('pages') or []] == [['markdown', 'page'], ['markdown', 'page']]
                  and MARKERS[1] in md_item['pages'][1]['markdown'])
            check_items_against_schema('D', run_d.items, fields_schema)

            # ---------------- Run E: more than 5 MB of text goes to the key-value store ----------------
            run_e = run_actor('e', base_dir, {'urls': [f'{base}/big.pdf'], 'timeoutSecs': 120}, pay_per_event=True)
            big = (run_e.items or [{}])[0]
            key = big.get('text_key') or 'missing'
            record = run_e.record(key)
            stored = record.read_text(encoding='utf-8') if record.is_file() else ''
            check('E: large PDF - status ok, all pages extracted', big.get('status') == 'ok'
                  and big.get('pages_extracted') == BIG_PAGES and big.get('truncated') is False, run_e.log[-800:])
            check('E: text over 5 MB is not in the item; key and URL are',
                  big.get('text') is None and bool(big.get('text_key')) and bool(big.get('text_url'))
                  and (big.get('char_count') or 0) > 5_000_000 and 'key-value store' in (big.get('note') or ''),
                  {k: v for k, v in big.items() if k != 'text'})
            check('E: key-value store record holds the full text',
                  len(stored) == big.get('char_count') and 'L0001-000' in stored and f'L{BIG_PAGES:04d}-089' in stored,
                  len(stored))
            check('E: text_url points at the stored record', key in (big.get('text_url') or ''), big.get('text_url'))
            check('E: one result charged', run_e.result_events == 1 and run_e.returncode == 0)
            check_items_against_schema('E', run_e.items, fields_schema)

            # ---------------- Run F: invalid input fails the run with a clear message ----------------
            invalid_inputs = {
                'no input': None,
                'empty urls': {'urls': []},
                'bad outputFormat': {'urls': [f'{base}/three_pages.pdf'], 'outputFormat': 'html'},
                'bad pageRange': {'urls': [f'{base}/three_pages.pdf'], 'pageRange': '3-1'},
                'bad maxPages': {'urls': [f'{base}/three_pages.pdf'], 'maxPages': 0},
            }
            for label, bad_input in invalid_inputs.items():
                run_f = run_actor('f', base_dir, bad_input, pay_per_event=True)
                check(f'F: invalid input ({label}) - non-zero exit, clear message, no items, no charge',
                      run_f.returncode != 0 and 'Invalid input' in run_f.log and not run_f.items
                      and run_f.result_events == 0 and 'Traceback' not in run_f.log, run_f.log[-600:])

            # ---------------- Run G: total failure exits non-zero ----------------
            run_g = run_actor('g', base_dir, {'urls': [f'{base}/missing.pdf', f'{base}/corrupt.pdf']}, pay_per_event=True)
            check('G: every item failed - non-zero exit, items still pushed, nothing charged',
                  run_g.returncode != 0 and len(run_g.items) == 2 and run_g.result_events == 0
                  and all(item['status'] == 'error' for item in run_g.items), run_g.log[-600:])

            # ---------------- Run H: the user's charge limit stops the run cleanly ----------------
            # Locally every event costs $1 and each stored success is two events (`result` + the synthetic
            # `apify-default-dataset-item`), so a $4 limit allows exactly two results.
            run_h = run_actor('h', base_dir, {
                'urls': [f'{base}/three_pages.pdf?n={n}' for n in range(1, 6)], 'maxConcurrency': 1,
            }, pay_per_event=True, extra_env={'ACTOR_MAX_TOTAL_CHARGE_USD': '4'})
            check('H: charge limit - clean exit with a log line',
                  run_h.returncode == 0 and 'maximum charge' in run_h.log and '3 URL(s) were not processed' in run_h.log,
                  run_h.log[-800:])
            check('H: charge limit - two results stored and charged, nothing after the limit',
                  len(run_h.items) == 2 and run_h.result_events == 2
                  and sum(server.hits[p] for p in ('/three_pages.pdf',)) >= 2, f'{len(run_h.items)} {run_h.result_events}')

            # ---------------- Run I: a restarted run does not process or charge finished URLs again ----------------
            resume_input = {'urls': [f'{base}/metadata.pdf?r={n}' for n in range(1, 4)]}
            run_i = run_actor('i', base_dir, resume_input, pay_per_event=True)
            hits_before = server.hits['/metadata.pdf']
            run_i2 = run_actor('i', base_dir, resume_input, pay_per_event=True, reuse_storage=True,
                               extra_env={'APIFY_PURGE_ON_START': 'false', 'CRAWLEE_PURGE_ON_START': 'false'})
            check('I: restart with kept storage - no new items, no new charges, no new downloads',
                  run_i.returncode == 0 and run_i2.returncode == 0 and len(run_i.items) == 3
                  and len(run_i2.items) == 3 and run_i2.result_events == 3
                  and server.hits['/metadata.pdf'] == hits_before and 'Resuming' in run_i2.log, run_i2.log[-800:])

            # ---------------- Run P: timing (information only) ----------------
            perf_urls = [f'{base}/three_pages.pdf?p={n}' for n in range(40)]
            run_p = run_actor('p', base_dir, {'urls': perf_urls}, pay_per_event=True)
            check('P: 40 small PDFs - all ok, 40 results charged',
                  run_p.returncode == 0 and len(run_p.items) == 40 and run_p.result_events == 40
                  and all(item['status'] == 'ok' for item in run_p.items), run_p.log[-600:])
            peak_mb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024
            print(f'INFO  run P: 40 three-page PDFs in {run_p.seconds:.2f} s wall, {run_p.cpu_seconds:.2f} s CPU '
                  f'-> {run_p.seconds / 40:.3f} s wall and {run_p.cpu_seconds / 40:.3f} s CPU per result '
                  '(includes Actor start-up)')
            print(f'INFO  run E: one {BIG_PAGES}-page PDF ({len(files["big.pdf"]) / 1e6:.1f} MB file, '
                  f'{(big.get("char_count") or 0) / 1e6:.1f} MB text) in {run_e.seconds:.2f} s wall, '
                  f'{run_e.cpu_seconds:.2f} s CPU')
            print(f'INFO  peak resident memory of the largest single process over all runs: {peak_mb:.0f} MB')
        finally:
            server.close()

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    total = len(CHECKS)
    print(f'INFO  self-test took {time.monotonic() - started:.1f} s')
    if passed == total:
        print(f'SELFTEST PASS {passed}/{total}')
        return 0
    print(f'SELFTEST FAIL {passed}/{total}')
    return 1


if __name__ == '__main__':
    sys.exit(main())
