"""Offline HTML table rendering for MEDIS-28; never a medical validation.

The entire sanitized RAW DOM and embedded styles are used, not a detached table.
No scripts, HTTP or file requests are permitted. Missing resources are reported.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
from io import BytesIO
import math
import os
from pathlib import Path
import struct
import tempfile

from bs4 import BeautifulSoup, Tag
from PIL import Image
from playwright.async_api import Page, Route, async_playwright

import errno
import warnings
SOURCE_IMAGE_TAGS = frozenset({'img', 'picture', 'svg'})


@dataclass(frozen=True)
class TableLocation:
    raw_sha256: str
    panel_id: str
    node_path: list[int]


def _sync_directory(directory: Path) -> None:
    if os.name == 'nt':
        warnings.warn('Directory fsync unavailable on this platform', RuntimeWarning)
        return
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(descriptor)
    except OSError as exc:
        if exc.errno not in {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP}:
            raise
        warnings.warn('Directory fsync unsupported', RuntimeWarning)
    finally:
        os.close(descriptor)

from .rcp_normalization import _decode_html


@dataclass(frozen=True)
class Capture:
    png: bytes
    width: int
    height: int
    browser_version: str
    warnings: tuple[str, ...]


def source_node(soup: BeautifulSoup, locator: TableLocation) -> Tag:
    panels = soup.find_all(id=locator.panel_id)
    if len(panels) != 1:
        raise ValueError('Table panel missing or duplicated')
    node = panels[0]
    for index in locator.node_path:
        if not isinstance(node, Tag) or index >= len(node.contents):
            raise ValueError('Table DOM locator no longer resolves')
        node = node.contents[index]
    if not isinstance(node, Tag) or node.name != 'table':
        raise ValueError('DOM locator does not identify a table')
    return node


@dataclass(frozen=True)
class CaptureBatch:
    outcomes: tuple[Capture | Exception, ...]
    browser_launches: int
    html_loads: int
    contexts: int


def _prepared_html(raw: bytes, locators: list[TableLocation]) -> tuple[str, list[str]]:
    sha = hashlib.sha256(raw).hexdigest()
    if any(loc.raw_sha256 != sha for loc in locators):
        raise ValueError('RAW SHA-256 mismatch before table rendering')
    if len({(loc.panel_id, tuple(loc.node_path)) for loc in locators}) != len(locators):
        raise ValueError('Duplicate table locator in render batch')
    soup = BeautifulSoup(_decode_html(raw), 'html5lib')
    tables = [source_node(soup, loc) for loc in locators]
    marker = 'data-medis28-capture'
    for node in soup.select(f'[{marker}]'):
        del node[marker]
    for index, table in enumerate(tables):
        table[marker] = str(index)
        for ancestor in table.parents:
            if isinstance(ancestor, Tag):
                ancestor.attrs.pop('hidden', None)
    warnings = [f'Feuille CSS externe non acquise : {link.get("href")}'
                for link in soup.select('link[rel="stylesheet"]')]
    for node in list(soup.find_all(SOURCE_IMAGE_TAGS | {'script', 'iframe', 'object', 'embed', 'base'})):
        node.decompose()
    for node in soup.find_all(True):
        for name in list(node.attrs):
            if name.lower().startswith('on'):
                del node[name]
    return str(soup), warnings


async def _capture_loaded(page: Page, index: int, browser_version: str,
                          warnings: list[str], timeout_ms: int) -> Capture:
    target = page.locator(f'[data-medis28-capture="{index}"]')
    # evaluate() works with page JavaScript disabled; source scripts never run.
    await target.evaluate("""table => {for (let n=table.parentElement;n;n=n.parentElement) {
        if(getComputedStyle(n).display==='none') n.style.setProperty('display','block','important');
        if(getComputedStyle(n).visibility==='hidden') n.style.setProperty('visibility','visible','important');
    }}""")
    measure = """table => {
        const r=table.getBoundingClientRect(), problems=[];
        const bounds={left:r.left,right:r.right,top:r.top,bottom:r.bottom};
        const include=b=>{
            if(!b.width || !b.height) return;
            bounds.left=Math.min(bounds.left,b.left); bounds.right=Math.max(bounds.right,b.right);
            bounds.top=Math.min(bounds.top,b.top); bounds.bottom=Math.max(bounds.bottom,b.bottom);
        };
        if(getComputedStyle(table).visibility!=='visible' || !r.width || !r.height)
            problems.push('tableau masqué ou sans dimensions');
        for(const n of [table,...table.querySelectorAll('*')]) {
            const s=getComputedStyle(n), b=n.getBoundingClientRect();
            if(s.display==='none'||s.visibility!=='visible'||!n.getClientRects().length) continue;
            if(n.tagName==='SPAN'&&!n.childElementCount&&!n.textContent.trim()) continue;
            include(b);
            if((n.scrollWidth>n.clientWidth+1||n.scrollHeight>n.clientHeight+1)
                && ['hidden','clip','scroll','auto'].some(v=>s.overflowX===v||s.overflowY===v))
                problems.push('contenu défilant ou tronqué');
        }
        const walker=document.createTreeWalker(table,NodeFilter.SHOW_TEXT);
        while(walker.nextNode()) {
            const node=walker.currentNode;
            if(!node.textContent.trim() || getComputedStyle(node.parentElement).visibility!=='visible') continue;
            const range=document.createRange(); range.selectNodeContents(node);
            for(const b of range.getClientRects()) include(b);
        }
        for(let n=table.parentElement;n;n=n.parentElement) {
            const s=getComputedStyle(n), b=n.getBoundingClientRect();
            if(['hidden','clip','scroll','auto'].includes(s.overflowX) && (bounds.left<b.left-1||bounds.right>b.right+1))
                problems.push('ancêtre tronque les colonnes');
            if(['hidden','clip','scroll','auto'].includes(s.overflowY) && (bounds.top<b.top-1||bounds.bottom>b.bottom+1))
                problems.push('ancêtre tronque les lignes');
        }
        const x=Math.floor(bounds.left+window.scrollX), y=Math.floor(bounds.top+window.scrollY);
        const right=Math.ceil(bounds.right+window.scrollX), bottom=Math.ceil(bounds.bottom+window.scrollY);
        if(x<0 || y<0) problems.push('contenu hors de la page');
        return {x,y,width:right-x,height:bottom-y,problems:[...new Set(problems)]};
    }"""
    geometry = await target.evaluate(measure)
    previous_translate = None
    try:
        if geometry['problems'] == ['contenu hors de la page']:
            # Move the rendered page without changing its layout width.
            previous_translate = await target.evaluate("""(table, [x, y]) => {
                const root = table.ownerDocument.documentElement;
                const previous = [root.style.getPropertyValue('translate'),
                                  root.style.getPropertyPriority('translate')];
                const computed = getComputedStyle(root).translate;
                const [dx='0px', dy='0px', dz='0px'] = computed === 'none' ? [] : computed.split(' ');
                root.style.setProperty('translate',
                    `calc(${dx} + ${x}px) calc(${dy} + ${y}px) ${dz}`, 'important');
                return previous;
            }""", [max(0, -geometry['x']), max(0, -geometry['y'])])
            geometry = await target.evaluate(measure)
        if geometry['problems']:
            raise ValueError('Capture incomplète : ' + ', '.join(geometry['problems']))
        width, height = geometry['width'], geometry['height']
        if width <= 0 or height <= 0 or width * height > 80_000_000 or max(width, height) > 32000:
            raise ValueError(f'Table dimensions unsupported, no truncation permitted: {width}x{height}')
        clip = {key: geometry[key] for key in ('x', 'y', 'width', 'height')}
        png = await page.screenshot(type='png', full_page=True, clip=clip, animations='disabled', timeout=timeout_ms)
        actual = png_dimensions(png)
        if abs(actual[0] - math.ceil(width)) > 1 or abs(actual[1] - math.ceil(height)) > 1:
            raise ValueError('PNG dimensions differ from complete table bounds')
    finally:
        if previous_translate is not None:
            await target.evaluate("""(table, [value, priority]) =>
                table.ownerDocument.documentElement.style.setProperty('translate', value, priority)
            """, previous_translate)
    return Capture(png, *actual, browser_version, tuple(warnings))


async def _capture_batch(html: str, warnings: list[str], count: int, max_workers: int,
                         executable_path: str | None, timeout_ms: int) -> CaptureBatch:
    outcomes: list[Capture | Exception | None] = [None] * count
    loads = 0
    contexts = 0
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable_path, headless=True)
        try:
            async def worker(indices: list[int]) -> None:
                nonlocal loads, contexts
                context = None
                try:
                    # One isolated context/page per worker, one HTML load for
                    # all its tables. No page or storage survives this document.
                    context = await browser.new_context(java_script_enabled=False,
                        viewport={'width':1440,'height':900},device_scale_factor=1,
                        service_workers='block',offline=True)
                    contexts += 1
                    blocked: set[str] = set()
                    async def block(route: Route) -> None:
                        blocked.add(route.request.url)
                        await route.abort()
                    await context.route('**/*',block)
                    page = await context.new_page()
                    page.set_default_timeout(timeout_ms)
                    loads += 1
                    await page.set_content(html,wait_until='load',timeout=timeout_ms)
                    for index in indices:
                        try:
                            warning_list = [*warnings,*(f'Ressource bloquée : {url}' for url in sorted(blocked))]
                            outcomes[index] = await _capture_loaded(page,index,browser.version,warning_list,timeout_ms)
                        except Exception as exc:
                            outcomes[index] = exc
                except Exception as exc:
                    for index in indices:
                        if outcomes[index] is None:
                            outcomes[index] = exc
                finally:
                    if context is not None:
                        await context.close()
            workers = min(max_workers,count)
            await asyncio.gather(*(worker(list(range(worker_id,count,workers))) for worker_id in range(workers)))
        finally:
            await browser.close()
    return CaptureBatch(tuple(item if item is not None else RuntimeError('Capture not completed')
                              for item in outcomes),1,loads,contexts)


def capture_tables(raw: bytes, locators: list[TableLocation], *, max_workers: int = 2,
                   executable_path: str | None = None, timeout_ms: int = 30000) -> CaptureBatch:
    """One Chromium per document; at most max_workers isolated loaded pages.

    Outcomes follow input order. A table error does not prevent the same page
    from capturing subsequent tables. Process/load failures are explicit; no retry.
    """
    if not 1 <= max_workers <= 8:
        raise ValueError('max_workers must be between 1 and 8')
    if not locators:
        return CaptureBatch((),0,0,0)
    html,warnings = _prepared_html(raw,locators)
    return asyncio.run(_capture_batch(html,warnings,len(locators),max_workers,executable_path,timeout_ms))


def capture_table(raw: bytes, locator: TableLocation, *, executable_path: str | None = None,
                  timeout_ms: int = 30000) -> Capture:
    """Compatibility wrapper for a single table; batch callers use capture_tables."""
    outcome = capture_tables(raw,[locator],max_workers=1,executable_path=executable_path,
                             timeout_ms=timeout_ms).outcomes[0]
    if isinstance(outcome,Exception):
        raise outcome
    return outcome


def png_dimensions(content: bytes) -> tuple[int, int]:
    if len(content) < 24 or content[:8] != b'\x89PNG\r\n\x1a\n' or content[12:16] != b'IHDR':
        raise ValueError('Invalid PNG header')
    dimensions=struct.unpack('>II', content[16:24])
    if min(dimensions)<1 or max(dimensions)>32000 or dimensions[0]*dimensions[1]>80_000_000:
        raise ValueError('PNG dimensions unsupported')
    try:
        with Image.open(BytesIO(content)) as image:
            if image.format!='PNG':raise ValueError('Not a PNG image')
            image.verify()
        with Image.open(BytesIO(content)) as image:
            image.load()
    except SyntaxError as exc:
        raise ValueError(f'Invalid PNG structure: {exc}') from exc
    return dimensions


def publish_png(root: Path, content: bytes) -> tuple[Path, str]:
    """Content addressed, atomic, durable, no replacement of any existing file."""
    png_dimensions(content)
    root.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(content).hexdigest()
    path = root / f'{sha}.png'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=root, prefix='.medis28-', suffix='.tmp', delete=False) as stream:
            temporary = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
            _sync_directory(root)
        except FileExistsError:
            if path.read_bytes() != content:
                raise ValueError(f'Existing PNG integrity mismatch: {path}')
    finally:
        if temporary is not None:
            os.unlink(temporary)
    return path, sha
