"""Unit tests for static/js/grid/texcache.js, run inside the browser (no node toolchain)."""
import pytest

SETUP = '''async () => {
  const m = await import('/static/js/grid/texcache.js');
  const uploads = [];
  const make = (depth) => new m.TexCache(depth, (l, x, y, w, h) => uploads.push([l, x, y, w, h]));
  const frame = (bytes, remaining, acks) => ({ bytes, remaining, ack: (b) => acks.push(b) });
  const tile = (index, tier, f) => ({ index, tier, w: 2, h: 2, pixels: new Uint8Array(16), frame: f });
  return { m, uploads, make, frame, tile };
}'''


def run(page, body):
    return page.evaluate(f'''async () => {{
      const {{ m, uploads, make, frame, tile }} = await ({SETUP})();
      {body}
    }}''')


@pytest.fixture
def app_page(page, live_server, tree):
    page.goto(live_server(tree))
    page.wait_for_function('window.__bg && window.__bg.state.listing')
    return page


def test_reset_acks_pending_frames(app_page):
    acks = run(app_page, '''
      const acks = [], c = make(4);
      c.reset(10);
      const f = frame(100, 2, acks);
      c.enqueue(tile(1, 64, f)); c.enqueue(tile(2, 64, f));
      c.reset(10);
      return acks;''')
    assert acks == [100]


def test_pending_tiles_count_as_present(app_page):
    result = run(app_page, '''
      const acks = [], c = make(4);
      c.reset(10); c.setTarget(64);
      const before = c.has(3, 64);
      c.enqueue(tile(3, 64, frame(10, 1, acks)));
      const pending = c.has(3, 64);
      c.setView(0, 10, 0, 10);
      c.process(50, 5, 0, 10);
      return [before, pending, c.has(3, 64), acks, uploads.length];''')
    assert result == [False, True, True, [10], 1]


def test_only_target_tier_evicts(app_page):
    result = run(app_page, '''
      const acks = [], c = make(2);
      const n = 20000;
      c.reset(n); c.setTarget(512);
      c.setView(0, 4, 0, 40);
      const f = frame(1, 64, acks);
      for (let i = 0; i < 32; i++) c.enqueue(tile(i, 512, f));
      const f2 = frame(1, 2, acks);
      c.enqueue(tile(33, 128, f2)); c.enqueue(tile(34, 512, f2));
      c.process(500, 2, 0, 40);
      return [c.stats().byTier, c.has(33, 128), c.has(34, 512), acks.length];''')
    by_tier, has_fallback, has_target, n_acks = result
    assert by_tier == {'512': 2} and not has_fallback and n_acks == 1


def test_previews_keep_flowing_while_scrolling(app_page):
    placed = run(app_page, '''
      const acks = [], c = make(4);
      const n = 100000, perWindow = 720;
      c.reset(n); c.setTarget(256);
      let placed = 0;
      for (let w = 0; w < 30; w++) {
        const w0 = w * perWindow, w1 = w0 + perWindow;
        c.setView(w0, w1, w0, w1);
        const f = frame(1, perWindow, acks);
        for (let i = w0; i < w1; i++) c.enqueue(tile(i, 64, f));
        c.process(1000, (w0 + w1) >> 1, w0, w1);
        for (let i = w0; i < w1; i++) if (c.data[i * 4] !== m.NONE) placed++;
        const g = frame(1, 64, acks);
        for (let i = w0; i < w0 + 64; i++) c.enqueue(tile(i, 256, g));
        c.process(1000, (w0 + w1) >> 1, w0, w1);
      }
      return placed;''')
    assert placed == 30 * 720
