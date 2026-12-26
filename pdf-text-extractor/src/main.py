"""PDF Text Extractor - Apify Actor entry point.

For every PDF URL in the input: download it (streamed, size-capped), extract its text in a separate worker
process, push one dataset item, and charge one `result` event when the item is a success.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from apify import Actor

from .download import DownloadError, create_client, download_pdf
from .inputs import Config, InputError, check_url, parse_input

# Name of the pay-per-event event charged once per successfully processed PDF.
EVENT_NAME = 'result'
# Apify's own event for every item written to the default dataset; the platform charges it by itself, if the
# Actor's pricing keeps it. It is only used here to ask the SDK whether an item can still be stored.
DATASET_ITEM_EVENT = 'apify-default-dataset-item'
# Text larger than this (UTF-8 bytes, counting the per-page copy too) goes to the key-value store.
INLINE_LIMIT_BYTES = 5_000_000
# A page set counts as "probably scanned" when at least this share of the extracted pages has no text layer.
SCANNED_PAGE_SHARE = 0.8
PROGRESS_EVERY = 10
# PDF parsing is CPU-bound; more parallel parsers would only add memory use on a small container.
EXTRACT_PARALLELISM = 2
# Wall-clock limit for extracting one PDF. At the soft limit the worker returns the pages it has read so far
# (the item is marked `truncated`); a worker still running after the grace period is killed.
EXTRACT_TIME_LIMIT_SECS = 300
WORKER_KILL_GRACE_SECS = 15
WORKER_PATH = Path(__file__).with_name('worker.py')
PAGE_SEPARATOR = '\n\n'


def new_item(url: str, cfg: Config) -> dict[str, Any]:
    """An output item with every field present, so that all items have the same shape."""
    item: dict[str, Any] = {
        'url': url,
        'status': 'error',
        'error': None,
        'page_count': None,
        'pages_extracted': None,
        'char_count': None,
        'is_probably_scanned': None,
        'pages_without_text': None,
        'truncated': None,
        'size_bytes': None,
        'metadata': None,
        'note': None,
        'output_format': cfg.output_format,
        cfg.output_format: None,
        'text_key': None,
        'text_url': None,
    }
    if cfg.per_page:
        item.update({'pages': None, 'pages_key': None, 'pages_url': None})
    return item


def worker_env() -> dict[str, str]:
    """Environment for the PDF worker: no platform tokens or other secrets are passed to the parser process."""
    blocked = ('APIFY_', 'ACTOR_', 'CRAWLEE_')
    secretive = ('TOKEN', 'SECRET', 'PASSWORD', 'API_KEY')
    return {
        key: value for key, value in os.environ.items()
        if not key.startswith(blocked) and not any(word in key.upper() for word in secretive)
    }


async def run_worker(
    pdf_path: Path, cfg: Config, workdir: Path, index: int, *,
    time_limit: float = EXTRACT_TIME_LIMIT_SECS, kill_grace: float = WORKER_KILL_GRACE_SECS,
    worker_path: Path = WORKER_PATH,
) -> dict[str, Any]:
    """Extract one PDF in a child process with a hard time limit. Always returns a result dict."""
    job_path = workdir / f'{index}.job.json'
    out_path = workdir / f'{index}.out.json'
    job = {
        'pdf_path': str(pdf_path),
        'out_path': str(out_path),
        'output_format': cfg.output_format,
        'page_ranges': cfg.page_ranges,
        'max_pages': cfg.max_pages,
        'include_metadata': cfg.include_metadata,
        'time_limit_secs': time_limit,
    }
    job_path.write_text(json.dumps(job), encoding='utf-8')
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(worker_path), str(job_path),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        env=worker_env(),
    )
    stderr = b''
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=time_limit + kill_grace)
    except TimeoutError:
        return {'ok': False, 'code': 'timeout',
                'error': f'Text extraction did not finish within {time_limit + kill_grace:g} s and was stopped'}
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        job_path.unlink(missing_ok=True)

    try:
        if out_path.exists():
            return json.loads(await asyncio.to_thread(out_path.read_text, encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return {'ok': False, 'code': 'internal', 'error': f'PDF parser returned an unreadable result: {exc}'}
    finally:
        out_path.unlink(missing_ok=True)

    code = process.returncode
    if code is not None and code < 0:
        return {'ok': False, 'code': 'crash',
                'error': f'PDF parser was terminated by signal {-code} (the file may be malformed '
                         'or need more memory than the run has)'}
    detail = stderr.decode('utf-8', 'replace').strip()[-300:]
    return {'ok': False, 'code': 'crash', 'error': f'PDF parser exited with code {code}' + (f': {detail}' if detail else '')}


async def build_ok_item(item: dict[str, Any], result: dict[str, Any], cfg: Config, index: int) -> None:
    """Fill a success item from the worker result; move oversized text to the key-value store."""
    key = cfg.output_format
    pages = result['pages']
    extracted = len(pages)
    textless = result['pages_without_text']
    body = PAGE_SEPARATOR.join(page['text'] for page in pages if page['text'])
    scanned = extracted > 0 and textless / extracted >= SCANNED_PAGE_SHARE

    notes: list[str] = []
    if scanned:
        notes.append(
            f'{textless} of {extracted} extracted page(s) have no text layer (they are images or outlined shapes): '
            'the PDF is probably scanned or image-only. This Actor does not do OCR, so the text is empty or '
            'nearly empty.'
        )
    elif textless:
        notes.append(
            f'{textless} of {extracted} extracted page(s) have no text layer (they are images or outlined shapes); '
            'no OCR is done, so their text is missing.'
        )
    elif not body:
        notes.append('No text was found on the extracted pages (they appear to be blank).')
    notes.extend(result['notes'])

    item.update({
        'status': 'ok',
        'page_count': result['page_count'],
        'pages_extracted': extracted,
        'char_count': len(body),
        'is_probably_scanned': scanned,
        'pages_without_text': textless,
        'truncated': bool(result['truncated']),
        'metadata': result['metadata'],
    })

    page_items = [{'page': page['page'], key: page['text']} for page in pages] if cfg.per_page else None
    body_bytes = len(body.encode('utf-8'))
    payload_bytes = body_bytes * 2 + 32 * extracted if cfg.per_page else body_bytes

    if payload_bytes <= INLINE_LIMIT_BYTES:
        item[key] = body
        if cfg.per_page:
            item['pages'] = page_items
    else:
        store = await Actor.open_key_value_store()
        extension, content_type = ('md', 'text/markdown; charset=utf-8') if key == 'markdown' else (
            'txt', 'text/plain; charset=utf-8')
        text_key = f'pdf-{index:06d}-{key}.{extension}'
        await store.set_value(text_key, body, content_type=content_type)
        item['text_key'] = text_key
        item['text_url'] = await store.get_public_url(text_key)
        where = f'record "{text_key}"'
        if cfg.per_page:
            pages_key = f'pdf-{index:06d}-pages.json'
            await store.set_value(pages_key, page_items)
            item['pages_key'] = pages_key
            item['pages_url'] = await store.get_public_url(pages_key)
            where = f'records "{text_key}" and "{pages_key}"'
        notes.append(
            f'The extracted {key} is {body_bytes / 1_000_000:.1f} MB, too large for a dataset item; it is stored '
            f'in the default key-value store, {where} (see text_key / text_url).'
        )

    item['note'] = ' '.join(notes) or None


async def process_url(index: int, raw_url: Any, cfg: Config, client: Any, workdir: Path,
                      extract_slots: asyncio.Semaphore) -> dict[str, Any]:
    """Download and extract one PDF. Never raises for a problem with the URL or the file."""
    url, problem = check_url(raw_url)
    item = new_item(url, cfg)
    if problem:
        item['error'] = problem
        return item

    pdf_path = workdir / f'{index}.pdf'
    try:
        download = await download_pdf(
            client, url, pdf_path, max_bytes=cfg.max_file_size_bytes, timeout_secs=cfg.timeout_secs, log=Actor.log,
        )
        item['size_bytes'] = download.size_bytes
        async with extract_slots:
            result = await run_worker(pdf_path, cfg, workdir, index)
        if result.get('ok'):
            await build_ok_item(item, result, cfg, index)
        else:
            item['error'] = result.get('error') or 'Text extraction failed'
            item['page_count'] = result.get('page_count')
    except DownloadError as exc:
        item['error'] = str(exc)
    except Exception as exc:  # noqa: BLE001 - one odd file must not end the whole run
        Actor.log.exception(f'Unexpected error while processing {url}')
        item.update(new_item(url, cfg))
        item['error'] = f'Unexpected error: {type(exc).__name__}: {exc}'
    finally:
        pdf_path.unlink(missing_ok=True)
    return item


async def main() -> None:
    async with Actor:
        try:
            cfg = parse_input(await Actor.get_input())
        except InputError as exc:
            Actor.log.error(f'Invalid input: {exc}')
            await Actor.fail(status_message=f'Invalid input: {exc}')
            return

        charging = Actor.get_charging_manager()
        pay_per_event = charging.get_pricing_info().is_pay_per_event
        total = len(cfg.urls)
        Actor.log.info(
            f'Processing {total} PDF URL(s): format={cfg.output_format}, perPage={cfg.per_page}, '
            f'pageRange={cfg.page_range or "all"}, maxFileSizeMb={cfg.max_file_size_bytes // (1024 * 1024)}, '
            f'maxPages={cfg.max_pages}, timeoutSecs={cfg.timeout_secs}, maxConcurrency={cfg.max_concurrency}, '
            f'payPerEvent={pay_per_event}'
        )

        # Survives a migration or resurrection of the run, so that finished URLs are not processed (and charged) twice.
        state = await Actor.use_state(default_value={'done': [], 'ok': 0, 'failed': 0})
        done: set[int] = set(state['done'])
        if done:
            Actor.log.info(f'Resuming: {len(done)} of {total} URL(s) were already processed in this run; skipping them.')

        queue: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()
        for index, raw_url in enumerate(cfg.urls, start=1):
            if index not in done:
                queue.put_nowait((index, raw_url))

        limit_reached = asyncio.Event()
        store_lock = asyncio.Lock()
        extract_slots = asyncio.Semaphore(min(EXTRACT_PARALLELISM, cfg.max_concurrency))
        started = time.monotonic()

        def budget_exhausted() -> bool:
            return pay_per_event and charging.is_event_charge_limit_reached(EVENT_NAME)

        def can_store(ok: bool) -> bool:
            """Ask the SDK whether the user's maximum charge still allows one more item of this kind."""
            if not pay_per_event:
                return True
            if ok:
                return charging.compute_push_data_limit(1, EVENT_NAME, is_default_dataset=True) > 0
            return charging.compute_push_data_limit(1, DATASET_ITEM_EVENT, is_default_dataset=False) > 0

        async def store_item(index: int, item: dict[str, Any]) -> None:
            ok = item['status'] == 'ok'
            async with store_lock:
                if not can_store(ok):
                    # Past the limit the SDK silently drops pushed items, so stop here and say so.
                    Actor.log.warning(f'Charge limit reached: the result for {item["url"]} was not stored or charged.')
                    limit_reached.set()
                    return
                if ok and pay_per_event:
                    # One `result` event per successful PDF, charged together with the push.
                    charge = await Actor.push_data(item, charged_event_name=EVENT_NAME)
                else:
                    # Failed items are stored without charging the `result` event.
                    charge = await Actor.push_data(item)
                if not ok:
                    Actor.log.warning(f'Failed: {item["url"]} - {item["error"]}')
                state['ok' if ok else 'failed'] += 1
                state['done'].append(index)
                if pay_per_event and (charge.event_charge_limit_reached or budget_exhausted()):
                    limit_reached.set()
                finished = len(state['done'])
            if finished % PROGRESS_EVERY == 0 or finished == total:
                message = f'Processed {finished}/{total} PDFs ({state["ok"]} ok, {state["failed"]} failed)'
                Actor.log.info(f'{message} in {time.monotonic() - started:.1f} s')
                await Actor.set_status_message(message)

        async def worker(client: Any, workdir: Path) -> None:
            while not limit_reached.is_set():
                try:
                    index, raw_url = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                if budget_exhausted():
                    limit_reached.set()
                    return
                item = await process_url(index, raw_url, cfg, client, workdir, extract_slots)
                await store_item(index, item)

        with tempfile.TemporaryDirectory(prefix='pdf-text-extractor-') as tmp:
            async with create_client(cfg.timeout_secs, cfg.max_concurrency) as client, asyncio.TaskGroup() as group:
                for _ in range(min(cfg.max_concurrency, max(queue.qsize(), 1))):
                    group.create_task(worker(client, Path(tmp)))

        ok_count, failed_count, finished = state['ok'], state['failed'], len(state['done'])
        summary = f'{ok_count} PDF(s) extracted, {failed_count} failed, out of {total}'
        if limit_reached.is_set() and finished < total:
            message = (f'Stopped early: the maximum charge set for this run was reached. {summary}; '
                       f'{total - finished} URL(s) were not processed.')
            Actor.log.warning(message)
            await Actor.exit(status_message=message)
        elif ok_count == 0:
            message = f'All {total} PDF(s) failed. See the "error" field of each dataset item.'
            Actor.log.error(message)
            await Actor.fail(status_message=message)
        else:
            Actor.log.info(f'Done: {summary}.')
            await Actor.exit(status_message=f'Done: {summary}.')
