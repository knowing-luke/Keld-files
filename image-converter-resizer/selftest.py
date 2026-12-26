#!/usr/bin/env python3
"""Self-test for the Image Converter & Resizer Actor.

Run with `python3 selftest.py` from the Actor folder. It

* generates image fixtures with Pillow in a temporary directory,
* serves them from a local HTTP server on 127.0.0.1 (no public internet is used),
* runs the Actor as a subprocess (`python -m src`) against local storage, with and
  without the pay-per-event test variables,
* opens every stored output with Pillow and checks format, mode, size and pixels,
* checks the Actor definition files against the code.

Prints `SELFTEST PASS n/n` and exits 0 when every check passes.
"""

from __future__ import annotations

import ast
import base64
import http.server
import importlib.metadata
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageCms, features

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True  # leave no __pycache__ behind in the Actor folder
sys.path.insert(0, str(HERE))

SLOW_SECONDS = 8  # the slow fixture answers after this long; the test timeout is 2 s
ITEM_FIELDS = [
    'url', 'status', 'error', 'key', 'output_url', 'input_format', 'output_format', 'input_bytes',
    'output_bytes', 'saved_percent', 'input_width', 'input_height', 'output_width', 'output_height',
    'animated_input',
]

# A small CMYK ICC profile (CGATS001Compat-v2-micro.icc from the "Compact ICC Profiles"
# collection, released under CC0 1.0). Pillow cannot build a CMYK profile itself, and one is
# needed to test the colour-managed CMYK -> RGB path. zlib-compressed, base64-encoded.
CMYK_ICC_B64 = """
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
bvlfms2Nnw==
"""

# --------------------------------------------------------------------------- #
# Check bookkeeping
# --------------------------------------------------------------------------- #

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: Any, detail: Any = '') -> bool:
    ok = bool(condition)
    RESULTS.append((name, ok, '' if ok else str(detail)))
    if not ok:
        print(f'  FAIL  {name}  {detail}', flush=True)
    return ok


def near(pixel: Any, target: tuple[int, ...], tolerance: int = 16) -> bool:
    values = pixel if isinstance(pixel, tuple) else (pixel,)
    return all(abs(int(a) - int(b)) <= tolerance for a, b in zip(values, target))


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)


def bands(width: int, height: int) -> Image.Image:
    """Red, green and blue vertical thirds."""
    image = Image.new('RGB', (width, height), (0, 255, 0))
    image.paste((255, 0, 0), (0, 0, width // 3, height))
    image.paste((0, 0, 255), (width - width // 3, 0, width, height))
    return image


def oriented_jpeg(path: Path, width: int, height: int) -> None:
    """Blue JPEG with a red block in the stored top-left corner and EXIF orientation 6."""
    image = Image.new('RGB', (width, height), (0, 0, 255))
    image.paste((255, 0, 0), (0, 0, width // 3, height // 3))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90 degrees clockwise to display
    exif[0x010F] = 'SELFTESTCAM'  # Make
    exif[0x0110] = 'SELFTESTMODEL'  # Model
    xmp = (b'<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?><x:xmpmeta xmlns:x="adobe:ns:meta/">'
           b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description '
           b'xmlns:dc="http://purl.org/dc/elements/1.1/" dc:title="SELFTESTXMP"/></rdf:RDF></x:xmpmeta>'
           b'<?xpacket end="w"?>')
    image.save(path, 'JPEG', quality=95, exif=exif, comment=b'SELFTESTCOMMENT', xmp=xmp)


def make_fixtures(directory: Path) -> dict[str, bytes]:
    cmyk_icc = zlib.decompress(base64.b64decode(CMYK_ICC_B64))
    srgb_icc = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()

    # PNG with transparency: left half fully transparent, right half opaque red.
    image = Image.new('RGBA', (64, 48), (255, 0, 0, 255))
    image.paste((0, 0, 0, 0), (0, 0, 32, 48))
    image.save(directory / 'transparent.png')

    # Palette PNG with a transparent colour: left half transparent, right half blue.
    palette = Image.new('P', (32, 32), 0)
    palette.putpalette([0, 0, 0, 0, 0, 255] + [0] * (254 * 3))
    palette.paste(1, (16, 0, 32, 32))
    palette.save(directory / 'palette.png', transparency=0)

    oriented_jpeg(directory / 'exif6.jpg', 300, 200)
    oriented_jpeg(directory / 'exif_big.jpg', 2400, 1600)

    # CMYK JPEGs: white, cyan and black patches; one without and one with an ICC profile.
    cmyk = Image.new('CMYK', (90, 30), (0, 0, 0, 0))
    cmyk.paste((255, 0, 0, 0), (30, 0, 60, 30))
    cmyk.paste((0, 0, 0, 255), (60, 0, 90, 30))
    cmyk.save(directory / 'cmyk.jpg', 'JPEG', quality=95)
    cmyk.save(directory / 'cmyk_icc.jpg', 'JPEG', quality=95, icc_profile=cmyk_icc)

    bands(2000, 1000).save(directory / 'large.png')
    bands(2000, 1000).save(directory / 'large.jpg', 'JPEG', quality=92)
    Image.new('RGB', (40, 30), (10, 200, 30)).save(directory / 'tiny.png')
    Image.new('L', (20, 20), 77).save(directory / 'gray.png')
    Image.new('RGB', (20, 20), (200, 100, 50)).save(directory / 'icc.png', icc_profile=srgb_icc)
    # A greyscale image that (wrongly) carries an RGB profile: the profile must not be copied.
    Image.new('L', (20, 20), 77).save(directory / 'gray_rgbicc.png', icc_profile=srgb_icc)

    # 16-bit greyscale PNG, mid grey.
    Image.new('I;16', (16, 16), 32768).save(directory / 'gray16.png')

    frames = [Image.new('RGB', (60, 40), colour) for colour in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
    frames[0].save(directory / 'anim.gif', save_all=True, append_images=frames[1:], duration=100, loop=0)
    frames = [Image.new('RGB', (60, 40), colour) for colour in ((255, 255, 0), (0, 0, 0))]
    frames[0].save(
        directory / 'anim.webp', save_all=True, append_images=frames[1:], duration=100, loop=0, lossless=True
    )

    # Corrupt images: a JPEG cut in half and a PNG with damaged pixel data.
    buffer = io.BytesIO()
    Image.linear_gradient('L').resize((400, 300)).convert('RGB').save(buffer, 'JPEG', quality=95)
    data = buffer.getvalue()
    (directory / 'corrupt.jpg').write_bytes(data[: len(data) // 2])
    buffer = io.BytesIO()
    Image.radial_gradient('L').save(buffer, 'PNG')
    data = bytearray(buffer.getvalue())
    middle = len(data) // 2
    data[middle : middle + 64] = bytes(64)
    (directory / 'corrupt.png').write_bytes(bytes(data))

    # Not an image at all, although the server labels it image/jpeg.
    (directory / 'notimage.jpg').write_bytes(b'<html><body>This is not an image.</body></html>\n' * 40)

    # Over the pixel limit: a real 63-megapixel PNG (small on disk, 1 bit per pixel) ...
    Image.new('1', (9000, 7000), 1).save(directory / 'bomb.png')
    # ... and a hand-made PNG whose header claims 30000 x 30000 pixels but has almost no data.
    # If the Actor tried to decode it, the error would be about corrupt data, not about size.
    (directory / 'bomb_header.png').write_bytes(
        b'\x89PNG\r\n\x1a\n'
        + png_chunk(b'IHDR', struct.pack('>IIBBBBB', 30000, 30000, 8, 2, 0, 0, 0))
        + png_chunk(b'IDAT', zlib.compress(b'\x00' * 1024))
        + png_chunk(b'IEND', b'')
    )

    # Larger than the 1 MB input limit used in the tests.
    (directory / 'oversize.bin').write_bytes(b'\xff\xd8\xff\xe0' + bytes(1_500_000))

    return {path.name: path.read_bytes() for path in directory.iterdir()}


# --------------------------------------------------------------------------- #
# Local HTTP server
# --------------------------------------------------------------------------- #

CONTENT_TYPES = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp',
    '.bin': 'application/octet-stream',
}


class FixtureServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(('127.0.0.1', 0), FixtureHandler)
        self.files = files
        self.hits: Counter[str] = Counter()
        self.lock = threading.Lock()

    @property
    def base(self) -> str:
        return f'http://127.0.0.1:{self.server_address[1]}'

    def handle_error(self, request: Any, client_address: Any) -> None:
        # The Actor drops connections on purpose (timeout, size cap); that is not a server error.
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class FixtureHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server: FixtureServer

    def log_message(self, *args: Any) -> None:  # keep the test output quiet
        pass

    def _send(self, status: int, body: bytes = b'', content_type: str = 'text/plain', **headers: str) -> None:
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        with self.server.lock:
            self.server.hits[self.path] += 1
            hit = self.server.hits[self.path]
        path = self.path.split('?', 1)[0]
        name = path.lstrip('/')
        tiny = self.server.files['tiny.png']
        try:
            if name == 'slow.png':
                time.sleep(SLOW_SECONDS)
                self._send(200, tiny, 'image/png')
            elif name == 'redirect':
                self._send(302, Location='/tiny.png')
            elif name == 'loop':
                self._send(302, Location='/loop')
            elif name == 'redirect-ftp':
                self._send(302, Location='ftp://127.0.0.1/tiny.png')
            elif name == 'flaky.png':
                if hit == 1:
                    self._send(503, b'try again')
                else:
                    self._send(200, tiny, 'image/png')
            elif name == 'empty.png':
                self._send(200, b'', 'image/png')
            elif name == 'oversize-chunked.bin':
                # No Content-Length: the size cap has to be enforced while streaming.
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                block = bytes(64 * 1024)
                for _ in range(48):  # 3 MB in total
                    self.wfile.write(f'{len(block):x}\r\n'.encode() + block + b'\r\n')
                self.wfile.write(b'0\r\n\r\n')
            elif name in self.server.files:
                suffix = os.path.splitext(name)[1]
                self._send(200, self.server.files[name], CONTENT_TYPES.get(suffix, 'application/octet-stream'))
            else:
                self._send(404, b'not found')
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # the client gave up (timeout or size cap) - expected


# --------------------------------------------------------------------------- #
# Running the Actor
# --------------------------------------------------------------------------- #


@dataclass
class RunResult:
    code: int
    log: str
    items: list[dict[str, Any]]
    charges: list[dict[str, Any]]
    storage: Path
    seconds: float

    @property
    def kvs(self) -> Path:
        return self.storage / 'key_value_stores' / 'default'

    def by_url(self) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in self.items:
            grouped[item.get('url')].append(item)
        return grouped

    def one(self, url: str) -> dict[str, Any]:
        found = self.by_url().get(url, [])
        return found[0] if len(found) == 1 else {}

    def result_charges(self) -> int:
        return sum(entry.get('charged_count', 0) for entry in self.charges if entry.get('event_name') == 'result')

    def output_bytes(self, item: dict[str, Any]) -> bytes:
        return (self.kvs / item['key']).read_bytes()

    def output_image(self, item: dict[str, Any]) -> Image.Image:
        image = Image.open(io.BytesIO(self.output_bytes(item)))
        image.load()
        return image

    def output_records(self) -> list[str]:
        return sorted(
            path.name for path in self.kvs.iterdir()
            if not path.name.endswith('__metadata__.json') and not path.name.startswith(('INPUT', 'APIFY_', '__'))
        )


def read_dataset(directory: Path) -> list[dict[str, Any]]:
    if not directory.is_dir():
        return []
    files = sorted(path for path in directory.glob('*.json') if path.name != '__metadata__.json')
    return [json.loads(path.read_text()) for path in files]


def run_actor(
    work: Path,
    name: str,
    actor_input: Any,
    *,
    pay_per_event: bool,
    extra_env: dict[str, str] | None = None,
    timeout: int = 240,
    resume: RunResult | None = None,
) -> RunResult:
    if resume is None:
        storage = work / f'storage-{name}'
        kvs = storage / 'key_value_stores' / 'default'
        kvs.mkdir(parents=True)
        (kvs / 'INPUT.json').write_text(json.dumps(actor_input))
    else:
        # Continue in the storage of an earlier run, the way a restarted or resurrected run does.
        storage = resume.storage

    # Start from a clean environment so nothing from the developer's shell (tokens, platform
    # variables) can leak into the run.
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(('APIFY_', 'ACTOR_', 'CRAWLEE_'))
    }
    env.update(CRAWLEE_STORAGE_DIR=str(storage), APIFY_LOCAL_STORAGE_DIR=str(storage), PYTHONUNBUFFERED='1',
               PYTHONDONTWRITEBYTECODE='1')
    if pay_per_event:
        env.update(ACTOR_TEST_PAY_PER_EVENT='true', ACTOR_USE_CHARGING_LOG_DATASET='true')
    if resume is not None:
        env.update(CRAWLEE_PURGE_ON_START='false', APIFY_PURGE_ON_START='false')
    env.update(extra_env or {})

    started = time.monotonic()
    process = subprocess.run(  # noqa: S603 - runs this Actor, the way the platform does
        [sys.executable, '-m', 'src'], cwd=HERE, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    seconds = time.monotonic() - started
    result = RunResult(
        code=process.returncode,
        log=process.stdout + process.stderr,
        items=read_dataset(storage / 'datasets' / 'default'),
        charges=read_dataset(storage / 'datasets' / 'charging-log'),
        storage=storage,
        seconds=seconds,
    )
    print(f'  run {name}: exit {result.code}, {len(result.items)} items, {seconds:.1f} s', flush=True)
    sweep_outputs(result, name)
    return result


def sweep_outputs(run: RunResult, name: str) -> None:
    """Open every stored output of a run with Pillow and compare it with its dataset item."""
    formats = {'webp': 'WEBP', 'jpeg': 'JPEG', 'png': 'PNG', 'avif': 'AVIF'}
    modes = {'webp': {'RGB', 'RGBA'}, 'avif': {'RGB', 'RGBA'}, 'jpeg': {'RGB', 'L', 'CMYK'},
             'png': {'RGB', 'RGBA', 'L', 'LA'}}
    ok_items = [item for item in run.items if item.get('status') == 'ok']
    problems = []
    for item in ok_items:
        try:
            image = run.output_image(item)
        except Exception as exc:  # noqa: BLE001
            problems.append(f'{item.get("key")}: {exc}')
            continue
        fmt = item['output_format']
        if image.format != formats.get(fmt) or image.mode not in modes.get(fmt, set()) or (
            image.size != (item['output_width'], item['output_height'])
        ):
            problems.append(f'{item["key"]}: {image.format} {image.mode} {image.size}')
    if ok_items:
        check(f'{name}: all {len(ok_items)} stored outputs open with Pillow and match their items', not problems, problems[:3])


def check_ok_item(run: RunResult, label: str, item: dict[str, Any], *, fmt: str, mode: str,
                  size: tuple[int, int], input_size: tuple[int, int] | None = None,
                  input_format: str | None = None, input_bytes: int | None = None) -> Image.Image | None:
    """Common checks for a successful item; returns the decoded output image."""
    if not check(f'{label}: status ok', item.get('status') == 'ok', item.get('error') or 'item missing'):
        return None
    content_types = {'WEBP': 'image/webp', 'JPEG': 'image/jpeg', 'PNG': 'image/png', 'AVIF': 'image/avif'}
    record = run.kvs / item['key']
    if not check(f'{label}: output record exists', record.is_file(), record):
        return None
    data = record.read_bytes()
    image = run.output_image(item)
    check(f'{label}: output format {fmt}', image.format == fmt, image.format)
    check(f'{label}: output mode {mode}', image.mode == mode, image.mode)
    check(f'{label}: output size {size}', image.size == size, image.size)
    check(f'{label}: item output size', (item['output_width'], item['output_height']) == size, item)
    check(f'{label}: item output_format', item['output_format'] == fmt.lower(), item['output_format'])
    check(f'{label}: item output_bytes', item['output_bytes'] == len(data), (item['output_bytes'], len(data)))
    check(f'{label}: item error is null', item['error'] is None, item['error'])
    expected_saved = round((1 - len(data) / item['input_bytes']) * 100, 2)
    check(f'{label}: saved_percent', abs(item['saved_percent'] - expected_saved) < 0.011, item['saved_percent'])
    metadata = json.loads((run.kvs / f'{item["key"]}.__metadata__.json').read_text())
    check(f'{label}: content type', metadata.get('content_type') == content_types[fmt], metadata)
    url_path = Path(unquote(urlsplit(item['output_url']).path))
    check(f'{label}: output_url points to the record', url_path == record.resolve(), item['output_url'])
    if input_size is not None:
        check(f'{label}: item input size', (item['input_width'], item['input_height']) == input_size, item)
    if input_format is not None:
        check(f'{label}: item input_format', item['input_format'] == input_format, item['input_format'])
    if input_bytes is not None:
        check(f'{label}: item input_bytes', item['input_bytes'] == input_bytes, item['input_bytes'])
    return image


def check_error_item(label: str, item: dict[str, Any], pattern: str) -> None:
    if not check(f'{label}: status error', item.get('status') == 'error', item or 'item missing'):
        return
    check(f'{label}: error message matches /{pattern}/', re.search(pattern, item['error'] or '', re.I), item['error'])
    empty = [name for name in ITEM_FIELDS if name not in ('url', 'status', 'error', 'input_bytes') and item[name] is not None]
    check(f'{label}: no result fields on a failed item', not empty, empty)


# --------------------------------------------------------------------------- #
# Checks that do not need a run
# --------------------------------------------------------------------------- #


def validate_against_schema(item: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    """Tiny JSON-schema check covering what dataset_schema.json uses: type, enum, required."""
    python_types = {
        'string': str, 'integer': int, 'number': (int, float), 'boolean': bool, 'null': type(None),
    }
    problems = []
    for name in schema.get('required', []):
        if name not in item:
            problems.append(f'missing {name}')
    for name, value in item.items():
        spec = schema['properties'].get(name)
        if spec is None:
            problems.append(f'unexpected field {name}')
            continue
        allowed = spec['type'] if isinstance(spec['type'], list) else [spec['type']]
        matches = False
        for type_name in allowed:
            expected = python_types[type_name]
            if isinstance(value, bool) and type_name in ('integer', 'number'):
                continue
            if isinstance(value, expected):
                matches = True
        if not matches:
            problems.append(f'{name}={value!r} is not {allowed}')
        if 'enum' in spec and value not in spec['enum']:
            problems.append(f'{name}={value!r} not in enum')
    return problems


def input_fields_read_in_code() -> set[str]:
    """Names passed to the input helpers in src/main.py, found by parsing the source."""
    tree = ast.parse((HERE / 'src' / 'main.py').read_text())
    helpers = {'_opt', '_int_field', '_bool_field', '_choice_field'}
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in helpers:
            argument = node.args[1] if len(node.args) > 1 else None
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                names.add(argument.value)
    return names


def static_checks() -> dict[str, Any]:
    print('static checks', flush=True)
    import src.main as actor  # noqa: PLC0415

    actor_dir = HERE / '.actor'
    try:
        actor_json = json.loads((actor_dir / 'actor.json').read_text())
        check('actor.json is valid JSON', True)
    except ValueError as exc:
        check('actor.json is valid JSON', False, exc)
        actor_json = {}
    try:
        input_schema = json.loads((actor_dir / 'input_schema.json').read_text())
        check('input_schema.json is valid JSON', True)
    except ValueError as exc:
        check('input_schema.json is valid JSON', False, exc)
        input_schema = {'properties': {}}
    try:
        dataset_schema = json.loads((actor_dir / 'dataset_schema.json').read_text())
        check('dataset_schema.json is valid JSON', True)
    except ValueError as exc:
        check('dataset_schema.json is valid JSON', False, exc)
        dataset_schema = {'fields': {'properties': {}}, 'views': {}}

    check('actor.json: actorSpecification 1', actor_json.get('actorSpecification') == 1)
    check('actor.json: name is a slug', re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', actor_json.get('name', '')))
    check('actor.json: version 0.1 and buildTag latest',
          actor_json.get('version') == '0.1' and actor_json.get('buildTag') == 'latest')
    check('actor.json: title and description', actor_json.get('title') and actor_json.get('description'))
    for field in ('dockerfile', 'readme', 'input'):
        target = (actor_dir / actor_json.get(field, 'missing')).resolve()
        check(f'actor.json: {field} points to an existing file', target.is_file(), target)
    dataset_ref = actor_json.get('storages', {}).get('dataset', 'missing')
    check('actor.json: dataset schema file exists', (actor_dir / dataset_ref).resolve().is_file(), dataset_ref)

    properties = input_schema.get('properties', {})
    check('input schema: title, type object, schemaVersion 1',
          input_schema.get('title') and input_schema.get('type') == 'object' and input_schema.get('schemaVersion') == 1)
    incomplete = [
        name for name, spec in properties.items()
        if not spec.get('title') or not spec.get('description')
        or spec.get('type') not in ('string', 'array', 'object', 'boolean', 'integer')
        or (spec.get('type') in ('string', 'array') and not spec.get('editor'))
    ]
    check('input schema: every field has title, description, type (and editor where required)', not incomplete, incomplete)
    check('input schema: required fields exist', set(input_schema.get('required', [])) <= set(properties))

    read = input_fields_read_in_code()
    check('every input field read in code exists in the schema', read <= set(properties), sorted(read - set(properties)))
    check('every schema field is read in code', set(properties) <= read, sorted(set(properties) - read))
    schema_defaults = {name: spec['default'] for name, spec in properties.items() if 'default' in spec}
    check('schema defaults equal the defaults in code', schema_defaults == actor.DEFAULTS,
          {'schema': schema_defaults, 'code': actor.DEFAULTS})
    check('schema output formats equal the code', properties.get('outputFormat', {}).get('enum') == list(actor.OUTPUT_FORMATS))
    check('schema resize modes equal the code', properties.get('resizeMode', {}).get('enum') == list(actor.RESIZE_MODES))
    if 'avif' in properties.get('outputFormat', {}).get('enum', []):
        check('AVIF is offered and this Pillow build supports it', features.check('avif'))

    fields = dataset_schema.get('fields', {}).get('properties', {})
    check('dataset schema: fields match the item fields', list(fields) == ITEM_FIELDS, list(fields))
    view = next(iter(dataset_schema.get('views', {}).values()), {})
    check('dataset schema: default view is a table', view.get('display', {}).get('component') == 'table')
    check('dataset schema: view lists the item fields',
          view.get('transformation', {}).get('fields') == ITEM_FIELDS, view.get('transformation'))
    check('code: empty item has exactly the schema fields', list(actor.empty_item('x')) == ITEM_FIELDS)

    pins = {}
    for line in (HERE / 'requirements.txt').read_text().splitlines():
        line = line.split('#', 1)[0].strip()
        if line:
            package, _, version = line.partition('==')
            pins[package] = version
    check('requirements.txt: every dependency is pinned', pins and all(pins.values()), pins)
    installed = {package: importlib.metadata.version(package) for package in pins}
    check('requirements.txt: pins equal the installed (tested) versions', installed == pins, installed)
    dockerfile = (HERE / 'Dockerfile').read_text()
    check('Dockerfile: Apify Python base image and `python -m src`',
          re.search(r'^FROM apify/actor-python:', dockerfile, re.M) and '"python", "-m", "src"' in dockerfile)

    # Resize geometry.
    plan = actor.plan_resize
    cases = [
        (('none', None, None, True), (2000, 1000), ((2000, 1000), None)),
        (('fit', 800, 800, True), (2000, 1000), ((800, 400), None)),
        (('fit', 500, None, True), (2000, 1000), ((500, 250), None)),
        (('fit', None, 100, True), (2000, 1000), ((200, 100), None)),
        (('fit', 100, 100, True), (200, 300), ((67, 100), None)),
        (('fit', 800, 600, True), (40, 30), ((40, 30), None)),
        (('fit', 80, 80, False), (40, 30), ((80, 60), None)),
        (('exact', 300, 200, True), (2000, 1000), ((300, 200), None)),
        (('exact', 300, 200, True), (40, 30), ((40, 30), None)),
        (('exact', 300, 200, False), (40, 30), ((300, 200), None)),
        (('cover', 400, 400, True), (2000, 1000), ((400, 400), (500.0, 0.0, 1500.0, 1000.0))),
        (('cover', 400, 400, True), (40, 30), ((30, 30), (5, 0, 35, 30))),
        (('cover', 400, 400, False), (40, 30), ((400, 400), (5.0, 0.0, 35.0, 30.0))),
        (('cover', 100, 50, True), (100, 50), ((100, 50), (0, 0, 100, 50))),
    ]
    for (mode, width, height, never_upscale), source, expected in cases:
        got = plan(source[0], source[1], mode, width, height, never_upscale)
        same_box = (got[1] is None) == (expected[1] is None) and (
            got[1] is None or all(abs(a - b) < 1e-6 for a, b in zip(got[1], expected[1]))
        )
        check(f'plan_resize {mode} {width}x{height} never_upscale={never_upscale} from {source}',
              got[0] == expected[0] and same_box, got)

    # Output keys.
    used: set[str] = set()
    key = actor.make_key('{index}-{name}.{ext}', index=3, url='http://h/a%20b/My Photo(1).JPG?x=1',
                         output_format='jpeg', width=10, height=20, used=used)
    check('make_key: default pattern', key == '0003-My-Photo-1.jpg', key)
    key2 = actor.make_key('{name}.{ext}', index=4, url='http://h/x.png', output_format='webp', width=1, height=1, used=used)
    key3 = actor.make_key('{name}.{ext}', index=5, url='http://h/x.png', output_format='webp', width=1, height=1, used=used)
    check('make_key: duplicate names get a suffix', key2 == 'x.webp' and key3 == 'x-5.webp', (key2, key3))
    key4 = actor.make_key('{name}', index=6, url='http://h/INPUT.png', output_format='png', width=1, height=1, used=used)
    check('make_key: reserved names are prefixed', key4 == 'img-INPUT', key4)
    key5 = actor.make_key('é/{hash}_{width}x{height}.{format}', index=7, url='http://h/x.png',
                          output_format='avif', width=7, height=9, used=used)
    check('make_key: invalid characters replaced', re.fullmatch(r'[0-9a-f]{10}_7x9\.avif', key5), key5)
    key6 = actor.make_key('{name}-' + 'z' * 140 + '.{ext}', index=8, url='http://h/' + 'y' * 300 + '.png',
                          output_format='png', width=1, height=1, used=used)
    check('make_key: long keys are cut to 200 characters and keep the extension',
          len(key6) <= 200 and key6.endswith('.png'), (len(key6), key6[-12:]))

    # Input validation.
    good = {'imageUrls': ['http://h/a.png']}
    settings = actor.parse_input(good)
    check('parse_input: defaults applied',
          (settings.output_format, settings.quality, settings.resize_mode, settings.never_upscale,
           settings.strip_metadata, settings.keep_icc_profile, settings.background_rgb, settings.max_input_bytes,
           settings.max_pixels, settings.timeout_secs, settings.max_concurrency)
          == ('webp', 82, 'none', True, True, True, (255, 255, 255), 25 * 1024 * 1024, 60_000_000, 30, 8), settings)
    bad_inputs = {
        'missing urls': {},
        'urls not a list': {'imageUrls': 'http://h/a.png'},
        'empty urls': {'imageUrls': []},
        'unknown format': {**good, 'outputFormat': 'bmp'},
        'quality 0': {**good, 'quality': 0},
        'quality 101': {**good, 'quality': 101},
        'quality as text': {**good, 'quality': '80'},
        'quality as bool': {**good, 'quality': True},
        'unknown resize mode': {**good, 'resizeMode': 'stretch'},
        'fit without size': {**good, 'resizeMode': 'fit'},
        'exact without height': {**good, 'resizeMode': 'exact', 'width': 10},
        'cover without width': {**good, 'resizeMode': 'cover', 'height': 10},
        'zero width': {**good, 'resizeMode': 'fit', 'width': 0},
        'webp side too long': {**good, 'resizeMode': 'fit', 'width': 20000},
        'bad colour': {**good, 'backgroundColor': 'not-a-colour'},
        'bool as text': {**good, 'neverUpscale': 'yes'},
        'unknown placeholder': {**good, 'outputKeyPattern': '{nope}.{ext}'},
        'unmatched brace': {**good, 'outputKeyPattern': '{index.{ext}'},
        'empty pattern': {**good, 'outputKeyPattern': '  '},
        'concurrency 0': {**good, 'maxConcurrency': 0},
        'not an object': ['http://h/a.png'],
    }
    for label, raw in bad_inputs.items():
        try:
            actor.parse_input(raw)
            check(f'parse_input rejects: {label}', False, 'accepted')
        except actor.InputError as exc:
            check(f'parse_input rejects: {label}', len(str(exc)) > 10, exc)
    check('parse_input: colour names and hex', actor.parse_input({**good, 'backgroundColor': 'navy'}).background_rgb == (0, 0, 128)
          and actor.parse_input({**good, 'backgroundColor': '#0f0'}).background_rgb == (0, 255, 0))
    check('parse_input: null means default', actor.parse_input({**good, 'quality': None, 'width': None}).quality == 82)
    url_cases = {
        'http://h/a.png': None, ' https://h/a.png ': None, 'ftp://h/a.png': 'only http', 'file:///etc/passwd': 'only http',
        'data:image/png;base64,AAAA': 'only http', 'h/a.png': 'only http', 'http:///a.png': 'no host', '': 'Empty',
    }
    for url, expected in url_cases.items():
        _, problem = actor.normalize_url(url)
        check(f'normalize_url {url!r}', (problem is None) if expected is None else (problem and expected in problem), problem)
    check('normalize_url: {"url": ...} objects and non-text entries',
          actor.normalize_url({'url': 'http://h/a.png'}) == ('http://h/a.png', None)
          and actor.normalize_url(12345)[1] is not None)

    return {'dataset_fields': dataset_schema.get('fields', {})}


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #


def main_run_checks(run: RunResult, label: str, base: str, files: dict[str, bytes], ok_urls: list[str],
                    error_urls: dict[str, str], all_urls: list[Any], dataset_fields: dict[str, Any],
                    *, pay_per_event: bool) -> None:
    check(f'{label}: exit code 0', run.code == 0, run.log[-1500:])
    check(f'{label}: one dataset item per input item', len(run.items) == len(all_urls), (len(run.items), len(all_urls)))
    check(f'{label}: every item has exactly the documented fields',
          all(list(item) == ITEM_FIELDS for item in run.items))
    problems = [p for item in run.items for p in validate_against_schema(item, dataset_fields)]
    check(f'{label}: every item is valid against dataset_schema.json', not problems, problems[:5])
    grouped = run.by_url()
    check(f'{label}: every input URL appears in the dataset', set(grouped) == {str(u) for u in all_urls},
          set(grouped) ^ {str(u) for u in all_urls})

    for url, pattern in error_urls.items():
        check_error_item(f'{label} {url.replace(base, "")}', run.one(url), pattern)

    def ok(name: str, **expected: Any) -> tuple[dict[str, Any], Image.Image | None]:
        item = run.one(f'{base}/{name}')
        fixture = name.split('?')[0]
        image = check_ok_item(run, f'{label} {name}', item, fmt='WEBP',
                              input_bytes=len(files[fixture]) if fixture in files else None, **expected)
        return item, image

    item, image = ok('transparent.png', mode='RGBA', size=(64, 48), input_size=(64, 48), input_format='png')
    if image:
        check(f'{label} transparent.png: transparency kept', image.getpixel((5, 5))[3] == 0 and image.getpixel((60, 5))[3] == 255)
        check(f'{label} transparent.png: opaque part is red', near(image.getpixel((60, 5)), (255, 0, 0)), image.getpixel((60, 5)))
        check(f'{label} transparent.png: key from the default pattern', item['key'] == '0001-transparent.webp', item['key'])
    item, image = ok('palette.png', mode='RGBA', size=(32, 32), input_format='png')
    if image:
        check(f'{label} palette.png: palette transparency kept', image.getpixel((2, 2))[3] == 0 and image.getpixel((30, 2))[3] == 255)
        check(f'{label} palette.png: colour kept', near(image.getpixel((30, 2)), (0, 0, 255)), image.getpixel((30, 2)))
    item, image = ok('exif6.jpg', mode='RGB', size=(200, 300), input_size=(300, 200), input_format='jpeg')
    if image:
        check(f'{label} exif6.jpg: upright (red block is top right)',
              near(image.getpixel((180, 20)), (255, 0, 0), 40) and near(image.getpixel((20, 20)), (0, 0, 255), 40)
              and near(image.getpixel((180, 280)), (0, 0, 255), 40),
              [image.getpixel(p) for p in ((180, 20), (20, 20), (180, 280))])
        data = run.output_bytes(item)
        check(f'{label} exif6.jpg: metadata stripped',
              len(image.getexif()) == 0 and b'SELFTEST' not in data and not image.info.get('xmp'),
              dict(image.getexif()))
        check(f'{label} exif6.jpg: animated_input false', item['animated_input'] is False)
    item, image = ok('cmyk.jpg', mode='RGB', size=(90, 30), input_format='jpeg')
    if image:
        pixels = [image.getpixel((x, 15)) for x in (15, 45, 75)]
        check(f'{label} cmyk.jpg: white, cyan, black patches', near(pixels[0], (255, 255, 255), 30)
              and near(pixels[1], (0, 255, 255), 40) and near(pixels[2], (0, 0, 0), 30), pixels)
        check(f'{label} cmyk.jpg: no CMYK profile attached to RGB output', not image.info.get('icc_profile'))
    item, image = ok('cmyk_icc.jpg', mode='RGB', size=(90, 30), input_format='jpeg')
    if image:
        white, cyan, black = (image.getpixel((x, 15)) for x in (15, 45, 75))
        check(f'{label} cmyk_icc.jpg: colour-managed conversion',
              min(white) > 225 and cyan[0] < 110 and cyan[2] > 170 and 100 < cyan[1] < 225 and max(black) < 90,
              (white, cyan, black))
        profile = image.info.get('icc_profile')
        description = ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(profile))) if profile else ''
        check(f'{label} cmyk_icc.jpg: output carries an sRGB profile', 'sRGB' in description, description)
    item, image = ok('tiny.png?first', mode='RGB', size=(40, 30), input_format='png')
    if image:
        check(f'{label} tiny.png: colour kept', near(image.getpixel((20, 15)), (10, 200, 30)), image.getpixel((20, 15)))
    item, image = ok('anim.gif', mode='RGB', size=(60, 40), input_format='gif')
    if image:
        check(f'{label} anim.gif: first frame (red) converted', near(image.getpixel((30, 20)), (255, 0, 0)), image.getpixel((30, 20)))
        check(f'{label} anim.gif: animated_input true', item['animated_input'] is True, item['animated_input'])
        check(f'{label} anim.gif: output is a single frame', getattr(image, 'n_frames', 1) == 1)
    item, image = ok('anim.webp', mode='RGB', size=(60, 40), input_format='webp')
    if image:
        check(f'{label} anim.webp: first frame (yellow) converted', near(image.getpixel((30, 20)), (255, 255, 0)), image.getpixel((30, 20)))
        check(f'{label} anim.webp: animated_input true', item['animated_input'] is True, item['animated_input'])
    item, image = ok('gray16.png', mode='RGB', size=(16, 16), input_format='png')
    if image:
        check(f'{label} gray16.png: 16-bit grey scaled, not clipped', near(image.getpixel((8, 8)), (128, 128, 128), 6), image.getpixel((8, 8)))
    item, image = ok('icc.png', mode='RGB', size=(20, 20), input_format='png')
    if image:
        check(f'{label} icc.png: ICC profile kept', bool(image.info.get('icc_profile')))
    item, image = ok('large.jpg', mode='RGB', size=(2000, 1000), input_size=(2000, 1000), input_format='jpeg')
    if image:
        check(f'{label} large.jpg: output is smaller than the input', item['saved_percent'] > 0, item['saved_percent'])
    item, image = ok('redirect', mode='RGB', size=(40, 30), input_format='png')
    item, image = ok(f'flaky.png?{label}', mode='RGB', size=(40, 30))

    duplicates = grouped.get(f'{base}/tiny.png', [])
    check(f'{label}: a URL given twice gives two items', len(duplicates) == 2 and all(i['status'] == 'ok' for i in duplicates))
    for number, duplicate in enumerate(duplicates, start=1):
        check_ok_item(run, f'{label} tiny.png (copy {number})', duplicate, fmt='WEBP', mode='RGB', size=(40, 30),
                      input_size=(40, 30), input_format='png', input_bytes=len(files['tiny.png']))
    keys = [item['key'] for item in run.items if item['status'] == 'ok']
    check(f'{label}: keys are unique', len(keys) == len(set(keys)), keys)
    check(f'{label}: stored records equal the keys in the dataset', run.output_records() == sorted(keys),
          (run.output_records(), sorted(keys)))
    ok_count = sum(1 for item in run.items if item['status'] == 'ok')
    check(f'{label}: number of ok items', ok_count == len(ok_urls), (ok_count, len(ok_urls)))
    check(f'{label}: progress is logged', re.search(r'Processed 10/\d+ images', run.log) and 'Finished:' in run.log)
    if pay_per_event:
        check(f'{label}: charged `result` events equal the ok items', run.result_charges() == ok_count,
              (run.result_charges(), ok_count))
        names = {entry['event_name'] for entry in run.charges}
        check(f'{label}: only `result` is charged by the code', names <= {'result', 'apify-default-dataset-item'}, names)
        check(f'{label}: log says pay-per-event on', 'pay-per-event on' in run.log)
    else:
        check(f'{label}: nothing is charged without pay-per-event', not run.charges and 'pay-per-event off' in run.log,
              run.charges[:2])


def run_all(work: Path, server: FixtureServer, files: dict[str, bytes], dataset_fields: dict[str, Any]) -> None:
    base = server.base
    quick = {'timeoutSecs': 2, 'maxRetries': 1, 'maxInputSizeMb': 1}

    def url(name: str) -> str:
        return f'{base}/{name}'

    # --- Main run: default settings (WebP), every kind of good and bad input --------------------
    for label, pay_per_event in (('ppe', True), ('plain', False)):
        ok_names = [
            'transparent.png', 'palette.png', 'exif6.jpg', 'cmyk.jpg', 'cmyk_icc.jpg', 'tiny.png?first', 'anim.gif',
            'anim.webp', 'gray16.png', 'icc.png', 'large.jpg', 'redirect', f'flaky.png?{label}', 'tiny.png', 'tiny.png',
        ]
        error_urls: dict[Any, str] = {
            url('corrupt.jpg'): r'corrupt or truncated',
            url('corrupt.png'): r'corrupt or truncated|could not read',
            url('notimage.jpg'): r'not a supported image',
            url('bomb.png'): r'too large.*63\.0 megapixels.*limit is 60',
            url('bomb_header.png'): r'too large.*900\.0 megapixels',
            url('missing.png'): r'HTTP 404',
            url(f'slow.png?{label}'): r'timed out after 2 s \(2 attempts\)',
            url('oversize.bin'): r'too large.*limit is 1 MB',
            url('oversize-chunked.bin'): r'too large.*more than 1 MB',
            url('empty.png'): r'empty response',
            url('loop'): r'too many redirects',
            url('redirect-ftp'): r'unsupported or malformed url',
            'ftp://127.0.0.1/tiny.png': r'only http',
            'not a url': r'only http',
        }
        ok_urls = [url(name) for name in ok_names]
        all_urls: list[Any] = ok_urls[:1] + list(error_urls)[:5] + ok_urls[1:] + list(error_urls)[5:] + [12345]
        print(f'main run ({label})', flush=True)
        run = run_actor(work, f'main-{label}', {'imageUrls': all_urls, 'maxConcurrency': 6, **quick},
                        pay_per_event=pay_per_event)
        error_patterns = {str(key): value for key, value in error_urls.items()}
        error_patterns['12345'] = r'not a url'
        main_run_checks(run, label, base, files, ok_urls, error_patterns, all_urls, dataset_fields,
                        pay_per_event=pay_per_event)
        check(f'{label}: 404 is not retried', server.hits['/missing.png'] == (1 if label == 'ppe' else 2), server.hits['/missing.png'])
        check(f'{label}: slow response is tried maxRetries + 1 times', server.hits[f'/slow.png?{label}'] == 2)
        check(f'{label}: HTTP 503 is retried and then succeeds', server.hits[f'/flaky.png?{label}'] == 2)
        check(f'{label}: oversize download is stopped early', run.seconds < 60, run.seconds)

    # --- JPEG: background colour, CMYK kept, profile dropped on request --------------------------
    print('jpeg run', flush=True)
    names = ['transparent.png', 'palette.png', 'cmyk.jpg', 'exif6.jpg', 'icc.png', 'anim.gif', 'gray.png']
    run = run_actor(work, 'jpeg', {
        'imageUrls': [url(n) for n in names], 'outputFormat': 'jpeg', 'quality': 92, 'backgroundColor': '#00FF00',
        'keepIccProfile': False, **quick,
    }, pay_per_event=True)
    check('jpeg: exit code 0 and all ok', run.code == 0 and len(run.items) == len(names), run.log[-1500:])
    check('jpeg: charged `result` events equal the ok items', run.result_charges() == len(names), run.result_charges())
    image = check_ok_item(run, 'jpeg transparent.png', run.one(url('transparent.png')), fmt='JPEG', mode='RGB', size=(64, 48))
    if image:
        check('jpeg transparent.png: transparent area filled with the background colour',
              near(image.getpixel((5, 5)), (0, 255, 0), 12) and near(image.getpixel((10, 40)), (0, 255, 0), 12),
              image.getpixel((5, 5)))
        check('jpeg transparent.png: opaque area unchanged', near(image.getpixel((58, 5)), (255, 0, 0), 12), image.getpixel((58, 5)))
        check('jpeg transparent.png: key ends with .jpg', run.one(url('transparent.png'))['key'] == '0001-transparent.jpg')
    image = check_ok_item(run, 'jpeg palette.png', run.one(url('palette.png')), fmt='JPEG', mode='RGB', size=(32, 32))
    if image:
        check('jpeg palette.png: palette transparency filled with the background colour',
              near(image.getpixel((3, 3)), (0, 255, 0), 12) and near(image.getpixel((28, 3)), (0, 0, 255), 12),
              (image.getpixel((3, 3)), image.getpixel((28, 3))))
    image = check_ok_item(run, 'jpeg cmyk.jpg', run.one(url('cmyk.jpg')), fmt='JPEG', mode='CMYK', size=(90, 30))
    if image:
        check('jpeg cmyk.jpg: CMYK values kept', near(image.getpixel((45, 15)), (255, 0, 0, 0), 30), image.getpixel((45, 15)))
    image = check_ok_item(run, 'jpeg exif6.jpg', run.one(url('exif6.jpg')), fmt='JPEG', mode='RGB', size=(200, 300),
                          input_size=(300, 200))
    if image:
        check('jpeg exif6.jpg: upright', near(image.getpixel((180, 20)), (255, 0, 0), 40) and near(image.getpixel((20, 20)), (0, 0, 255), 40))
        data = run.output_bytes(run.one(url('exif6.jpg')))
        check('jpeg exif6.jpg: EXIF and comment stripped', len(image.getexif()) == 0 and b'SELFTEST' not in data)
    image = check_ok_item(run, 'jpeg icc.png', run.one(url('icc.png')), fmt='JPEG', mode='RGB', size=(20, 20))
    if image:
        check('jpeg icc.png: profile dropped when keepIccProfile is off', not image.info.get('icc_profile'))
    image = check_ok_item(run, 'jpeg anim.gif', run.one(url('anim.gif')), fmt='JPEG', mode='RGB', size=(60, 40))
    if image:
        check('jpeg anim.gif: first frame and flag', near(image.getpixel((30, 20)), (255, 0, 0), 12)
              and run.one(url('anim.gif'))['animated_input'] is True)
    image = check_ok_item(run, 'jpeg gray.png', run.one(url('gray.png')), fmt='JPEG', mode='L', size=(20, 20))
    if image:
        check('jpeg gray.png: grey value kept', near(image.getpixel((10, 10)), (77,), 4), image.getpixel((10, 10)))

    # --- Resize modes (PNG output so pixels can be compared exactly) -----------------------------
    resize_names = ['large.png', 'large.jpg', 'tiny.png', 'exif_big.jpg']
    resize_input = {'imageUrls': [url(n) for n in resize_names], 'outputFormat': 'png', 'maxInputSizeMb': 5}

    def resize_run(name: str, settings: dict[str, Any], expected: dict[str, tuple[int, int]]) -> dict[str, Image.Image]:
        print(f'resize run ({name})', flush=True)
        run = run_actor(work, f'resize-{name}', {**resize_input, **settings}, pay_per_event=True)
        check(f'{name}: exit code 0', run.code == 0, run.log[-1500:])
        check(f'{name}: charged `result` events equal the ok items', run.result_charges() == len(expected), run.result_charges())
        images = {}
        for fixture, size in expected.items():
            input_size = Image.open(io.BytesIO(files[fixture])).size
            image = check_ok_item(run, f'{name} {fixture}', run.one(url(fixture)), fmt='PNG', mode='RGB', size=size,
                                  input_size=input_size)
            if image:
                images[fixture] = image
        return images

    images = resize_run('fit', {'resizeMode': 'fit', 'width': 400, 'height': 400},
                        {'large.png': (400, 200), 'large.jpg': (400, 200), 'tiny.png': (40, 30), 'exif_big.jpg': (267, 400)})
    for fixture in ('large.png', 'large.jpg'):
        if fixture in images:
            pixels = [images[fixture].getpixel((x, 100)) for x in (40, 200, 360)]
            check(f'fit {fixture}: whole image kept (red, green, blue bands)', near(pixels[0], (255, 0, 0), 20)
                  and near(pixels[1], (0, 255, 0), 20) and near(pixels[2], (0, 0, 255), 20), pixels)
    if 'exif_big.jpg' in images:
        pixels = [images['exif_big.jpg'].getpixel(p) for p in ((250, 20), (20, 20), (250, 380))]
        check('fit exif_big.jpg: upright after downscaling', near(pixels[0], (255, 0, 0), 40)
              and near(pixels[1], (0, 0, 255), 40) and near(pixels[2], (0, 0, 255), 40), pixels)
    if 'tiny.png' in images:
        check('fit tiny.png: not upscaled, pixels untouched', images['tiny.png'].getpixel((20, 15)) == (10, 200, 30))

    images = resize_run('fit-width-upscale', {'resizeMode': 'fit', 'width': 500, 'neverUpscale': False},
                        {'large.png': (500, 250), 'large.jpg': (500, 250), 'tiny.png': (500, 375), 'exif_big.jpg': (500, 750)})
    if 'tiny.png' in images:
        check('fit-width-upscale tiny.png: upscaled when allowed', near(images['tiny.png'].getpixel((250, 180)), (10, 200, 30), 3))

    images = resize_run('exact', {'resizeMode': 'exact', 'width': 300, 'height': 200},
                        {'large.png': (300, 200), 'large.jpg': (300, 200), 'tiny.png': (40, 30), 'exif_big.jpg': (300, 200)})
    if 'large.png' in images:
        pixels = [images['large.png'].getpixel((x, 100)) for x in (30, 150, 270)]
        check('exact large.png: whole image squeezed (bands still there)', near(pixels[0], (255, 0, 0), 20)
              and near(pixels[1], (0, 255, 0), 20) and near(pixels[2], (0, 0, 255), 20), pixels)

    images = resize_run('cover', {'resizeMode': 'cover', 'width': 400, 'height': 400},
                        {'large.png': (400, 400), 'large.jpg': (400, 400), 'tiny.png': (30, 30), 'exif_big.jpg': (400, 400)})
    for fixture in ('large.png', 'large.jpg'):
        if fixture in images:
            # Source columns 500..1500 are kept: red until 667, green until 1333, then blue.
            pixels = [images[fixture].getpixel((x, 200)) for x in (20, 55, 80, 200, 320, 345, 380)]
            expected = [(255, 0, 0)] * 2 + [(0, 255, 0)] * 3 + [(0, 0, 255)] * 2
            check(f'cover {fixture}: centre crop', all(near(p, e, 25) for p, e in zip(pixels, expected)), pixels)
    if 'exif_big.jpg' in images:
        pixels = [images['exif_big.jpg'].getpixel(p) for p in ((350, 50), (50, 50), (350, 300))]
        check('cover exif_big.jpg: cropped from the upright image', near(pixels[0], (255, 0, 0), 40)
              and near(pixels[1], (0, 0, 255), 40) and near(pixels[2], (0, 0, 255), 40), pixels)

    # --- AVIF and a custom key pattern ------------------------------------------------------------
    if features.check('avif'):
        print('avif run', flush=True)
        names = ['transparent.png', 'exif6.jpg', 'cmyk_icc.jpg']
        run = run_actor(work, 'avif', {
            'imageUrls': [url(n) for n in names], 'outputFormat': 'avif', 'quality': 70,
            'outputKeyPattern': 'out/{hash}_{width}x{height}.{format}', **quick,
        }, pay_per_event=True)
        check('avif: exit code 0', run.code == 0, run.log[-1500:])
        check('avif: charged `result` events equal the ok items', run.result_charges() == len(names), run.result_charges())
        image = check_ok_item(run, 'avif transparent.png', run.one(url('transparent.png')), fmt='AVIF', mode='RGBA', size=(64, 48))
        if image:
            check('avif transparent.png: transparency kept', image.getpixel((5, 5))[3] == 0 and image.getpixel((60, 5))[3] == 255)
        image = check_ok_item(run, 'avif exif6.jpg', run.one(url('exif6.jpg')), fmt='AVIF', mode='RGB', size=(200, 300))
        if image:
            check('avif exif6.jpg: upright', near(image.getpixel((180, 20)), (255, 0, 0), 40) and near(image.getpixel((20, 20)), (0, 0, 255), 40))
            check('avif exif6.jpg: key follows the custom pattern',
                  re.fullmatch(r'out-[0-9a-f]{10}_200x300\.avif', run.one(url('exif6.jpg'))['key']), run.one(url('exif6.jpg'))['key'])
            check('avif exif6.jpg: metadata stripped', len(image.getexif()) == 0
                  and b'SELFTEST' not in run.output_bytes(run.one(url('exif6.jpg'))))
        check_ok_item(run, 'avif cmyk_icc.jpg', run.one(url('cmyk_icc.jpg')), fmt='AVIF', mode='RGB', size=(90, 30))

    # --- Metadata kept on request ------------------------------------------------------------------
    keep_formats = ['jpeg', 'webp', 'png'] + (['avif'] if features.check('avif') else [])
    for fmt in keep_formats:
        print(f'keep-metadata run ({fmt})', flush=True)
        names = ['exif6.jpg', 'transparent.png', 'icc.png', 'gray_rgbicc.png']
        run = run_actor(work, f'keep-{fmt}', {
            'imageUrls': [url(n) for n in names], 'outputFormat': fmt, 'stripMetadata': False, **quick,
        }, pay_per_event=True)
        check(f'keep-{fmt}: exit code 0', run.code == 0, run.log[-1500:])
        image = check_ok_item(run, f'keep-{fmt} exif6.jpg', run.one(url('exif6.jpg')), fmt=fmt.upper(), mode='RGB', size=(200, 300))
        if image:
            exif = image.getexif()
            check(f'keep-{fmt} exif6.jpg: EXIF kept', exif.get(0x010F) == 'SELFTESTCAM' and exif.get(0x0110) == 'SELFTESTMODEL', dict(exif))
            check(f'keep-{fmt} exif6.jpg: orientation tag reset so viewers do not rotate again', exif.get(0x0112, 1) == 1, exif.get(0x0112))
            check(f'keep-{fmt} exif6.jpg: pixels upright', near(image.getpixel((180, 20)), (255, 0, 0), 40) and near(image.getpixel((20, 20)), (0, 0, 255), 40))
            has_xmp = b'SELFTESTXMP' in run.output_bytes(run.one(url('exif6.jpg')))
            # XMP is written for JPEG, WebP and AVIF; Pillow's PNG writer has no XMP option.
            check(f'keep-{fmt} exif6.jpg: XMP {"dropped (PNG)" if fmt == "png" else "kept"}', has_xmp == (fmt != 'png'))
        image = check_ok_item(run, f'keep-{fmt} icc.png', run.one(url('icc.png')), fmt=fmt.upper(), mode='RGB', size=(20, 20))
        if image:
            check(f'keep-{fmt} icc.png: ICC profile kept', bool(image.info.get('icc_profile')))
        grey_mode = 'L' if fmt in ('jpeg', 'png') else 'RGB'
        image = check_ok_item(run, f'keep-{fmt} gray_rgbicc.png', run.one(url('gray_rgbicc.png')), fmt=fmt.upper(),
                              mode=grey_mode, size=(20, 20))
        if image:
            check(f'keep-{fmt} gray_rgbicc.png: profile written only if it fits the output colour space',
                  bool(image.info.get('icc_profile')) == (grey_mode == 'RGB'), image.mode)
        if fmt == 'jpeg':
            image = check_ok_item(run, 'keep-jpeg transparent.png', run.one(url('transparent.png')), fmt='JPEG', mode='RGB', size=(64, 48))
            if image:
                check('keep-jpeg transparent.png: default background is white', near(image.getpixel((5, 5)), (255, 255, 255), 12), image.getpixel((5, 5)))

    # --- Not enough memory for an image: one clear error, the rest of the run goes on ---------------
    # 128 MB leaves a 32 MB conversion budget; the 2-megapixel fixture needs about 36 MB by the estimate.
    print('low memory run', flush=True)
    run = run_actor(work, 'low-memory', {'imageUrls': [url('large.png'), url('tiny.png')], **quick},
                    pay_per_event=True, extra_env={'ACTOR_MEMORY_MBYTES': '128'})
    check('low memory: exit code 0', run.code == 0, run.log[-1500:])
    check_error_item('low memory large.png', run.one(url('large.png')), r'not enough memory.*needs about \d+ MB')
    check_ok_item(run, 'low memory tiny.png', run.one(url('tiny.png')), fmt='WEBP', mode='RGB', size=(40, 30))
    check('low memory: only the converted image is charged', run.result_charges() == 1, run.result_charges())

    # --- Invalid input: the run fails before doing any work ---------------------------------------
    print('invalid input runs', flush=True)
    invalid = {
        'empty-list': {'imageUrls': []},
        'cover-without-height': {'imageUrls': [url('tiny.png')], 'resizeMode': 'cover', 'width': 100},
        'bad-pattern': {'imageUrls': [url('tiny.png')], 'outputKeyPattern': '{nope}.{ext}'},
        'bad-quality': {'imageUrls': [url('tiny.png')], 'quality': 0},
    }
    for name, actor_input in invalid.items():
        run = run_actor(work, f'invalid-{name}', actor_input, pay_per_event=True)
        check(f'invalid input ({name}): non-zero exit, no items, clear message',
              run.code != 0 and not run.items and 'Invalid input:' in run.log and not run.result_charges(), run.log[-800:])

    # --- Total failure: every item is reported, the run exits non-zero ----------------------------
    print('total failure run', flush=True)
    run = run_actor(work, 'total-failure', {'imageUrls': [url('missing.png'), url('notimage.jpg')], **quick}, pay_per_event=True)
    check('total failure: non-zero exit', run.code != 0, run.code)
    check('total failure: still one error item per input, nothing charged',
          len(run.items) == 2 and all(i['status'] == 'error' for i in run.items) and run.result_charges() == 0, run.items)

    # --- Charge limit: stop cleanly -----------------------------------------------------------------
    # In local test mode every event costs $1: one ok item = `result` + the default dataset item = $2.
    print('charge limit runs', flush=True)
    urls = [url(f'tiny.png?limit-a-{n}') for n in range(6)]
    run = run_actor(work, 'limit-serial', {'imageUrls': urls, 'maxConcurrency': 1, **quick}, pay_per_event=True,
                    extra_env={'ACTOR_MAX_TOTAL_CHARGE_USD': '4'})
    fetched = sum(server.hits[f'/tiny.png?limit-a-{n}'] for n in range(6))
    check('charge limit (serial): exit code 0', run.code == 0, run.log[-1500:])
    check('charge limit (serial): 2 items, 2 `result` charges', len(run.items) == 2 and run.result_charges() == 2,
          (len(run.items), run.result_charges()))
    check('charge limit (serial): stops with a log line', 'Charge limit reached' in run.log, run.log[-800:])
    check('charge limit (serial): no further downloads after the limit', fetched == 2, fetched)
    urls = [url(f'tiny.png?limit-b-{n}') for n in range(6)]
    run = run_actor(work, 'limit-parallel', {'imageUrls': urls, 'maxConcurrency': 6, **quick}, pay_per_event=True,
                    extra_env={'ACTOR_MAX_TOTAL_CHARGE_USD': '4'})
    check('charge limit (parallel): exit code 0', run.code == 0, run.log[-1500:])
    check('charge limit (parallel): 2 items, 2 `result` charges', len(run.items) == 2 and run.result_charges() == 2,
          (len(run.items), run.result_charges()))
    check('charge limit (parallel): no unbilled files are left in the store',
          run.output_records() == sorted(i['key'] for i in run.items), run.output_records())
    check('charge limit (parallel): stops with a log line', 'Charge limit reached' in run.log, run.log[-800:])


def resume_checks(work: Path, server: FixtureServer) -> None:
    """A run that is restarted on the same storage must not process, push or charge anything twice."""
    print('resume runs', flush=True)
    base = server.base
    quick = {'timeoutSecs': 2, 'maxRetries': 0}
    urls = [f'{base}/tiny.png?resume-{n}' for n in range(5)] + [f'{base}/missing.png?resume']
    actor_input = {'imageUrls': urls, 'maxConcurrency': 1, **quick}

    # First part stops at the charge limit after two results ($2 per ok item in local test mode).
    first = run_actor(work, 'resume', actor_input, pay_per_event=True, extra_env={'ACTOR_MAX_TOTAL_CHARGE_USD': '4'})
    check('resume: first part delivers 2 items and stops at the limit',
          first.code == 0 and len(first.items) == 2 and 'Charge limit reached' in first.log, first.log[-800:])
    state_file = first.kvs / 'APIFY_GLOBAL_STATE'
    state = json.loads(state_file.read_text()) if state_file.is_file() else {}
    check('resume: delivered positions are persisted', sorted(state.get('delivered', {})) == ['1', '2'], state)

    # Second part: same storage, no limit. Only the four remaining entries are processed.
    second = run_actor(work, 'resume-2', actor_input, pay_per_event=True, resume=first)
    check('resume: second part exits 0 and says it resumed', second.code == 0 and 'Resuming: 2 of 6' in second.log,
          second.log[-800:])
    seen = Counter(item['url'] for item in second.items)
    check('resume: every input URL has exactly one item in the end', seen == Counter(urls), seen)
    check('resume: each URL was downloaded once', all(server.hits[u.replace(base, '')] == 1 for u in urls),
          [server.hits[u.replace(base, '')] for u in urls])
    check('resume: one `result` charge per ok item over both parts', second.result_charges() == 5, second.result_charges())
    ok_keys = sorted(item['key'] for item in second.items if item['status'] == 'ok')
    check('resume: stored records equal the keys in the dataset', second.output_records() == ok_keys, second.output_records())

    # Third part: everything is delivered already, so nothing happens.
    third = run_actor(work, 'resume-3', actor_input, pay_per_event=True, resume=first)
    check('resume: a further restart does nothing', third.code == 0 and len(third.items) == 6
          and third.result_charges() == 5 and all(server.hits[u.replace(base, '')] == 1 for u in urls),
          (third.code, len(third.items), third.result_charges()))


def main() -> int:
    started = time.monotonic()
    work = Path(tempfile.mkdtemp(prefix='image-converter-selftest-'))
    server = None
    try:
        context = static_checks()
        fixtures = work / 'fixtures'
        fixtures.mkdir()
        files = make_fixtures(fixtures)
        server = FixtureServer(files)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f'fixture server on {server.base}, {len(files)} fixtures', flush=True)
        run_all(work, server, files, context['dataset_fields'])
        resume_checks(work, server)
    except Exception as exc:  # noqa: BLE001 - a crash of the test itself is a failed check
        import traceback  # noqa: PLC0415

        traceback.print_exc()
        check('self-test ran to the end', False, exc)
    finally:
        if server is not None:
            server.shutdown()
        shutil.rmtree(work, ignore_errors=True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f'({time.monotonic() - started:.0f} s)')
    if passed == total:
        print(f'SELFTEST PASS {passed}/{total}')
        return 0
    for name, ok, detail in RESULTS:
        if not ok:
            print(f'FAILED: {name}  {detail}')
    print(f'SELFTEST FAIL {passed}/{total}')
    return 1


if __name__ == '__main__':
    sys.exit(main())
