#!/usr/bin/env python3
"""Self-test for the Bulk URL Status & Broken Link Checker Actor.

Run from the Actor folder:  python3 selftest.py
Prints `SELFTEST PASS n/n` and exits 0 when every assertion holds.

It starts fixture servers on 127.0.0.1 only (no public internet), runs the Actor the way the platform does
(`python -m src`) against temporary local storage, and inspects the dataset and the pay-per-event charging log.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from subprocess import Popen, STDOUT

HERE = Path(__file__).resolve().parent
HUGE_SIZE = 64 * 1024 * 1024  # advertised size of /huge.bin (generated on the fly, never fully sent)
SLOW_SECS = 6.0  # /slow answers after this long; the test timeout is 2 s
TIMEOUT_SECS = 2
PNG = bytes.fromhex(
    '89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489'
    '0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082'
)

# ---------------------------------------------------------------------------------------------------------------
# Test bookkeeping
# ---------------------------------------------------------------------------------------------------------------

RESULTS: list[tuple[str, bool, str]] = []
BASELINE: dict[str, float] = {}


def check(name: str, condition: object, detail: object = '') -> bool:
    passed = bool(condition)
    RESULTS.append((name, passed, str(detail)))
    if not passed:
        print(f'  FAIL  {name}  {detail}')
    return passed


def eq(name: str, actual: object, expected: object) -> bool:
    return check(name, actual == expected, f'expected {expected!r}, got {actual!r}')


# ---------------------------------------------------------------------------------------------------------------
# Fixture servers
# ---------------------------------------------------------------------------------------------------------------


class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.hits: Counter[tuple[str, str]] = Counter()
        self.flaky = 0
        self.huge_bytes_sent = 0
        self.user_agents: set[str] = set()

    def reset(self) -> None:
        with self.lock:
            self.hits.clear()
            self.flaky = 0
            self.huge_bytes_sent = 0
            self.user_agents.clear()

    def count(self, path: str, method: str | None = None) -> int:
        with self.lock:
            return sum(n for (m, p), n in self.hits.items() if p == path and method in (None, m))


STATE = State()
FIXTURE_DIR: Path
# Paths that simply answer 200 with a tiny HTML body.
PLAIN_OK = {'/ok', '/spaced-link', '/unquoted', '/after-malformed', '/big-early', '/big-late', '/commented-out', '/in-script', '/should-not-be-crawled'}
CONTENT_TYPES = {'.html': 'text/html; charset=utf-8', '.png': 'image/png', '.pdf': 'application/pdf'}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args: object) -> None:  # keep the test output quiet
        pass

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle()

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def _send(self, status: int, body: bytes = b'', content_type: str = 'text/html; charset=utf-8', headers: dict[str, str] | None = None) -> None:
        try:
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)
        except OSError:
            self.close_connection = True

    def _redirect(self, status: int, location: str) -> None:
        self._send(status, b'redirecting', headers={'Location': location})

    def _handle(self) -> None:
        path, _, query = self.path.partition('?')
        with STATE.lock:
            STATE.hits[(self.command, path)] += 1
            STATE.user_agents.add(self.headers.get('User-Agent', ''))
        port = self.server.server_address[1]

        if path in PLAIN_OK:
            self._send(200, b'<html><body>ok</body></html>')
        elif path == '/redirect-301':
            self._redirect(301, '/ok')  # relative Location header
        elif path == '/chain-1':
            self._redirect(302, f'http://127.0.0.1:{port}/chain-2')  # absolute Location header
        elif path == '/chain-2':
            self._redirect(307, '/ok')
        elif path == '/loop':
            self._redirect(302, '/loop')
        elif path == '/error-500':
            self._send(500, b'boom')
        elif path == '/always-503':
            self._send(503, b'unavailable')
        elif path == '/flaky-503':
            with STATE.lock:
                STATE.flaky += 1
                failing = STATE.flaky <= 2
            self._send(503 if failing else 200, b'flaky')
        elif path == '/head-405':
            if self.command == 'HEAD':
                self._send(405, headers={'Allow': 'GET'})
            else:
                self._send(200, b'<html>GET works</html>')
        elif path == '/slow':
            time.sleep(SLOW_SECS)
            self._send(200, b'finally')
        elif path == '/head-hang':  # accepts the connection, never answers HEAD in time, answers GET at once
            if self.command == 'HEAD':
                time.sleep(SLOW_SECS)
            self._send(200, b'<html>GET works</html>')
        elif path == '/q':
            self._send(200 if query == 'a=1&b=2' else 400, b'q')
        elif path == '/ua-default':
            self._send(200 if 'BulkUrlStatusChecker' in self.headers.get('User-Agent', '') else 400, b'ua')
        elif path == '/ua-custom':
            self._send(200 if self.headers.get('User-Agent') == 'SelfTestAgent/1.0' else 400, b'ua')
        elif path == '/huge.bin':
            self._huge()
        else:
            self._static(path)

    def _huge(self) -> None:
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(HUGE_SIZE))
            self.end_headers()
            if self.command == 'HEAD':
                return
            chunk = b'\0' * 65536
            sent = 0
            while sent < HUGE_SIZE:
                self.wfile.write(chunk)
                sent += len(chunk)
                with STATE.lock:
                    STATE.huge_bytes_sent = sent
        except OSError:
            self.close_connection = True

    def _static(self, path: str) -> None:
        target = (FIXTURE_DIR / path.lstrip('/')).resolve()
        if FIXTURE_DIR in target.parents and target.is_file():
            self._send(200, target.read_bytes(), CONTENT_TYPES.get(target.suffix, 'application/octet-stream'))
        else:
            self._send(404, b'<html>not found</html>')


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256

    def handle_error(self, *_args: object) -> None:  # clients hang up on purpose in several tests
        pass


def start_http_server() -> tuple[QuietServer, int]:
    server = QuietServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def start_tls_server(cert_dir: Path) -> int:
    """An HTTPS server with a self-signed certificate: clients that verify certificates must refuse it."""
    import datetime  # noqa: PLC0415

    from cryptography import x509  # noqa: PLC0415 - installed as a dependency of the Apify SDK
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415
    from cryptography.x509.oid import NameOID  # noqa: PLC0415

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'selftest.invalid')])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_dir.mkdir()
    (cert_dir / 'cert.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (cert_dir / 'key.pem').write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_dir / 'cert.pem', cert_dir / 'key.pem')
    server = QuietServer(('127.0.0.1', 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


def start_garbage_server() -> int:
    """A TCP server that answers every connection with bytes that are not HTTP."""
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(64)

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            try:
                conn.settimeout(2)
                conn.recv(4096)
                conn.sendall(b'THIS IS NOT HTTP AT ALL\r\n\r\n')
            except OSError:
                pass
            finally:
                conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return listener.getsockname()[1]


def closed_port() -> int:
    probe = socket.socket()
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def write_fixtures(root: Path, base: str, dead: str) -> None:
    (root / 'site' / 'sub').mkdir(parents=True)
    (root / 'other').mkdir()
    (root / 'img').mkdir()
    (root / 'img' / 'logo.png').write_bytes(PNG)
    (root / 'file.pdf').write_bytes(b'%PDF-1.4\n%fixture\n')
    (root / 'other' / 'rel2.html').write_text('<html><body>rel2</body></html>')
    # A linked page that itself has a link: it must never be followed (no crawling).
    (root / 'site' / 'sub' / 'rel.html').write_text('<html><body><a href="/should-not-be-crawled">deeper</a></body></html>')
    (root / 'site' / 'page.html').write_text(f"""<!DOCTYPE html>
<html><head><title>Fixture page</title></head><body id="top">
<a href="{base}/ok">good absolute</a>
<a href="sub/rel.html">good relative</a>
<a href="../ok">duplicate of /ok through a relative path</a>
<a href="/ok#section">duplicate of /ok with a fragment</a>
<A HREF='/missing'>broken, root-relative, upper-case tag, single quotes</A>
<a href="/missing">duplicate broken</a>
<a href="./sub/../sub/rel.html">duplicate through dot segments</a>
<a href="/redirect-301">redirect</a>
<a href="/head-405">HEAD not allowed</a>
<a href="{dead}/">closed port</a>
<a href="/q?a=1&amp;b=2">entity in query string</a>
<a href="mailto:someone@example.com">mail</a>
<a href="tel:+15551234567">phone</a>
<a href="javascript:void(0)">script</a>
<a href="#top">fragment only</a>
<a href="">empty</a>
<a name="no-href">anchor without href</a>
<a href="ftp://127.0.0.1/file.txt">ftp</a>
<a href="  /spaced-link  ">spaces around the address</a>
<a href=/unquoted>unquoted attribute</a>
<!-- <a href="/commented-out">inside a comment</a> -->
<script>var s = '<a href="/in-script">inside a script</a>';</script>
<img src="/img/logo.png" alt="good image">
<img src="/img/missing.png">
<img src="data:image/png;base64,AAAA">
<p>unclosed paragraph <div><span><a href="/after-malformed">after malformed markup</a>
</body>
""")
    (root / 'site' / 'page2.html').write_text("""<html><head><base href="/other/"></head><body>
<a href="rel2.html">resolved against the base element</a>
<a href="/ok">shared with page.html</a>
<a href="/site/sub/rel.html">shared with page.html</a>
<a href="/p2-only-404">broken, only on this page</a>
</body></html>
""")
    padding = '<p>padding padding padding padding padding padding padding padding</p>\n' * 22000  # about 1.5 MB
    (root / 'site' / 'big.html').write_text(f'<html><body><a href="/big-early">early</a>\n{padding}<a href="/big-late">late</a></body></html>')


# ---------------------------------------------------------------------------------------------------------------
# Running the Actor
# ---------------------------------------------------------------------------------------------------------------


class RunResult:
    def __init__(self, name: str, exit_code: int, storage: Path, log: str, seconds: float, cpu_secs: float, max_rss_mb: float) -> None:
        self.name = name
        self.exit_code = exit_code
        self.log = log
        self.seconds = seconds
        self.cpu_secs = cpu_secs
        self.max_rss_mb = max_rss_mb
        self.items = self._read(storage / 'datasets' / 'default')
        self.charging_log_exists = (storage / 'datasets' / 'charging-log').is_dir()
        self.charges = self._read(storage / 'datasets' / 'charging-log')

    @staticmethod
    def _read(folder: Path) -> list[dict]:
        if not folder.is_dir():
            return []
        return [json.loads(p.read_text()) for p in sorted(folder.glob('*.json')) if not p.name.startswith('__')]

    @property
    def result_events(self) -> int:
        return sum(c.get('charged_count', 0) for c in self.charges if c.get('event_name') == 'result')

    def by_url(self) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for item in self.items:
            out.setdefault(item['url'], []).append(item)
        return out

    def one(self, url: str) -> dict:
        matches = self.by_url().get(url, [])
        check(f'{self.name}: exactly one item for {url}', len(matches) == 1, f'found {len(matches)}')
        return matches[0] if matches else {}


def _watch_peak_rss(pid: int, peak: list[float], done: threading.Event) -> None:
    """Poll the child's own high-water mark (VmHWM). `ru_maxrss` is not used because a forked child starts with
    the parent's figure, and this test process has the SDK imported."""
    status = Path(f'/proc/{pid}/status')
    while not done.is_set():
        try:
            for line in status.read_text().splitlines():
                if line.startswith('VmHWM:'):
                    peak[0] = max(peak[0], int(line.split()[1]) / 1024)
        except (OSError, ValueError, IndexError):
            pass
        done.wait(0.05)


def run_actor(tmp: Path, name: str, actor_input: object, *, pay_per_event: bool, extra_env: dict[str, str] | None = None, timeout: float = 180) -> RunResult:
    STATE.reset()
    storage = tmp / f'run-{name}' / 'storage'
    store = storage / 'key_value_stores' / 'default'
    store.mkdir(parents=True)
    (store / 'INPUT.json').write_text(json.dumps(actor_input))

    env = {k: v for k, v in os.environ.items() if not k.startswith(('APIFY_', 'ACTOR_', 'CRAWLEE_'))}
    env['APIFY_LOCAL_STORAGE_DIR'] = str(storage)
    env['PYTHONUNBUFFERED'] = '1'
    if pay_per_event:
        env['ACTOR_TEST_PAY_PER_EVENT'] = 'true'
        env['ACTOR_USE_CHARGING_LOG_DATASET'] = 'true'
    env.update(extra_env or {})

    log_path = tmp / f'run-{name}' / 'actor.log'
    started = time.monotonic()
    with log_path.open('wb') as log_file:
        proc = Popen([sys.executable, '-m', 'src'], cwd=HERE, env=env, stdout=log_file, stderr=STDOUT)  # noqa: S603
        killer = threading.Timer(timeout, proc.kill)
        killer.start()
        peak, done = [0.0], threading.Event()
        watcher = threading.Thread(target=_watch_peak_rss, args=(proc.pid, peak, done), daemon=True)
        watcher.start()
        try:
            _pid, wait_status, usage = os.wait4(proc.pid, 0)
        finally:
            killer.cancel()
            done.set()
            watcher.join()
        proc.returncode = os.waitstatus_to_exitcode(wait_status)
    seconds = time.monotonic() - started
    log = log_path.read_text(errors='replace')
    result = RunResult(name, proc.returncode, storage, log, seconds, usage.ru_utime + usage.ru_stime, peak[0])
    print(
        f'[{name}] exit={result.exit_code} items={len(result.items)} result_events={result.result_events} '
        f'wall={seconds:.1f}s cpu={result.cpu_secs:.2f}s peak_rss={result.max_rss_mb:.0f}MB'
    )
    return result


# ---------------------------------------------------------------------------------------------------------------
# Static checks: actor.json, input schema, dataset schema, code <-> schema consistency
# ---------------------------------------------------------------------------------------------------------------

JSON_TYPES = {
    'string': lambda v: isinstance(v, str),
    'integer': lambda v: isinstance(v, int) and not isinstance(v, bool),
    'number': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    'boolean': lambda v: isinstance(v, bool),
    'array': lambda v: isinstance(v, list),
    'object': lambda v: isinstance(v, dict),
    'null': lambda v: v is None,
}


def matches_type(value: object, declared: object) -> bool:
    names = declared if isinstance(declared, list) else [declared]
    return any(JSON_TYPES[name](value) for name in names)


def load_json(relative: str) -> dict:
    try:
        data = json.loads((HERE / relative).read_text())
    except (OSError, ValueError) as exc:
        check(f'{relative} is valid JSON', False, exc)
        return {}
    check(f'{relative} is valid JSON', isinstance(data, dict))
    return data


def static_checks() -> dict:
    actor = load_json('.actor/actor.json')
    schema = load_json('.actor/input_schema.json')
    dataset = load_json('.actor/dataset_schema.json')

    eq('actor.json: actorSpecification', actor.get('actorSpecification'), 1)
    eq('actor.json: name', actor.get('name'), 'bulk-url-status-checker')
    eq('actor.json: version', actor.get('version'), '0.1')
    eq('actor.json: buildTag', actor.get('buildTag'), 'latest')
    for key in ('dockerfile', 'readme', 'input'):
        target = (HERE / '.actor' / str(actor.get(key))).resolve()
        check(f'actor.json: "{key}" points at an existing file', target.is_file(), target)
    dataset_ref = (actor.get('storages') or {}).get('dataset')
    check('actor.json: dataset schema file exists', isinstance(dataset_ref, str) and (HERE / '.actor' / dataset_ref).is_file(), dataset_ref)
    check('Dockerfile runs `python -m src`', '"python", "-m", "src"' in (HERE / 'Dockerfile').read_text())

    properties = schema.get('properties', {})
    eq('input schema: schemaVersion', schema.get('schemaVersion'), 1)
    eq('input schema: type', schema.get('type'), 'object')
    check('input schema: every field has title, description and type', all({'title', 'description', 'type'} <= set(p) for p in properties.values()))
    check('input schema: required fields are defined', set(schema.get('required', [])) <= set(properties))

    # Every input field the code reads must exist in the schema, and the other way round.
    source = '\n'.join(p.read_text() for p in sorted((HERE / 'src').glob('*.py')))
    read_in_code = set(re.findall(r"""raw\.get\(\s*['"](\w+)['"]""", source)) | set(re.findall(r"""_(?:int|bool)\(\s*raw,\s*['"](\w+)['"]""", source))
    check('input fields: code reads at least the 10 required fields', len(read_in_code) >= 10, sorted(read_in_code))
    eq('input fields read in code but missing in the schema', sorted(read_in_code - set(properties)), [])
    eq('input fields in the schema but never read in code', sorted(set(properties) - read_in_code), [])

    # Schema defaults must be the defaults the code applies when a field is absent.
    sys.path.insert(0, str(HERE))
    from src.main import InputError, parse_input  # noqa: PLC0415

    settings = parse_input({'urls': ['http://127.0.0.1/']})
    applied = {
        'mode': settings.mode,
        'includeImages': settings.check.include_images,
        'maxLinksPerPage': settings.max_links_per_page,
        'dedupeAcrossPages': settings.dedupe_across_pages,
        'maxPageSizeMb': settings.check.max_page_bytes // (1024 * 1024),
        'maxConcurrency': settings.max_concurrency,
        'maxConcurrencyPerHost': settings.check.max_concurrency_per_host,
        'timeoutSecs': int(settings.check.timeout_secs),
        'retries': settings.check.retries,
        'followRedirects': settings.check.follow_redirects,
        'maxRedirects': settings.check.max_redirects,
        'headFirst': settings.check.head_first,
    }
    declared = {key: spec['default'] for key, spec in properties.items() if 'default' in spec}
    eq('input schema defaults equal the defaults applied in code', declared, applied)
    eq('required defaults', (applied['maxConcurrency'], applied['timeoutSecs'], applied['retries'], applied['maxRedirects'], applied['maxLinksPerPage']), (20, 20, 1, 10, 500))

    bad_inputs = {
        'not an object': [],
        'urls missing': {},
        'urls empty': {'urls': []},
        'urls only blank': {'urls': ['  ', '']},
        'urls not a list': {'urls': 'http://127.0.0.1/'},
        'url item not a string': {'urls': [123]},
        'unknown mode': {'urls': ['http://127.0.0.1/'], 'mode': 'crawl'},
        'timeout zero': {'urls': ['http://127.0.0.1/'], 'timeoutSecs': 0},
        'concurrency string': {'urls': ['http://127.0.0.1/'], 'maxConcurrency': '20'},
        'boolean as number': {'urls': ['http://127.0.0.1/'], 'followRedirects': 1},
        'multi-line user agent': {'urls': ['http://127.0.0.1/'], 'userAgent': 'a\nb'},
    }
    for label, bad in bad_inputs.items():
        try:
            parse_input(bad)
            check(f'parse_input rejects: {label}', False, 'accepted')
        except InputError as exc:
            check(f'parse_input rejects: {label}', len(str(exc)) > 10)
    eq('parse_input accepts {"url": ...} objects', parse_input({'urls': [{'url': ' http://127.0.0.1/a '}]}).urls, ['http://127.0.0.1/a'])

    fields = (dataset.get('fields') or {}).get('properties', {})
    views = dataset.get('views') or {}
    check('dataset schema: has a table view', any(v.get('display', {}).get('component') == 'table' for v in views.values()))
    for view_name, view in views.items():
        eq(f'dataset view "{view_name}": every column is a declared field', sorted(set(view['transformation']['fields']) - set(fields)), [])
    return fields


def check_items_against_schema(run: RunResult, fields: dict) -> None:
    problems = []
    for item in run.items:
        if set(item) != set(fields):
            problems.append(f'keys differ for {item.get("url")}: {sorted(set(item) ^ set(fields))}')
            continue
        for key, spec in fields.items():
            if not matches_type(item[key], spec['type']) or ('enum' in spec and item[key] not in spec['enum']):
                problems.append(f'{key}={item[key]!r} does not match {spec["type"]}')
    check(f'{run.name}: every item matches the dataset schema fields', not problems, problems[:3])


# ---------------------------------------------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------------------------------------------


def scenario_list(tmp: Path, base: str, slow: str, dead: str, garbage: str, tls: str, fields: dict) -> None:
    urls = [
        f'{base}/ok',
        f'{base}/redirect-301',
        f'{base}/chain-1',
        f'{base}/loop',
        f'{base}/missing',
        f'{base}/error-500',
        f'{base}/head-405',
        f'{slow}/slow',
        f'{dead}/',
        f'{base}/flaky-503',
        f'{base}/always-503',
        'ftp://127.0.0.1/file.txt',
        'not a url',
        f'{garbage}/',
        f'{base}/huge.bin',
        f'{base}/file.pdf',
        f'{base}/ok',  # the same URL twice: still one item per input item
        f'{base}/ok?x=1#frag',
        f'{base}/ua-default',
        f'{tls}/ok',
        f'{slow}/head-hang',
    ]
    expected = {  # url -> (status, http_status)
        f'{base}/ok': ('ok', 200),
        f'{base}/redirect-301': ('ok', 200),
        f'{base}/chain-1': ('ok', 200),
        f'{base}/loop': ('ok', 302),
        f'{base}/missing': ('ok', 404),
        f'{base}/error-500': ('ok', 500),
        f'{base}/head-405': ('ok', 200),
        f'{slow}/slow': ('error', None),
        f'{dead}/': ('error', None),
        f'{base}/flaky-503': ('ok', 200),
        f'{base}/always-503': ('ok', 503),
        'ftp://127.0.0.1/file.txt': ('error', None),
        'not a url': ('error', None),
        f'{garbage}/': ('error', None),
        f'{base}/huge.bin': ('ok', 200),
        f'{base}/file.pdf': ('ok', 200),
        f'{base}/ok?x=1#frag': ('ok', 200),
        f'{base}/ua-default': ('ok', 200),
        f'{tls}/ok': ('error', None),
        f'{slow}/head-hang': ('ok', 200),
    }
    actor_input = {'urls': urls, 'timeoutSecs': TIMEOUT_SECS, 'maxRedirects': 5, 'maxConcurrency': 10}

    run = run_actor(tmp, 'list-ppe', actor_input, pay_per_event=True)
    n = run.name
    eq(f'{n}: exit code', run.exit_code, 0)
    eq(f'{n}: one dataset item per input item', len(run.items), len(urls))
    eq(f'{n}: (status, http_status) per fixture', {u: sorted({(i['status'], i['http_status']) for i in items}) for u, items in run.by_url().items()}, {u: [v] for u, v in expected.items()})
    eq(f'{n}: duplicate input URL gives two items', len(run.by_url().get(f'{base}/ok', [])), 2)
    check_items_against_schema(run, fields)
    ok_items = [i for i in run.items if i['status'] == 'ok']
    eq(f'{n}: number of "ok" items', len(ok_items), 15)
    eq(f'{n}: charged "result" events equal "ok" items', run.result_events, len(ok_items))
    check(f'{n}: charging log dataset written', run.charging_log_exists)
    check(f'{n}: every error item has an error message', all(i['error'] for i in run.items if i['status'] == 'error'))
    check(f'{n}: error items are broken and have no status', all(i['is_broken'] and not i['ok'] and i['http_status'] is None for i in run.items if i['status'] == 'error'))

    item = run.by_url()[f'{base}/ok'][0]
    eq(f'{n}: 200 -> ok/is_broken/redirected', (item['ok'], item['is_broken'], item['redirected'], item['redirect_chain']), (True, False, False, []))
    eq(f'{n}: 200 -> final_url, method, attempts', (item['final_url'], item['method'], item['attempts']), (f'{base}/ok', 'HEAD', 1))
    eq(f'{n}: 200 -> content type and length', (item['content_type'], item['content_length']), ('text/html; charset=utf-8', len(b'<html><body>ok</body></html>')))
    check(f'{n}: 200 -> response time measured', isinstance(item['response_time_ms'], int) and 0 <= item['response_time_ms'] < 2000, item['response_time_ms'])
    eq(f'{n}: 200 -> item_type and source_page', (item['item_type'], item['source_page'], item['error']), ('url', None, None))

    item = run.one(f'{base}/redirect-301')
    eq(f'{n}: 301 then 200 -> flags', (item['ok'], item['is_broken'], item['redirected'], item['final_url']), (True, False, True, f'{base}/ok'))
    eq(f'{n}: 301 then 200 -> chain', item['redirect_chain'], [{'url': f'{base}/redirect-301', 'status': 301, 'location': f'{base}/ok'}])

    item = run.one(f'{base}/chain-1')
    eq(f'{n}: two-step chain', [(hop['url'], hop['status']) for hop in item['redirect_chain']], [(f'{base}/chain-1', 302), (f'{base}/chain-2', 307)])
    eq(f'{n}: two-step chain -> final', (item['http_status'], item['final_url']), (200, f'{base}/ok'))

    item = run.one(f'{base}/loop')
    eq(f'{n}: redirect loop -> flags', (item['ok'], item['is_broken'], item['redirected']), (False, True, True))
    check(f'{n}: redirect loop is reported', str(item['error']).startswith('too_many_redirects') and 'loop' in str(item['error']), item['error'])
    eq(f'{n}: redirect loop -> chain length is maxRedirects + 1', len(item['redirect_chain']), 6)
    eq(f'{n}: redirect loop stopped at maxRedirects (requests sent)', STATE.count('/loop'), 6)

    item = run.one(f'{base}/missing')
    eq(f'{n}: 404 -> flags', (item['ok'], item['is_broken'], item['error'], item['method']), (False, True, None, 'GET'))
    item = run.one(f'{base}/error-500')
    eq(f'{n}: 500 -> flags', (item['ok'], item['is_broken'], item['attempts']), (False, True, 1))

    item = run.one(f'{base}/head-405')
    eq(f'{n}: HEAD 405 then GET 200', (item['http_status'], item['ok'], item['is_broken'], item['method']), (200, True, False, 'GET'))
    eq(f'{n}: HEAD 405 -> one HEAD and one GET sent', (STATE.count('/head-405', 'HEAD'), STATE.count('/head-405', 'GET')), (1, 1))

    item = run.one(f'{slow}/slow')
    check(f'{n}: slow response -> timeout error', str(item['error']).startswith('timeout'), item['error'])
    eq(f'{n}: slow response -> retried once', item['attempts'], 2)
    eq(f'{n}: slow response -> HEAD once, then GET in the same attempt, then one GET retry', (STATE.count('/slow', 'HEAD'), STATE.count('/slow', 'GET')), (1, 2))
    item = run.one(f'{slow}/head-hang')
    eq(f'{n}: server that never answers HEAD -> GET in the same attempt', (item['http_status'], item['ok'], item['method'], item['attempts']), (200, True, 'GET', 1))
    check(f'{n}: ...and response time is the GET, not the HEAD wait', item['response_time_ms'] is not None and item['response_time_ms'] < 1500, item['response_time_ms'])
    item = run.one(f'{dead}/')
    check(f'{n}: closed port -> connection refused', str(item['error']).startswith('connection_refused'), item['error'])
    eq(f'{n}: closed port -> final_url kept, retried', (item['final_url'], item['attempts']), (f'{dead}/', 2))

    item = run.one(f'{base}/flaky-503')
    eq(f'{n}: 503 twice then 200 -> retry succeeded', (item['http_status'], item['attempts'], item['ok']), (200, 2, True))
    item = run.one(f'{base}/always-503')
    eq(f'{n}: 503 after retries is reported as a status', (item['http_status'], item['attempts'], item['is_broken'], item['status']), (503, 2, True, 'ok'))

    for bad in ('ftp://127.0.0.1/file.txt', 'not a url'):
        item = run.one(bad)
        check(f'{n}: non-http input rejected per item: {bad}', str(item['error']).startswith('invalid_url'), item['error'])
    item = run.one(f'{garbage}/')
    check(f'{n}: non-HTTP server -> error item', str(item['error']).split(':')[0] in ('invalid_response', 'connection_error'), item['error'])

    item = run.one(f'{tls}/ok')
    check(f'{n}: untrusted TLS certificate -> ssl_error, not retried', str(item['error']).startswith('ssl_error') and item['attempts'] == 1, (item['error'], item['attempts']))

    item = run.one(f'{base}/huge.bin')
    eq(f'{n}: 64 MB file -> content_length from headers', (item['content_length'], item['content_type']), (HUGE_SIZE, 'application/octet-stream'))
    eq(f'{n}: 64 MB file -> body never requested (HEAD only)', (STATE.count('/huge.bin', 'GET'), STATE.huge_bytes_sent), (0, 0))
    eq(f'{n}: pdf content type', run.one(f'{base}/file.pdf')['content_type'], 'application/pdf')
    check(f'{n}: default User-Agent identifies the checker', all('BulkUrlStatusChecker' in ua for ua in STATE.user_agents), STATE.user_agents)
    check(f'{n}: finishes without waiting for the slow fixture', run.seconds < 30, run.seconds)

    # Second run without the pay-per-event variables: same results, nothing charged, still succeeds.
    plain = run_actor(tmp, 'list-plain', actor_input, pay_per_event=False)
    eq(f'{plain.name}: exit code', plain.exit_code, 0)
    eq(f'{plain.name}: one dataset item per input item', len(plain.items), len(urls))
    eq(f'{plain.name}: same (status, http_status) as the pay-per-event run', sorted((i['url'], i['status'], i['http_status']) for i in plain.items), sorted((i['url'], i['status'], i['http_status']) for i in run.items))
    eq(f'{plain.name}: no charging log, no charge events', (plain.charging_log_exists, plain.result_events), (False, 0))
    check(f'{plain.name}: no charging warning in the log', 'charge' not in plain.log.lower(), plain.log[-400:])
    check_items_against_schema(plain, fields)


def scenario_options(tmp: Path, base: str, slow: str) -> None:
    urls = [f'{base}/redirect-301', f'{base}/ua-custom', f'{base}/huge.bin', f'{base}/head-405', f'{slow}/slow']
    run = run_actor(
        tmp,
        'list-options',
        {'urls': urls, 'headFirst': False, 'followRedirects': False, 'userAgent': 'SelfTestAgent/1.0', 'retries': 0, 'timeoutSecs': TIMEOUT_SECS},
        pay_per_event=True,
    )
    n = run.name
    eq(f'{n}: exit code', run.exit_code, 0)
    eq(f'{n}: one dataset item per input item', len(run.items), len(urls))
    item = run.one(f'{base}/redirect-301')
    eq(f'{n}: redirect not followed -> the 301 itself is the result', (item['http_status'], item['ok'], item['is_broken'], item['redirected'], item['final_url']), (301, False, False, True, f'{base}/redirect-301'))
    eq(f'{n}: redirect not followed -> target recorded', item['redirect_chain'], [{'url': f'{base}/redirect-301', 'status': 301, 'location': f'{base}/ok'}])
    eq(f'{n}: custom User-Agent sent', run.one(f'{base}/ua-custom')['http_status'], 200)
    eq(f'{n}: only the custom User-Agent was used', STATE.user_agents, {'SelfTestAgent/1.0'})
    eq(f'{n}: GET-only mode sends no HEAD requests', sum(count for (method, _), count in STATE.hits.items() if method == 'HEAD'), 0)
    item = run.one(f'{base}/huge.bin')
    eq(f'{n}: 64 MB file via GET -> status and length', (item['http_status'], item['content_length'], item['method']), (200, HUGE_SIZE, 'GET'))
    time.sleep(0.3)
    check(f'{n}: 64 MB body is not downloaded (connection dropped after headers)', STATE.huge_bytes_sent < HUGE_SIZE * 3 // 4, f'{STATE.huge_bytes_sent} bytes sent')
    item = run.one(f'{slow}/slow')
    eq(f'{n}: retries=0 -> a timeout is tried once', (item['status'], item['attempts']), ('error', 1))
    eq(f'{n}: charged "result" events equal "ok" items', run.result_events, sum(1 for i in run.items if i['status'] == 'ok'))
    eq(f'{n}: "ok" items', sum(1 for i in run.items if i['status'] == 'ok'), 4)

    # A host that ignores HEAD is remembered: the next URL on it goes straight to GET (one worker = fixed order).
    learn = run_actor(
        tmp,
        'head-ignored',
        {'urls': [f'{slow}/head-hang', f'{slow}/ok', f'{base}/ok'], 'maxConcurrency': 1, 'retries': 0, 'timeoutSecs': TIMEOUT_SECS},
        pay_per_event=True,
    )
    eq(f'{learn.name}: all three URLs answer 200', sorted(i['http_status'] for i in learn.items), [200, 200, 200])
    eq(f'{learn.name}: methods used', {i['url']: i['method'] for i in learn.items}, {f'{slow}/head-hang': 'GET', f'{slow}/ok': 'GET', f'{base}/ok': 'HEAD'})
    eq(f'{learn.name}: only one HEAD was wasted on the host that ignores HEAD', sum(count for (method, path), count in STATE.hits.items() if method == 'HEAD' and path != '/ok') + STATE.count('/ok', 'HEAD'), 2)


def scenario_pages(tmp: Path, base: str, dead: str, fields: dict) -> None:
    p1, p2, p3 = f'{base}/site/page.html', f'{base}/site/page2.html', f'{base}/site/big.html'
    p404, pdead, pimg = f'{base}/missing-page', f'{dead}/page.html', f'{base}/img/logo.png'
    pages = [p1, p2, p3, p404, pdead, pimg]
    run = run_actor(
        tmp,
        'pages-ppe',
        {'urls': pages, 'mode': 'pageLinks', 'includeImages': True, 'maxPageSizeMb': 1, 'timeoutSecs': TIMEOUT_SECS, 'retries': 0},
        pay_per_event=True,
    )
    n = run.name
    eq(f'{n}: exit code', run.exit_code, 0)
    check_items_against_schema(run, fields)
    page_items = {i['url']: i for i in run.items if i['item_type'] == 'page'}
    link_items = [i for i in run.items if i['item_type'] == 'link']
    eq(f'{n}: one page item per input page', sorted(page_items), sorted(pages))
    eq(f'{n}: only page and link items', len(page_items) + len(link_items), len(run.items))

    p1_only = {
        f'{base}/missing': 404,
        f'{base}/redirect-301': 200,
        f'{base}/head-405': 200,
        f'{dead}/': None,
        f'{base}/q?a=1&b=2': 200,
        f'{base}/spaced-link': 200,
        f'{base}/unquoted': 200,
        f'{base}/after-malformed': 200,
        f'{base}/img/logo.png': 200,
        f'{base}/img/missing.png': 404,
    }
    shared = {f'{base}/ok': 200, f'{base}/site/sub/rel.html': 200}
    p2_only = {f'{base}/other/rel2.html': 200, f'{base}/p2-only-404': 404}
    p3_only = {f'{base}/big-early': 200}
    expected_links = {**p1_only, **shared, **p2_only, **p3_only}

    eq(f'{n}: checked links (mailto/tel/javascript/#/empty/ftp/data skipped, duplicates removed)', sorted(i['url'] for i in link_items), sorted(expected_links))
    eq(f'{n}: http_status per link', {i['url']: i['http_status'] for i in link_items}, expected_links)
    eq(f'{n}: source_page of links found only on page.html', {i['source_page'] for i in link_items if i['url'] in p1_only}, {p1})
    eq(f'{n}: source_page of links found only on page2.html (base element respected)', {i['source_page'] for i in link_items if i['url'] in p2_only}, {p2})
    eq(f'{n}: source_page of the link on big.html', {i['source_page'] for i in link_items if i['url'] in p3_only}, {p3})
    check(f'{n}: links shared by two pages are checked once, for one of them', all(i['source_page'] in (p1, p2) for i in link_items if i['url'] in shared))
    eq(f'{n}: element recorded (a / img)', {i['url']: i['element'] for i in link_items if '/img/' in i['url']}, {f'{base}/img/logo.png': 'img', f'{base}/img/missing.png': 'img'})
    check(f'{n}: anchors recorded as element "a"', all(i['element'] == 'a' for i in link_items if '/img/' not in i['url']))
    eq(f'{n}: broken links flagged', sorted(i['url'] for i in link_items if i['is_broken']), sorted([f'{base}/missing', f'{dead}/', f'{base}/img/missing.png', f'{base}/p2-only-404']))
    redirect = next((i for i in link_items if i['url'] == f'{base}/redirect-301'), {})
    eq(f'{n}: redirecting link -> final_url and chain', (redirect.get('redirected'), redirect.get('final_url'), len(redirect.get('redirect_chain', []))), (True, f'{base}/ok', 1))
    head405 = next((i for i in link_items if i['url'] == f'{base}/head-405'), {})
    eq(f'{n}: link with HEAD 405 -> GET 200', (head405.get('http_status'), head405.get('method')), (200, 'GET'))

    eq(f'{n}: page.html -> status and links_found', (page_items[p1]['http_status'], page_items[p1]['links_found']), (200, 12))
    eq(f'{n}: page2.html -> links_found', page_items[p2]['links_found'], 4)
    eq(f'{n}: links_checked adds up to the link items', sum(i['links_checked'] or 0 for i in page_items.values()), len(link_items))
    check(f'{n}: page.html note counts the skipped links', '7 link(s) skipped' in str(page_items[p1]['note']), page_items[p1]['note'])
    check(f'{n}: cross-page duplicates are mentioned in a page note', sum('already checked' in str(i['note']) for i in (page_items[p1], page_items[p2])) >= 1)

    eq(f'{n}: oversize page -> still a 200 page item with the early link', (page_items[p3]['http_status'], page_items[p3]['links_found'], page_items[p3]['links_checked']), (200, 1, 1))
    check(f'{n}: oversize page -> truncation is reported', 'byte limit' in str(page_items[p3]['note']), page_items[p3]['note'])
    eq(f'{n}: oversize page -> link beyond the size limit is never requested', STATE.count('/big-late'), 0)
    eq(f'{n}: 404 page -> charged status item without links', (page_items[p404]['status'], page_items[p404]['http_status'], page_items[p404]['is_broken'], page_items[p404]['links_found']), ('ok', 404, True, None))
    eq(f'{n}: unreachable page -> error item', (page_items[pdead]['status'], page_items[pdead]['http_status'], page_items[pdead]['links_found']), ('error', None, None))
    eq(f'{n}: non-HTML page -> no links', (page_items[pimg]['http_status'], page_items[pimg]['links_found']), (200, 0))
    check(f'{n}: non-HTML page -> note explains', 'Not an HTML page' in str(page_items[pimg]['note']), page_items[pimg]['note'])

    eq(f'{n}: links inside comments and scripts are not checked', (STATE.count('/commented-out'), STATE.count('/in-script')), (0, 0))
    eq(f'{n}: no crawling - a link on a linked page is never requested', STATE.count('/should-not-be-crawled'), 0)
    eq(f'{n}: linked pages are not downloaded (HEAD only)', (STATE.count('/site/sub/rel.html', 'HEAD'), STATE.count('/site/sub/rel.html', 'GET')), (1, 0))
    eq(f'{n}: each input page is fetched exactly once', (STATE.count('/site/page.html', 'GET'), STATE.count('/site/page2.html', 'GET')), (1, 1))
    eq(f'{n}: a shared link is requested once', STATE.count('/ok', 'HEAD'), 2)  # once as a link + once as the /redirect-301 target

    ok_count = sum(1 for i in run.items if i['status'] == 'ok')
    eq(f'{n}: "ok" items (5 pages + 14 links)', ok_count, 19)
    eq(f'{n}: total items (6 pages + 15 links)', len(run.items), 21)
    eq(f'{n}: charged "result" events equal "ok" items', run.result_events, ok_count)

    # Default options: images are not checked; without cross-page de-duplication nothing changes for one page.
    single = run_actor(tmp, 'pages-default', {'urls': [p1], 'mode': 'pageLinks', 'dedupeAcrossPages': False, 'timeoutSecs': TIMEOUT_SECS, 'retries': 0}, pay_per_event=True)
    links = [i for i in single.items if i['item_type'] == 'link']
    eq(f'{single.name}: exit code', single.exit_code, 0)
    eq(f'{single.name}: includeImages off -> 10 anchor links, no images', (len(links), sorted({i['element'] for i in links})), (10, ['a']))
    eq(f'{single.name}: image addresses never requested', (STATE.count('/img/logo.png'), STATE.count('/img/missing.png')), (0, 0))
    eq(f'{single.name}: charged "result" events equal "ok" items', single.result_events, sum(1 for i in single.items if i['status'] == 'ok'))

    capped = run_actor(tmp, 'pages-capped', {'urls': [p1], 'mode': 'pageLinks', 'maxLinksPerPage': 3, 'timeoutSecs': TIMEOUT_SECS, 'retries': 0}, pay_per_event=False)
    page = next((i for i in capped.items if i['item_type'] == 'page'), {})
    eq(f'{capped.name}: maxLinksPerPage caps the checked links', (len([i for i in capped.items if i['item_type'] == 'link']), page.get('links_found'), page.get('links_checked')), (3, 10, 3))
    check(f'{capped.name}: the cap is reported in the page note', 'maxLinksPerPage' in str(page.get('note')), page.get('note'))


def scenario_limits_and_failures(tmp: Path, base: str, dead: str) -> None:
    # Charge limit: locally every event costs $1 (the SDK also logs a synthetic $1 dataset-item event per stored
    # item), so $6 allows exactly 3 charged results out of 12.
    run = run_actor(tmp, 'charge-limit', {'urls': [f'{base}/ok?n={i}' for i in range(12)]}, pay_per_event=True, extra_env={'ACTOR_MAX_TOTAL_CHARGE_USD': '6'})
    eq(f'{run.name}: stops cleanly (exit 0) at the charge limit', run.exit_code, 0)
    eq(f'{run.name}: stored items and charged events stop at the limit', (len(run.items), run.result_events), (3, 3))
    check(f'{run.name}: log line about the charge limit', 'Charge limit reached' in run.log, run.log[-500:])

    for label, bad in (('empty-urls', {'urls': []}), ('bad-mode', {'urls': [f'{base}/ok'], 'mode': 'crawl'})):
        run = run_actor(tmp, f'invalid-{label}', bad, pay_per_event=True)
        BASELINE['cpu'], BASELINE['wall'] = run.cpu_secs, run.seconds  # a run that only starts up and exits
        check(f'{run.name}: invalid input exits non-zero', run.exit_code != 0, run.exit_code)
        check(f'{run.name}: clear error message', 'Invalid input:' in run.log, run.log[-300:])
        eq(f'{run.name}: nothing stored, nothing charged', (len(run.items), run.result_events), (0, 0))
        eq(f'{run.name}: no request sent', sum(STATE.hits.values()), 0)

    run = run_actor(tmp, 'total-failure', {'urls': [f'{dead}/', 'ftp://127.0.0.1/x'], 'retries': 0, 'timeoutSecs': TIMEOUT_SECS}, pay_per_event=True)
    check(f'{run.name}: total failure exits non-zero', run.exit_code != 0, run.exit_code)
    eq(f'{run.name}: failed items are still stored, uncharged', (len(run.items), run.result_events, {i['status'] for i in run.items}), (2, 0, {'error'}))


def scenario_volume(tmp: Path, base: str) -> RunResult:
    count = 1000
    run = run_actor(tmp, 'volume', {'urls': [f'{base}/ok?n={i}' for i in range(count)], 'maxConcurrency': 20, 'maxConcurrencyPerHost': 20}, pay_per_event=True)
    eq(f'{run.name}: exit code', run.exit_code, 0)
    eq(f'{run.name}: 1000 items, all ok, all charged', (len(run.items), sum(1 for i in run.items if i['ok']), run.result_events), (count, count, count))
    eq(f'{run.name}: every input URL has exactly one item', len({i['url'] for i in run.items}), count)
    check(f'{run.name}: progress is logged', 'Progress:' in run.log)
    check(f'{run.name}: peak memory measured and under 256 MB', 0 < run.max_rss_mb < 256, f'{run.max_rss_mb:.0f} MB')
    return run


def main() -> int:
    global FIXTURE_DIR  # noqa: PLW0603
    tmp = Path(tempfile.mkdtemp(prefix='bulk-url-selftest-'))
    FIXTURE_DIR = (tmp / 'fixtures').resolve()
    FIXTURE_DIR.mkdir()
    server, port = start_http_server()
    base = f'http://127.0.0.1:{port}'
    dead = f'http://127.0.0.1:{closed_port()}'
    garbage = f'http://127.0.0.1:{start_garbage_server()}'
    slow_server, slow_port = start_http_server()  # a second "host" for the fixtures that hang
    slow = f'http://127.0.0.1:{slow_port}'
    tls = f'https://127.0.0.1:{start_tls_server(tmp / "tls")}'
    write_fixtures(FIXTURE_DIR, base, dead)
    print(f'Fixtures on {base} (closed port: {dead}, non-HTTP server: {garbage}), temp dir {tmp}')

    volume = None
    try:
        fields = static_checks()
        scenario_list(tmp, base, slow, dead, garbage, tls, fields)
        scenario_options(tmp, base, slow)
        scenario_pages(tmp, base, dead, fields)
        scenario_limits_and_failures(tmp, base, dead)
        volume = scenario_volume(tmp, base)
    except Exception as exc:  # noqa: BLE001 - a crash in the test itself is a failure, not a pass
        import traceback  # noqa: PLC0415

        traceback.print_exc()
        check('self-test ran to the end', False, exc)
    finally:
        server.shutdown()
        slow_server.shutdown()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    if volume is not None and volume.items:
        n = len(volume.items)
        cpu0, wall0 = BASELINE.get('cpu', 0.0), BASELINE.get('wall', 0.0)
        print(
            f'Measured on {n} loopback URLs (concurrency 20, local file storage): whole run {volume.seconds:.2f} s wall / '
            f'{volume.cpu_secs:.2f} s CPU; start-up alone {wall0:.2f} s wall / {cpu0:.2f} s CPU; '
            f'per result {(volume.seconds - wall0) / n * 1000:.2f} ms wall / {(volume.cpu_secs - cpu0) / n * 1000:.2f} ms CPU; '
            f'peak RSS {volume.max_rss_mb:.0f} MB'
        )
    if passed == total:
        shutil.rmtree(tmp, ignore_errors=True)
        print(f'SELFTEST PASS {passed}/{total}')
        return 0
    print(f'Temp dir kept for inspection: {tmp}')
    print(f'SELFTEST FAIL {passed}/{total}')
    return 1


if __name__ == '__main__':
    sys.exit(main())
