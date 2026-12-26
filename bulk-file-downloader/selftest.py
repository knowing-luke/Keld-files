#!/usr/bin/env python3
"""Self-test for the Bulk File Downloader Actor.

Run from the Actor folder:

    python3 selftest.py            # full self-test, prints `SELFTEST PASS n/n` and exits 0
    python3 selftest.py --bench    # additionally measures time and memory per result
    python3 selftest.py --verbose  # also prints the Actor logs of every run

It starts an HTTP server on 127.0.0.1 with generated fixtures and runs the Actor as a subprocess
(`python -m src`) against a temporary local storage directory. No public internet is used.
"""

from __future__ import annotations

import ast
import asyncio
import datetime
import hashlib
import ipaddress
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

HERE = Path(__file__).resolve().parent
MIB = 1024 * 1024

# The self-test must never leave 127.0.0.1, whatever proxy settings the machine has.
for _name in list(os.environ):
    if _name.lower() in ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'):
        os.environ.pop(_name)

sys.path.insert(0, str(HERE))

BIG_TOTAL = 64 * MIB  # size of the oversize fixtures; the cap in the tests is 3 MB
KEY_RE = re.compile(r"^[a-zA-Z0-9!\-_.'()]{1,256}$")

# --------------------------------------------------------------------------------------------
# Check bookkeeping
# --------------------------------------------------------------------------------------------

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: object, detail: object = '') -> bool:
    ok = bool(condition)
    RESULTS.append((name, ok, '' if ok else str(detail)))
    return ok


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------------------------
# Fixture server
# --------------------------------------------------------------------------------------------


class Fixtures:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.files: dict[str, tuple[bytes, str]] = {}
        self.lock = threading.Lock()
        self.hits: dict[str, int] = {}
        self.sent: dict[str, int] = {}
        self.uploads: dict[str, dict] = {}
        self.release = threading.Event()

        def add(path: str, data: bytes, content_type: str) -> None:
            self.files[path] = (data, content_type)
            target = root / path.lstrip('/')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        add('/files/hello.txt', b'Hello, bulk file downloader!\nSecond line.\n', 'text/plain; charset=utf-8')
        add('/files/blob.bin', os.urandom(2 * MIB + 123), 'application/octet-stream')
        add('/files/redirected.txt', b'You were redirected here.\n', 'text/plain')
        add('/files/report.csv', b'id,name\n1,alpha\n2,beta\n', 'text/csv')
        add('/files/resume.txt', 'R\u00e9sum\u00e9 body\n'.encode(), 'text/plain; charset=utf-8')
        add('/a/data.json', b'{"source": "a",   "values": [1, 2, 3]}\n', 'application/json')
        add('/b/data.json', b'{"source": "b", "values": []}\n', 'application/json; charset=utf-8')
        add('/files/empty.dat', b'', 'application/octet-stream')
        add('/files/noname.txt', b'no name in the URL\n', 'text/plain')
        add('/files/flaky.txt', b'worked on the second attempt\n', 'text/plain')
        add('/files/\u6587\u4ef6.pdf', b'%PDF-1.4 fake pdf body ' + os.urandom(64), 'application/pdf; qs=0.001')
        add('/files/INPUT.json', b'{"this": "is a downloaded file, not the Actor input"}', 'application/json')
        add('/files/secure.txt', b'served over TLS\n' * 4096, 'text/plain')

    def count(self, path: str) -> int:
        with self.lock:
            return self.hits.get(path, 0)


def make_handler(fx: Fixtures) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_args: object) -> None:
            pass

        def _send(self, status: int, body: bytes, content_type: str | None, extra: dict | None = None) -> None:
            self.send_response(status)
            if content_type:
                self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path: str, extra: dict | None = None) -> None:
            body, content_type = fx.files[path]
            self._send(200, body, content_type, extra)

        def _stream_zeros(self, path: str, *, chunked: bool) -> None:
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            if chunked:
                self.send_header('Transfer-Encoding', 'chunked')
            else:
                self.send_header('Content-Length', str(BIG_TOTAL))
            self.end_headers()
            block = b'\0' * 65536
            sent = 0
            try:
                while sent < BIG_TOTAL:
                    if chunked:
                        self.wfile.write(b'%x\r\n' % len(block) + block + b'\r\n')
                    else:
                        self.wfile.write(block)
                    sent += len(block)
                    with fx.lock:
                        fx.sent[path] = fx.sent.get(path, 0) + len(block)
                    time.sleep(0.001)
                if chunked:
                    self.wfile.write(b'0\r\n\r\n')
            except OSError:
                pass
            self.close_connection = True

        def do_GET(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            with fx.lock:
                fx.hits[path] = fx.hits.get(path, 0) + 1
                hit = fx.hits[path]

            if path in fx.files and path.startswith(('/files/', '/a/', '/b/')):
                self._file(path)
            elif path == '/redirect':
                self.send_response(302)
                self.send_header('Location', '/files/redirected.txt')
                self.send_header('Content-Length', '0')
                self.end_headers()
            elif path == '/download':
                self._file('/files/report.csv', {'Content-Disposition': 'attachment; filename="report final.csv"'})
            elif path == '/dl-utf8':
                self._file(
                    '/files/resume.txt',
                    {'Content-Disposition': "attachment; filename=\"fallback.txt\"; filename*=UTF-8''r%C3%A9sum%C3%A9.txt"},
                )
            elif path == '/noname/':
                self._file('/files/noname.txt')
            elif path == '/flaky':
                if hit == 1:
                    self._send(503, b'try again', 'text/plain')
                else:
                    self._file('/files/flaky.txt')
            elif path == '/slow-headers':
                fx.release.wait(30)
                try:
                    self._send(200, b'too late', 'text/plain')
                except OSError:
                    pass
                self.close_connection = True
            elif path == '/slow-body':
                self.send_response(200)
                self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Content-Length', '100000')
                self.end_headers()
                try:
                    self.wfile.write(b'x' * 1000)
                    self.wfile.flush()
                    fx.release.wait(30)
                except OSError:
                    pass
                self.close_connection = True
            elif path == '/truncated':
                self.send_response(200)
                self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Content-Length', '1000')
                self.end_headers()
                self.wfile.write(b'y' * 500)
                self.wfile.flush()
                self.close_connection = True
            elif path == '/big-declared':
                self._stream_zeros(path, chunked=False)
            elif path == '/big-chunked':
                self._stream_zeros(path, chunked=True)
            elif path == '/list.txt':
                base = f'http://127.0.0.1:{self.server.server_address[1]}'
                body = f'# two files\n{base}/files/hello.txt\n\n{base}/a/data.json\n'.encode()
                self._send(200, body, 'text/plain')
            elif path.startswith('/bench/'):
                size = int(path.rsplit('-', 1)[-1].split('.')[0])
                self._send(200, b'\xa5' * size, 'application/octet-stream')
            else:
                self._send(404, b'not found', 'text/plain')

        def do_PUT(self) -> None:  # noqa: N802 - a stand-in for the Apify "set record" API endpoint
            digest = hashlib.sha256()
            size = 0
            transfer_encoding = (self.headers.get('Transfer-Encoding') or '').lower()
            if 'chunked' in transfer_encoding:
                while True:
                    length = int(self.rfile.readline().split(b';')[0].strip() or b'0', 16)
                    if length == 0:
                        self.rfile.readline()
                        break
                    data = self.rfile.read(length)
                    self.rfile.read(2)
                    digest.update(data)
                    size += len(data)
            else:
                left = int(self.headers.get('Content-Length') or 0)
                while left:
                    data = self.rfile.read(min(65536, left))
                    if not data:
                        break
                    digest.update(data)
                    size += len(data)
                    left -= len(data)
            with fx.lock:
                fx.uploads[unquote(urlsplit(self.path).path)] = {
                    'sha256': digest.hexdigest(),
                    'size': size,
                    'chunked': 'chunked' in transfer_encoding,
                    'content_type': self.headers.get('Content-Type'),
                }
            self._send(201, b'', None)

    return Handler


def make_tls_material(folder: Path, label: str) -> tuple[Path, Path, Path]:
    """Create a throw-away CA and a certificate for localhost. Returns (ca, certificate, key) paths."""
    from cryptography import x509  # noqa: PLC0415 - `cryptography` is installed with the Apify SDK
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415
    from cryptography.x509.oid import NameOID  # noqa: PLC0415

    now = datetime.datetime.now(datetime.timezone.utc)

    def build(common_name: str, *, issuer: tuple | None) -> tuple:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        builder = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(issuer[1] if issuer else name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        )
        if issuer:
            names = [x509.DNSName('localhost'), x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]
            builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
        return key, name, builder.sign(issuer[0] if issuer else key, hashes.SHA256())

    ca_key, ca_name, ca_cert = build(f'selftest CA {label}', issuer=None)
    leaf_key, _, leaf_cert = build('localhost', issuer=(ca_key, ca_name))
    folder.mkdir(parents=True, exist_ok=True)
    ca_path, cert_path, key_path = folder / f'{label}-ca.pem', folder / f'{label}-cert.pem', folder / f'{label}-key.pem'
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return ca_path, cert_path, key_path


def start_server(fx: Fixtures, tls: tuple[Path, Path] | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(fx))
    server.daemon_threads = True
    if tls:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(tls[0]), str(tls[1]))
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --------------------------------------------------------------------------------------------
# Running the Actor
# --------------------------------------------------------------------------------------------


@dataclass
class ActorRun:
    returncode: int
    log: str
    seconds: float
    cpu_seconds: float
    max_rss_mb: float
    storage: Path

    def items(self) -> list[dict]:
        folder = self.storage / 'datasets' / 'default'
        if not folder.is_dir():
            return []
        return [
            json.loads(path.read_text())
            for path in sorted(folder.glob('*.json'))
            if path.name != '__metadata__.json'
        ]

    def charges(self) -> list[dict]:
        folder = self.storage / 'datasets' / 'charging-log'
        if not folder.is_dir():
            return []
        return [
            json.loads(path.read_text())
            for path in sorted(folder.glob('*.json'))
            if path.name != '__metadata__.json'
        ]

    def charged_results(self) -> int:
        return sum(entry['charged_count'] for entry in self.charges() if entry['event_name'] == 'result')

    def record_path(self, key: str) -> Path:
        return self.storage / 'key_value_stores' / 'default' / quote(key, safe='')

    def record_json(self, key: str) -> dict | None:
        path = self.record_path(key)
        return json.loads(path.read_text()) if path.is_file() else None


VERBOSE = '--verbose' in sys.argv


def run_actor(
    storage: Path,
    actor_input: object,
    *,
    pay_per_event: bool,
    extra_env: dict[str, str] | None = None,
    purge: bool = True,
    label: str = '',
) -> ActorRun:
    """Run the Actor the way the platform starts it (`python -m src`) with local storage."""
    kvs = storage / 'key_value_stores' / 'default'
    kvs.mkdir(parents=True, exist_ok=True)
    (kvs / 'INPUT.json').write_text(json.dumps(actor_input))

    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(('APIFY_', 'ACTOR_', 'CRAWLEE_'))
    }
    env['APIFY_LOCAL_STORAGE_DIR'] = str(storage)
    env['CRAWLEE_STORAGE_DIR'] = str(storage)
    env['PYTHONUNBUFFERED'] = '1'
    if pay_per_event:
        env['ACTOR_TEST_PAY_PER_EVENT'] = 'true'
        env['ACTOR_USE_CHARGING_LOG_DATASET'] = 'true'
    if not purge:
        env['APIFY_PURGE_ON_START'] = '0'
    env.update(extra_env or {})

    log_path = storage / f'actor-{label or "run"}.log'
    started = time.monotonic()
    with log_path.open('wb') as log_file:
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, '-m', 'src'], cwd=HERE, env=env, stdout=log_file, stderr=subprocess.STDOUT
        )
        deadline = time.monotonic() + 180
        while True:
            pid, status, usage = os.wait4(process.pid, os.WNOHANG)
            if pid:
                break
            if time.monotonic() > deadline:
                process.kill()
                pid, status, usage = os.wait4(process.pid, 0)
                break
            time.sleep(0.02)
    seconds = time.monotonic() - started
    returncode = os.waitstatus_to_exitcode(status)
    process.returncode = returncode
    log = log_path.read_text(errors='replace')
    if VERBOSE:
        print(f'----- Actor log: {label} (exit {returncode}, {seconds:.1f} s) -----\n{log}')
    return ActorRun(
        returncode=returncode,
        log=log,
        seconds=seconds,
        cpu_seconds=usage.ru_utime + usage.ru_stime,
        max_rss_mb=usage.ru_maxrss / 1024,
        storage=storage,
    )


# --------------------------------------------------------------------------------------------
# Static checks: Actor definition files
# --------------------------------------------------------------------------------------------


def input_fields_read_in_code() -> set[str]:
    """Names of the input fields the code reads, taken from the source with the AST."""
    tree = ast.parse((HERE / 'src' / 'main.py').read_text())
    readers = {'_int_field', '_bool_field', '_str_field', '_list_field'}
    fields: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in readers and len(node.args) >= 2:
            arg = node.args[1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                fields.add(arg.value)
        # Direct reads such as raw.get('field') or raw['field'] on the input object.
        if (
            isinstance(func, ast.Attribute)
            and func.attr == 'get'
            and isinstance(func.value, ast.Name)
            and func.value.id in ('raw', 'actor_input')
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            fields.add(node.args[0].value)
    return fields


def static_checks() -> dict:
    actor_json = input_schema = dataset_schema = None
    try:
        actor_json = json.loads((HERE / '.actor' / 'actor.json').read_text())
    except (OSError, ValueError) as exc:
        check('actor.json is valid JSON', False, exc)
    try:
        input_schema = json.loads((HERE / '.actor' / 'input_schema.json').read_text())
    except (OSError, ValueError) as exc:
        check('input_schema.json is valid JSON', False, exc)
    if actor_json is None or input_schema is None:
        return {}

    check('actor.json is valid JSON', True)
    check('input_schema.json is valid JSON', True)
    check(
        'actor.json has the required definition fields',
        actor_json.get('actorSpecification') == 1
        and actor_json.get('name') == 'bulk-file-downloader'
        and actor_json.get('title')
        and actor_json.get('description')
        and actor_json.get('version') == '0.1'
        and actor_json.get('buildTag') == 'latest',
        actor_json,
    )
    linked = {
        'dockerfile': actor_json.get('dockerfile'),
        'readme': actor_json.get('readme'),
        'input': actor_json.get('input'),
        'output': actor_json.get('output'),
        'dataset': (actor_json.get('storages') or {}).get('dataset'),
    }
    missing = [
        name for name, rel in linked.items() if not isinstance(rel, str) or not (HERE / '.actor' / rel).is_file()
    ]
    check('actor.json links to existing Dockerfile, README, input, output and dataset schema', not missing, missing)
    for name in ('output', 'dataset'):
        try:
            json.loads((HERE / '.actor' / linked[name]).read_text())
            check(f'{name} schema is valid JSON', True)
        except (OSError, ValueError, TypeError) as exc:
            check(f'{name} schema is valid JSON', False, exc)

    properties = input_schema.get('properties') or {}
    check(
        'input schema has the top-level structure the specification requires',
        input_schema.get('schemaVersion') == 1 and input_schema.get('type') == 'object' and input_schema.get('title'),
    )
    incomplete = [
        name
        for name, spec in properties.items()
        if not (spec.get('title') and spec.get('description') and spec.get('type'))
        or (spec.get('type') in ('array', 'string') and not spec.get('editor'))
    ]
    check('every input field has a title, description, type and (where required) editor', not incomplete, incomplete)

    read = input_fields_read_in_code()
    check('every input field read in code exists in the input schema', read and read <= set(properties), read - set(properties))
    check('every input schema field is read by the code', set(properties) <= read, set(properties) - read)

    from src import main as actor  # noqa: PLC0415

    defaults = actor.parse_input({'urls': ['http://127.0.0.1/x']})
    in_code = {
        'fileNamePattern': defaults.pattern,
        'maxConcurrency': defaults.max_concurrency,
        'timeoutSecs': defaults.timeout_secs,
        'maxFileSizeMb': defaults.max_file_size_mb,
        'maxRetries': defaults.max_retries,
        'createZip': defaults.create_zip,
    }
    in_schema = {name: properties.get(name, {}).get('default') for name in in_code}
    check('defaults in code match the defaults in the input schema', in_code == in_schema, (in_code, in_schema))

    bound_problems = []
    for name, spec in properties.items():
        if spec.get('type') != 'integer':
            continue
        for value, should_pass in (
            (spec['minimum'], True),
            (spec['maximum'], True),
            (spec['minimum'] - 1, False),
            (spec['maximum'] + 1, False),
        ):
            try:
                actor.parse_input({'urls': ['http://127.0.0.1/x'], name: value})
                passed = True
            except actor.InputError:
                passed = False
            if passed != should_pass:
                bound_problems.append((name, value))
    check('integer limits in code match minimum/maximum in the input schema', not bound_problems, bound_problems)

    rejected = []
    for bad in (
        None,
        [],
        {},
        {'urls': []},
        {'urls': 'http://127.0.0.1/x'},
        {'urls': ['http://127.0.0.1/x'], 'maxConcurrency': 'ten'},
        {'urls': ['http://127.0.0.1/x'], 'maxRetries': True},
        {'urls': ['http://127.0.0.1/x'], 'createZip': 'yes'},
        {'urls': ['http://127.0.0.1/x'], 'fileNamePattern': '{bogus}-{filename}'},
        {'urls': ['http://127.0.0.1/x'], 'fileNamePattern': '{filename'},
    ):
        try:
            actor.parse_input(bad)
            rejected.append(bad)
        except actor.InputError as exc:
            if not str(exc):
                rejected.append(bad)
    check('invalid inputs are rejected with an error message', not rejected, rejected)

    url_cases = {
        'http://example.com/a.pdf': True,
        'HTTPS://example.com/a.pdf': True,
        'ftp://example.com/a.pdf': False,
        'file:///etc/passwd': False,
        'javascript:alert(1)': False,
        'example.com/a.pdf': False,
        'http://': False,
        'http://exa mple.com/a': False,
        'https://user:secret@example.com/a.pdf': False,
        '': False,
        12: False,
    }
    wrong = [url for url, valid in url_cases.items() if (actor.url_problem(url) is None) != valid]
    check('only http(s) URLs pass URL validation', not wrong, wrong)

    key_cases = [
        'report final.csv', 'r\u00e9sum\u00e9.txt', '\u6587\u4ef6.pdf', 'INPUT.json', 'OUTPUT', 'ALL_FILES.zip',
        'a/b\\c.txt', '..', '.hidden', 'x' * 400 + '.tar.gz', 'APIFY_GLOBAL_STATE', '', 'weird:*?"<>|name.bin',
    ]  # fmt: skip
    registry = actor.KeyRegistry()
    keys = [registry.assign(name) for name in key_cases + key_cases]
    bad_keys = [key for key in keys if not KEY_RE.match(key) or key.lower().split('.')[0] in ('input', 'output')]
    check('generated keys are valid key-value store keys and avoid reserved names', not bad_keys, bad_keys)
    check('generated keys never collide (case-insensitive)', len({key.lower() for key in keys}) == len(keys), keys)

    return {'dataset_schema': json.loads((HERE / '.actor' / linked['dataset']).read_text())}


def item_schema_problems(item: dict, fields: dict) -> list[str]:
    """A small JSON-schema check (type, enum, required) of a dataset item against the dataset schema."""
    types = {'string': str, 'integer': int, 'number': (int, float), 'boolean': bool, 'null': type(None)}
    problems = []
    properties = fields.get('properties', {})
    for name in fields.get('required', []):
        if name not in item:
            problems.append(f'missing {name}')
    for name, value in item.items():
        spec = properties.get(name)
        if spec is None:
            problems.append(f'{name} is not in the dataset schema')
            continue
        allowed = spec['type'] if isinstance(spec['type'], list) else [spec['type']]
        if not any(
            isinstance(value, types[t]) and not (t in ('integer', 'number') and isinstance(value, bool))
            for t in allowed
        ):
            problems.append(f'{name}={value!r} is not of type {allowed}')
        if 'enum' in spec and value not in spec['enum']:
            problems.append(f'{name}={value!r} is not one of {spec["enum"]}')
    for name in properties:
        if name not in item:
            problems.append(f'{name} missing from the item')
    return problems


# --------------------------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------------------------


def build_main_input(base: str, tls_base: str, bad_tls_base: str) -> tuple[list, dict[str, list[tuple[str, str | None]]]]:
    """The fixture URLs and, per URL, the expected outcomes: (status, fixture path or None)."""
    entries: list = [
        f'{base}/files/hello.txt',  # small text file, as a plain string
        {'url': f'{base}/files/blob.bin'},  # ~2 MB binary, as a request-list object
        f'{base}/redirect',  # 302 -> /files/redirected.txt
        f'{base}/download?id=7',  # Content-Disposition file name
        f'{base}/dl-utf8',  # Content-Disposition with RFC 5987 file name
        f'{base}/a/data.json',  # same file name as the next one
        f'{base}/b/data.json',
        f'{base}/missing.txt',  # 404
        f'{base}/slow-headers',  # slower than the timeout
        f'{base}/slow-body',  # stalls in the middle of the body
        f'{base}/big-declared',  # larger than the cap, Content-Length known
        f'{base}/big-chunked',  # larger than the cap, size unknown up front
        f'{base}/flaky',  # 503 once, then 200
        f'{base}/truncated',  # connection drops in the middle of the body
        f'{base}/noname/',  # no file name in the URL
        f'{base}/files/empty.dat',  # zero bytes
        {'requestsFromUrl': f'{base}/list.txt'},  # a text file listing two more URLs
        f'{base}/files/%E6%96%87%E4%BB%B6.pdf',  # non-ASCII file name
        f'{base}/files/INPUT.json',  # a name that must not overwrite the Actor input
        'ftp://example.com/file.txt',  # malformed: not http(s)
        'not a url',  # malformed
        {'foo': 'bar'},  # malformed: no url
        {'requestsFromUrl': f'{base}/missing-list.txt'},  # URL list that does not exist
        {'url': f'{base}/files/hello.txt', 'method': 'GET'},  # the same file a third time
        f'{tls_base}/files/secure.txt',  # HTTPS with a certificate the Actor trusts
        f'{bad_tls_base}/files/secure.txt',  # HTTPS with a certificate from an unknown CA
    ]
    expected: dict[str, list[tuple[str, str | None]]] = {
        f'{base}/files/hello.txt': [('ok', '/files/hello.txt')] * 3,
        f'{base}/files/blob.bin': [('ok', '/files/blob.bin')],
        f'{base}/redirect': [('ok', '/files/redirected.txt')],
        f'{base}/download?id=7': [('ok', '/files/report.csv')],
        f'{base}/dl-utf8': [('ok', '/files/resume.txt')],
        f'{base}/a/data.json': [('ok', '/a/data.json')] * 2,
        f'{base}/b/data.json': [('ok', '/b/data.json')],
        f'{base}/missing.txt': [('error', None)],
        f'{base}/slow-headers': [('error', None)],
        f'{base}/slow-body': [('error', None)],
        f'{base}/big-declared': [('error', None)],
        f'{base}/big-chunked': [('error', None)],
        f'{base}/flaky': [('ok', '/files/flaky.txt')],
        f'{base}/truncated': [('error', None)],
        f'{base}/noname/': [('ok', '/files/noname.txt')],
        f'{base}/files/empty.dat': [('ok', '/files/empty.dat')],
        f'{base}/files/%E6%96%87%E4%BB%B6.pdf': [('ok', '/files/\u6587\u4ef6.pdf')],
        f'{base}/files/INPUT.json': [('ok', '/files/INPUT.json')],
        'ftp://example.com/file.txt': [('error', None)],
        'not a url': [('error', None)],
        '{"foo": "bar"}': [('error', None)],
        f'{base}/missing-list.txt': [('error', None)],
        f'{tls_base}/files/secure.txt': [('ok', '/files/secure.txt')],
        f'{bad_tls_base}/files/secure.txt': [('error', None)],
    }
    return entries, expected


def verify_items(prefix: str, run: ActorRun, fx: Fixtures, expected: dict, dataset_fields: dict) -> list[dict]:
    """Checks shared by the pay-per-event run and the plain run. Returns the ok items."""
    items = run.items()
    expected_count = sum(len(outcomes) for outcomes in expected.values())
    check(f'{prefix}: one dataset item per input item', len(items) == expected_count, f'{len(items)} != {expected_count}')

    by_url: dict[str, list[dict]] = {}
    for item in items:
        by_url.setdefault(item.get('url'), []).append(item)
    check(f'{prefix}: dataset URLs are exactly the input URLs', set(by_url) == set(expected), set(by_url) ^ set(expected))

    wrong_status = []
    wrong_content = []
    for url, outcomes in expected.items():
        got = by_url.get(url, [])
        if sorted(item['status'] for item in got) != sorted(status for status, _ in outcomes):
            wrong_status.append((url, [item['status'] for item in got], [item.get('error') for item in got]))
            continue
        for item, (status, fixture) in zip(got, outcomes, strict=False):
            if status != 'ok':
                continue
            data = fx.files[fixture][0]
            stored = run.record_path(item['key'])
            stored_bytes = stored.read_bytes() if stored.is_file() else None
            if (
                item['size_bytes'] != len(data)
                or item['sha256'] != sha256(data)
                or stored_bytes is None
                or sha256(stored_bytes) != sha256(data)
            ):
                wrong_content.append(url)
    check(f'{prefix}: status is correct for every fixture', not wrong_status, wrong_status)
    check(f'{prefix}: sha256, byte size and stored bytes are correct for every good file', not wrong_content, wrong_content)

    schema_problems = [(item.get('url'), p) for item in items if (p := item_schema_problems(item, dataset_fields))]
    check(f'{prefix}: every dataset item matches the dataset schema', not schema_problems, schema_problems[:3])

    ok_items = [item for item in items if item['status'] == 'ok']
    error_items = [item for item in items if item['status'] == 'error']
    keys = [item['key'] for item in ok_items]
    check(f'{prefix}: keys are valid and unique', all(KEY_RE.match(k or '') for k in keys) and len(set(keys)) == len(keys), keys)
    check(
        f'{prefix}: error items have a message and no stored file',
        all(item['error'] and item['key'] is None and item['sha256'] is None for item in error_items),
        error_items,
    )
    check(f'{prefix}: ok items have no error', all(item['error'] is None for item in ok_items))

    bad_links = []
    for item in ok_items:
        url = item.get('record_url') or ''
        path = Path(unquote(urlsplit(url).path)) if url.startswith('file://') else None
        if path is None or not path.is_file() or sha256(path.read_bytes()) != item['sha256']:
            bad_links.append(item['url'])
    check(f'{prefix}: record_url of every ok item points at the stored file', not bad_links, bad_links)

    input_record = run.record_json('INPUT.json')
    check(f'{prefix}: a downloaded file named INPUT.json did not overwrite the Actor input', isinstance(input_record, dict) and 'urls' in input_record)
    return ok_items


def main_scenarios(fx: Fixtures, servers: dict, work: Path, dataset_fields: dict) -> None:
    base, tls_base, bad_tls_base = servers['base'], servers['tls_base'], servers['bad_tls_base']
    tls_env = {'SSL_CERT_FILE': str(servers['ca'])}  # makes the Actor trust the throw-away test CA
    entries, expected = build_main_input(base, tls_base, bad_tls_base)
    ok_expected = sum(1 for outcomes in expected.values() for status, _ in outcomes if status == 'ok')
    settings = {'maxConcurrency': 6, 'timeoutSecs': 2, 'maxFileSizeMb': 3, 'maxRetries': 1}

    # ---- Run 1: pay-per-event test mode, ZIP requested, default file name pattern ----------
    storage = work / 'run-ppe' / 'storage'
    run = run_actor(storage, {'urls': entries, 'createZip': True, **settings}, pay_per_event=True, extra_env=tls_env, label='ppe')
    check('ppe: Actor exits with code 0', run.returncode == 0, run.log[-1500:])
    ok_items = verify_items('ppe', run, fx, expected, dataset_fields)
    by_url = {item['url']: item for item in run.items()}

    check('ppe: number of ok items is as expected', len(ok_items) == ok_expected, f'{len(ok_items)} != {ok_expected}')
    check(
        'ppe: charged `result` events equal the number of ok items',
        run.charged_results() == len(ok_items) and len(ok_items) > 0,
        f'{run.charged_results()} charged, {len(ok_items)} ok',
    )
    check('ppe: charging log only has `result` and SDK-synthetic events', {c['event_name'] for c in run.charges()} <= {'result', 'apify-default-dataset-item'}, {c['event_name'] for c in run.charges()})

    redirect = by_url.get(f'{base}/redirect', {})
    check(
        'ppe: redirect is followed and final_url is reported',
        redirect.get('final_url') == f'{base}/files/redirected.txt' and redirect.get('filename') == 'redirected.txt',
        redirect,
    )
    disposition = by_url.get(f'{base}/download?id=7', {})
    check(
        'ppe: file name comes from Content-Disposition',
        disposition.get('filename') == 'report final.csv' and disposition.get('key') == 'report_final.csv',
        disposition,
    )
    utf8 = by_url.get(f'{base}/dl-utf8', {})
    check('ppe: RFC 5987 file name is decoded', utf8.get('filename') == 'r\u00e9sum\u00e9.txt' and utf8.get('key') == 'resume.txt', utf8)
    unicode_item = by_url.get(f'{base}/files/%E6%96%87%E4%BB%B6.pdf', {})
    check('ppe: non-ASCII file name is kept and gets a valid key', unicode_item.get('filename') == '\u6587\u4ef6.pdf' and unicode_item.get('key') == 'file.pdf', unicode_item)
    noname = by_url.get(f'{base}/noname/', {})
    check('ppe: a URL without a file name gets one from the content type', noname.get('filename') == 'file.txt', noname)

    data_keys = sorted(item['key'] for item in ok_items if item['filename'] == 'data.json')
    hello_keys = sorted(item['key'] for item in ok_items if item['filename'] == 'hello.txt')
    check('ppe: URLs resolving to the same file name get different keys', data_keys == ['data-2.json', 'data-3.json', 'data.json'] and hello_keys == ['hello-2.txt', 'hello-3.txt', 'hello.txt'], (data_keys, hello_keys))
    same_name_ok = all(
        sha256(run.record_path(item['key']).read_bytes()) == item['sha256']
        for item in ok_items
        if item['filename'] in ('data.json', 'hello.txt')
    )
    check('ppe: each colliding key holds the content of its own URL', same_name_ok)

    missing = by_url.get(f'{base}/missing.txt', {})
    check('ppe: 404 is reported with http_status 404', missing.get('http_status') == 404 and '404' in (missing.get('error') or ''), missing)
    slow = by_url.get(f'{base}/slow-headers', {})
    slow_body = by_url.get(f'{base}/slow-body', {})
    check(
        'ppe: responses slower than the timeout are reported as timed out',
        'Timed out' in (slow.get('error') or '') and 'Timed out' in (slow_body.get('error') or ''),
        (slow.get('error'), slow_body.get('error')),
    )
    check('ppe: transient failures are retried (maxRetries=1 -> 2 attempts)', fx.count('/slow-headers') == 2 and fx.count('/truncated') == 2 and fx.count('/flaky') == 2, fx.hits)
    check('ppe: permanent failures are not retried', fx.count('/missing.txt') == 1 and fx.count('/big-declared') == 1 and fx.count('/big-chunked') == 1, fx.hits)

    declared = by_url.get(f'{base}/big-declared', {})
    chunked = by_url.get(f'{base}/big-chunked', {})
    check(
        'ppe: files over the size cap are rejected',
        'larger than the 3 MB limit' in (declared.get('error') or '') and 'larger than the 3 MB limit' in (chunked.get('error') or ''),
        (declared.get('error'), chunked.get('error')),
    )
    sent_declared = fx.sent.get('/big-declared', 0)
    sent_chunked = fx.sent.get('/big-chunked', 0)
    check(
        'ppe: oversize files are not downloaded in full',
        sent_declared < BIG_TOTAL // 2 and sent_chunked < BIG_TOTAL // 2,
        f'server sent {sent_declared} and {sent_chunked} of {BIG_TOTAL} bytes',
    )
    secure = by_url.get(f'{tls_base}/files/secure.txt', {})
    insecure = by_url.get(f'{bad_tls_base}/files/secure.txt', {})
    check('ppe: HTTPS download works when the certificate is trusted', secure.get('status') == 'ok' and secure.get('key') == 'secure.txt', secure)
    check(
        'ppe: HTTPS certificate from an unknown CA is refused and not retried',
        'certificate could not be verified' in (insecure.get('error') or '') and 'attempts' not in (insecure.get('error') or ''),
        insecure,
    )
    malformed = [by_url.get('ftp://example.com/file.txt', {}), by_url.get('not a url', {}), by_url.get('{"foo": "bar"}', {})]
    check(
        'ppe: malformed entries are rejected with a clear error and no request',
        'only http:// and https://' in (malformed[0].get('error') or '')
        and all(m.get('status') == 'error' and m.get('http_status') is None for m in malformed),
        malformed,
    )

    output = run.record_json('OUTPUT') or {}
    check(
        'ppe: OUTPUT record has the run summary',
        output.get('total') == len(run.items()) and output.get('ok') == len(ok_items) and output.get('failed') == len(run.items()) - len(ok_items),
        output,
    )
    zip_path = run.record_path(output.get('zip_key') or 'missing')
    zip_url = output.get('zip_url') or ''
    check(
        'ppe: OUTPUT records the ZIP key and URL',
        output.get('zip_key') == 'ALL_FILES.zip' and zip_path.is_file() and unquote(urlsplit(zip_url).path) == str(zip_path),
        output,
    )
    if zip_path.is_file():
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            check('ppe: ZIP is not corrupt', archive.testzip() is None)
            check('ppe: ZIP contains exactly the successful files', sorted(names) == sorted(item['key'] for item in ok_items), (sorted(names), sorted(item['key'] for item in ok_items)))
            mismatched = [item['key'] for item in ok_items if item['key'] in names and sha256(archive.read(item['key'])) != item['sha256']]
            check('ppe: every ZIP entry has the sha256 of its file', not mismatched, mismatched)
    else:
        check('ppe: ZIP is not corrupt', False, 'no ZIP')
        check('ppe: ZIP contains exactly the successful files', False, 'no ZIP')
        check('ppe: every ZIP entry has the sha256 of its file', False, 'no ZIP')
    check('ppe: progress is logged', 'Progress: ' in run.log, run.log[-800:])
    ppe_run = run

    # ---- Run 2: restart of the same run (same storage, nothing purged) ---------------------
    hits_before = dict(fx.hits)
    items_before = len(run.items())
    charged_before = run.charged_results()
    zip_path.unlink(missing_ok=True)
    resumed = run_actor(storage, {'urls': entries, 'createZip': True, **settings}, pay_per_event=True, extra_env=tls_env, purge=False, label='resume')
    file_hits_changed = {
        path: (hits_before.get(path, 0), count)
        for path, count in fx.hits.items()
        if count != hits_before.get(path, 0) and path not in ('/list.txt', '/missing-list.txt')
    }
    check('resume: restarted run exits with code 0', resumed.returncode == 0, resumed.log[-1500:])
    check('resume: nothing is downloaded again', not file_hits_changed, file_hits_changed)
    check('resume: no dataset item is pushed twice', len(resumed.items()) == items_before, f'{len(resumed.items())} != {items_before}')
    check('resume: nothing is charged twice', resumed.charged_results() == charged_before, f'{resumed.charged_results()} != {charged_before}')
    rebuilt = resumed.record_path('ALL_FILES.zip')
    if rebuilt.is_file():
        with zipfile.ZipFile(rebuilt) as archive:
            good = sorted(archive.namelist()) == sorted(item['key'] for item in ok_items) and all(
                sha256(archive.read(item['key'])) == item['sha256'] for item in ok_items
            )
        check('resume: ZIP is rebuilt from the stored files', good)
    else:
        check('resume: ZIP is rebuilt from the stored files', False, resumed.record_json('OUTPUT'))

    # ---- Run 3: the same input without pay-per-event, custom pattern, no ZIP ---------------
    fx.hits.clear()
    fx.sent.clear()
    storage = work / 'run-plain' / 'storage'
    plain = run_actor(
        storage,
        {'urls': entries, 'fileNamePattern': '{index}-{name}{ext}', **settings},
        pay_per_event=False,
        extra_env=tls_env,
        label='plain',
    )
    check('plain: run without pay-per-event variables exits with code 0', plain.returncode == 0, plain.log[-1500:])
    plain_ok = verify_items('plain', plain, fx, expected, dataset_fields)
    check('plain: same number of ok items as the pay-per-event run', len(plain_ok) == ok_expected, len(plain_ok))
    check('plain: nothing is charged and no charging log is written', not plain.charges())
    check('plain: no charging warning is logged when the Actor is not monetised', 'Ignored attempt to charge' not in plain.log)
    check('plain: file name pattern is applied to keys', all(re.match(r'^\d{4}-.+', item['key']) for item in plain_ok), [item['key'] for item in plain_ok])
    plain_output = plain.record_json('OUTPUT') or {}
    check('plain: no ZIP is stored unless requested', plain_output.get('zip_key') is None and not plain.record_path('ALL_FILES.zip').exists(), plain_output)

    # ---- Run 4: the user's charge limit is reached -----------------------------------------
    fx.hits.clear()
    good_urls = [f'{base}/files/hello.txt', f'{base}/files/redirected.txt', f'{base}/a/data.json', f'{base}/b/data.json', f'{base}/files/empty.dat']
    storage = work / 'run-limit' / 'storage'
    # In local test mode the SDK prices every event at $1: one result = $1 `result` + $1 synthetic dataset item.
    # A $5 limit therefore pays for two files in full; the last dollar must not buy a third, half-paid one.
    limited = run_actor(storage, {'urls': good_urls, 'maxConcurrency': 4}, pay_per_event=True, extra_env={'ACTOR_MAX_TOTAL_CHARGE_USD': '5'}, label='limit')
    limited_ok = [item for item in limited.items() if item['status'] == 'ok']
    limited_output = limited.record_json('OUTPUT') or {}
    check('limit: run stops cleanly with exit code 0', limited.returncode == 0, limited.log[-1500:])
    check('limit: only as many files as the budget pays for are delivered', len(limited_ok) == 2 and limited.charged_results() == 2, (len(limited_ok), limited.charged_results()))
    check('limit: no file is downloaded that could not be charged', sum(fx.hits.values()) == 2, dict(fx.hits))
    check('limit: a log line says the charge limit was reached', 'Charge limit reached' in limited.log, limited.log[-800:])
    check('limit: OUTPUT reports the limit and the unprocessed URLs', limited_output.get('charge_limit_reached') is True and limited_output.get('not_processed') == 3, limited_output)

    # ---- Runs 5-7: invalid input and total failure exit non-zero ---------------------------
    storage = work / 'run-empty' / 'storage'
    empty = run_actor(storage, {}, pay_per_event=True, label='empty-input')
    check('invalid input: missing "urls" fails with a non-zero exit code and a clear message', empty.returncode != 0 and 'Invalid input' in empty.log and '"urls" is required' in empty.log and not empty.items(), (empty.returncode, empty.log[-600:]))

    storage = work / 'run-badnum' / 'storage'
    badnum = run_actor(storage, {'urls': good_urls, 'maxConcurrency': 0}, pay_per_event=True, label='bad-number')
    check('invalid input: out-of-range number fails before any download', badnum.returncode != 0 and '"maxConcurrency" must be between 1 and 50' in badnum.log and not badnum.items(), (badnum.returncode, badnum.log[-600:]))

    storage = work / 'run-allfail' / 'storage'
    allfail = run_actor(storage, {'urls': [f'{base}/missing.txt', 'ftp://example.com/x']}, pay_per_event=True, label='all-fail')
    check(
        'total failure: exits non-zero, still one error item per URL, nothing charged',
        allfail.returncode != 0 and len(allfail.items()) == 2 and all(i['status'] == 'error' for i in allfail.items()) and allfail.charged_results() == 0,
        (allfail.returncode, allfail.items()),
    )

    print(
        f'measured (pay-per-event fixture run): {ppe_run.seconds:.1f} s wall, {ppe_run.cpu_seconds:.2f} s CPU, '
        f'{ppe_run.max_rss_mb:.0f} MB peak RSS for {len(ppe_run.items())} items ({len(ok_items)} ok); '
        f'most of the wall time is the 2 s timeout fixtures'
    )


def streamed_upload_check(fx: Fixtures, base: str, work: Path) -> None:
    """The platform code path: files are handed to the Apify API client as open files and streamed.

    The real API is not reachable from the self-test, so the upload goes to a stand-in endpoint on
    the fixture server. This proves the Actor's upload call streams the exact bytes; it does not
    prove anything about the real platform.
    """
    from apify_client import ApifyClientAsync  # noqa: PLC0415

    from src import main as actor  # noqa: PLC0415

    source = work / 'upload-source.bin'
    data = fx.files['/files/blob.bin'][0]
    source.write_bytes(data)

    class ApiBackedStore:
        """Mirrors what the SDK's platform key-value store client does in `set_value`."""

        def __init__(self) -> None:
            self.client = ApifyClientAsync(token='selftest', api_url=base).key_value_store('FAKE')  # noqa: S106

        async def set_value(self, key: str, value: object, content_type: str | None = None) -> None:
            await self.client.set_record(key=key, value=value, content_type=content_type)

    async def upload() -> None:
        import warnings  # noqa: PLC0415

        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            await actor.store_file(ApiBackedStore(), "blob (1)'.bin", source, 'application/octet-stream', streamed=True)

    try:
        asyncio.run(upload())
        received = next(iter(fx.uploads.values()), {})
        check(
            'platform upload path: an open file is streamed to the API client byte-for-byte',
            received.get('sha256') == sha256(data) and received.get('size') == len(data) and received.get('chunked') is True,
            fx.uploads,
        )
    except Exception as exc:  # noqa: BLE001
        check('platform upload path: an open file is streamed to the API client byte-for-byte', False, repr(exc))


def benchmark(base: str, work: Path) -> None:
    """Rough local numbers: files are served from 127.0.0.1 and stored on local disk."""
    print('benchmark (local server, local storage - no real network or Apify API latency):')
    scenarios = [
        ('200 x 100 KB', [f'{base}/bench/s{i}-102400.bin' for i in range(200)], False),
        ('200 x 100 KB + ZIP', [f'{base}/bench/s{i}-102400.bin' for i in range(200)], True),
        ('20 x 20 MB', [f'{base}/bench/l{i}-20971520.bin' for i in range(20)], False),
        ('20 x 20 MB + ZIP', [f'{base}/bench/l{i}-20971520.bin' for i in range(20)], True),
    ]
    for label, urls, create_zip in scenarios:
        storage = work / f'bench-{len(urls)}-{create_zip}' / 'storage'
        run = run_actor(storage, {'urls': urls, 'createZip': create_zip}, pay_per_event=True, label='bench')
        ok = sum(1 for item in run.items() if item['status'] == 'ok')
        if run.returncode != 0 or ok != len(urls):
            print(f'  {label}: FAILED (exit {run.returncode}, {ok}/{len(urls)} ok)')
            continue
        print(
            f'  {label}: {run.seconds:.2f} s wall, {run.cpu_seconds:.2f} s CPU, peak RSS {run.max_rss_mb:.0f} MB '
            f'-> {run.seconds / ok * 1000:.1f} ms wall and {run.cpu_seconds / ok * 1000:.1f} ms CPU per result'
        )
        shutil.rmtree(storage.parent, ignore_errors=True)


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix='bfd-selftest-'))
    fx = Fixtures(work / 'fixtures')
    running: list[ThreadingHTTPServer] = []
    base = ''
    try:
        server = start_server(fx)
        running.append(server)
        base = f'http://127.0.0.1:{server.server_address[1]}'
        trusted_ca, trusted_cert, trusted_key = make_tls_material(work / 'tls', 'trusted')
        _other_ca, other_cert, other_key = make_tls_material(work / 'tls', 'unknown')
        tls_server = start_server(fx, (trusted_cert, trusted_key))
        bad_tls_server = start_server(fx, (other_cert, other_key))
        running += [tls_server, bad_tls_server]
        servers = {
            'base': base,
            'tls_base': f'https://localhost:{tls_server.server_address[1]}',
            'bad_tls_base': f'https://localhost:{bad_tls_server.server_address[1]}',
            'ca': trusted_ca,
        }
        context = static_checks()
        if context:
            main_scenarios(fx, servers, work, context['dataset_schema']['fields'])
            streamed_upload_check(fx, base, work)
            if '--bench' in sys.argv:
                benchmark(base, work)
    except Exception as exc:  # noqa: BLE001 - a crash in the self-test is a failed self-test
        import traceback  # noqa: PLC0415

        traceback.print_exc()
        check('self-test ran to the end', False, repr(exc))
    finally:
        fx.release.set()
        for server in running:
            server.shutdown()
            server.server_close()
        if '--keep' in sys.argv:
            print(f'kept working directory: {work}')
        else:
            shutil.rmtree(work, ignore_errors=True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    for name, ok, detail in RESULTS:
        if not ok:
            print(f'FAIL: {name}\n      {detail[:2000]}')
    if passed == len(RESULTS) and RESULTS:
        print(f'SELFTEST PASS {passed}/{len(RESULTS)}')
        return 0
    print(f'SELFTEST FAIL {passed}/{len(RESULTS)}')
    return 1


if __name__ == '__main__':
    sys.exit(main())
