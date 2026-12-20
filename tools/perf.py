"""Performance suite: runs the plan's measurements against the fixtures from ``make fixture``.

Usage: python -m tools.perf FIXTURES [--headed] [--browser chromium|firefox]

Starts a real server (fresh cache in a temp directory) and drives the browser at the primary display size
(2560x1440 CSS px at 2x). Headless runs are useful for regressions, but frame timings are only representative
headed, with the screen unlocked.
"""
import argparse
import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.request

os.environ.setdefault('VIPS_CONCURRENCY', '1')

import uvicorn  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from biggallery import vfs  # noqa: E402
from biggallery.config import Settings  # noqa: E402
from biggallery.server import create_app  # noqa: E402

VIEWPORT = {'width': 2560, 'height': 1440}
PAINTED = '''(() => {
  const s = window.__bg && window.__bg.state.listing && window.__bg.grid.debugStats();
  return !!s && s.images > 0 && s.atTarget === s.images && s.cache.pending === 0;
})()'''
VISIBLE = '''(() => {
  const s = window.__bg && window.__bg.state.listing && window.__bg.grid.debugStats();
  return !!s && s.images > 0 && s.atTarget === s.images;
})()'''
COVERED = '''(() => {
  const s = window.__bg && window.__bg.state.listing && window.__bg.grid.debugStats();
  return !!s && s.images > 0 && s.textured === s.images;
})()'''
GAPS_START = '''() => {
  const gaps = window.__gaps = [];
  let last = performance.now();
  window.__gapsRunning = true;
  const tick = (t) => { gaps.push(t - last); last = t; if (window.__gapsRunning) requestAnimationFrame(tick); };
  requestAnimationFrame(tick);
}'''
GAPS_STOP = '''() => {
  window.__gapsRunning = false;
  const gaps = window.__gaps.sort((a, b) => a - b);
  return { p50: gaps[gaps.length >> 1], p99: gaps[Math.floor(gaps.length * 0.99)], max: gaps[gaps.length - 1] };
}'''
DRAG_SCROLLBAR = '''async (steps) => {
  const sc = document.querySelector('.grid-scroller');
  for (let i = 0; i <= steps; i++) {
    sc.scrollTop = (sc.scrollHeight - sc.clientHeight) * i / steps;
    await new Promise((r) => setTimeout(r, 16));
  }
}'''


class Server:
    """A biggallery server on a free port in a background thread."""

    def __init__(self, root, cache_dir):
        settings = Settings(root=vfs.canonical_root(root), cache_dir=cache_dir)
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen(64)
        self.url = f'http://127.0.0.1:{sock.getsockname()[1]}'
        self.cache_max = settings.cache_max
        self._server = uvicorn.Server(uvicorn.Config(create_app(settings, sock.getsockname()[1]), lifespan='on',
                                                     ws_per_message_deflate=False, log_level='warning'))
        self._thread = threading.Thread(target=self._server.run, kwargs={'sockets': [sock]}, daemon=True)

    def __enter__(self):
        self._thread.start()
        while not self._server.started:
            time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        self._server.should_exit = True
        self._thread.join(15)

    def stats(self):
        """Return /api/stats.

        :rtype: dict
        """
        with urllib.request.urlopen(f'{self.url}/api/stats') as resp:
            return json.load(resp)


def _timed(page, predicate, timeout_s=300, action=''):
    # Run ``action`` and wait for ``predicate`` inside the page, timed with the page's clock (seconds), so the
    # driver's polling latency is not counted.
    return page.evaluate(f'''async () => {{
      const t0 = performance.now(), deadline = t0 + {timeout_s * 1000};
      {action};
      while (!({predicate})) {{
        if (performance.now() > deadline) throw new Error('timed out');
        await new Promise((r) => setTimeout(r, 4));
      }}
      return (performance.now() - t0) / 1000;
    }}''')


SCROLL_TOP = "document.querySelector('.grid-scroller').scrollTop"


def _frame_gaps(page, drive):
    # rAF intervals in the page while ``drive()`` scrolls the grid.
    page.evaluate(GAPS_START)
    drive()
    return page.evaluate(GAPS_STOP)


def _wheel(page, events=120, delta=400):
    # Trusted wheel input, so it passes the page's non-passive wheel listener. 400 px about 60 times a second is a
    # fast mouse-wheel flick: no trackpad phases or momentum. Returns how far the grid scrolled.
    start = page.evaluate(SCROLL_TOP)
    for _ in range(events):
        page.mouse.wheel(0, delta)
        time.sleep(0.016)
    return page.evaluate(SCROLL_TOP) - start


def _cell(cell=None, fit=False):
    if fit:
        return ("(() => { const s = document.getElementById('size'); s.value = '0';"
                " s.dispatchEvent(new Event('input')); })()")
    return f'window.__bg.grid.setCell({cell})'


LISTED = 'window.__bg && window.__bg.state.listing'
# Best case for cached tiles: same folder, same size and stream, no reload; only the browser's tiles are dropped.
REOPEN = ('window.__bg.grid.setListing(window.__bg.state.listing, () => '
          '({cell: window.__bg.grid.cell, fit: false}))')


def run_a100k(p, browser_name, headed, root, results):
    """Fixture A: listing, scrolling, warm tiles and fit-all on 100k small images."""
    with tempfile.TemporaryDirectory() as cache, Server(root, cache) as server:
        browser = getattr(p, browser_name).launch(headless=not headed)
        page = browser.new_page(viewport=VIEWPORT, device_scale_factor=2, bypass_csp=True)
        t0 = time.perf_counter()
        page.goto(server.url)
        page.wait_for_function(LISTED, timeout=60000)
        results['A cold list -> grid (s, target < 2)'] = time.perf_counter() - t0
        results['A cold visible tiles @128px (s)'] = _timed(page, VISIBLE, action=_cell(128))
        _timed(page, PAINTED)
        results['A warm visible tiles @128px, same stream, best case (s)'] = _timed(page, VISIBLE, action=REOPEN)
        _timed(page, PAINTED)
        t0 = time.perf_counter()
        page.reload()
        page.wait_for_function(LISTED, timeout=60000, polling=10)
        results['A cached reopen, reload -> grid (s, target < 0.3)'] = time.perf_counter() - t0
        results['A warm visible tiles @128px after reload (s, target < 0.2)'] = _timed(page, VISIBLE, action=_cell(128))
        _timed(page, PAINTED)
        gaps = _frame_gaps(page, lambda: page.evaluate(DRAG_SCROLLBAR, 120))
        results['A rAF gap while dragging end to end, p99 (ms, target < 33)'] = gaps['p99']
        page.evaluate(f'{SCROLL_TOP} = 0')
        _timed(page, PAINTED)
        box = page.locator('.grid-scroller').bounding_box()
        page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
        scrolled = []
        gaps = _frame_gaps(page, lambda: scrolled.append(_wheel(page)))
        results['A rAF gap while wheel-scrolling, p99 (ms, target < 33)'] = gaps['p99']
        results['A wheel-scrolled distance (px)'] = scrolled[0]
        results['A cold fit-all fully textured (s)'] = _timed(page, PAINTED, 900, _cell(fit=True))
        page.reload()
        page.wait_for_function(LISTED, timeout=60000)
        results['A warm fit-all fully textured (s, target < 5)'] = _timed(page, PAINTED, 300, _cell(fit=True))
        stats = server.stats()
        results['A loop lag p99 (ms, target < 25)'] = stats['loop_lag'].get('p99_ms')
        scheduler = stats['scheduler']
        results['A jobs finished after leaving the window / dispatched'] = (
            f'{scheduler["wasted_results"]} / {scheduler["dispatched"]}')
        results['A cache size / cap (MB)'] = f'{stats["tiles"]["db_bytes"] / 1e6:.0f} / {server.cache_max / 1e6:.0f}'
        browser.close()


def run_cam(p, browser_name, headed, root, results):
    """Fixture B: cold first screen of 24 MP camera JPEGs at 128 px cells."""
    with tempfile.TemporaryDirectory() as cache, Server(root, cache) as server:
        browser = getattr(p, browser_name).launch(headless=not headed)
        page = browser.new_page(viewport=VIEWPORT, device_scale_factor=2, bypass_csp=True)
        page.goto(server.url)
        page.wait_for_function(LISTED, timeout=60000)
        covered = _timed(page, COVERED, 60, _cell(128))
        results['B first screen covered by previews (s, target < 0.5)'] = covered
        full = covered + _timed(page, VISIBLE, 300)
        results['B first screen full quality (s)'] = full
        results['B images per second (first screen)'] = page.evaluate('window.__bg.grid.debugStats().images') / full
        browser.close()


def main():
    """Run the suite and print a table of results."""
    ap = argparse.ArgumentParser()
    ap.add_argument('fixtures')
    ap.add_argument('--headed', action='store_true')
    ap.add_argument('--browser', default='chromium', choices=('chromium', 'firefox'))
    args = ap.parse_args()
    results = {}
    with sync_playwright() as p:
        run_cam(p, args.browser, args.headed, os.path.join(args.fixtures, 'cam'), results)
        run_a100k(p, args.browser, args.headed, os.path.join(args.fixtures, 'a100k'), results)
    print(f'{args.browser} {"headed" if args.headed else "headless (frame timings not representative)"}')
    for name, value in results.items():
        print(f'  {name:62s} {value:.2f}' if isinstance(value, float) else f'  {name:62s} {value}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
