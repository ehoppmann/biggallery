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


def test_a_new_preview_child_replaces_an_old_choice_at_another_tier(app_page):
    result = run(app_page, '''
      const acks = [], c = make(4), n = 10, child = n + 0;
      c.reset(n, 2); c.setTarget(128); c.setView(0, n, 0, n);
      const tier = (v) => c.layerTier[c.data[v * 4]];
      c.enqueue(tile(child, 128, frame(1, 1, acks))); c.process(50, 0, 0, n);
      const before = tier(child);
      c.enqueue(tile(child, 64, frame(1, 1, acks))); c.process(50, 0, 0, n);
      return [before, tier(child), c.itemSlot[4][child]];''')
    assert result == [128, 64, -1]


def test_a_child_that_cannot_be_placed_keeps_its_old_tile(app_page):
    result = run(app_page, '''
      const acks = [], c = make(1), n = 10, child = n + 1;
      c.reset(n, 2); c.setTarget(128); c.setView(0, n, 0, n);
      c.enqueue(tile(child, 128, frame(1, 1, acks))); c.process(50, 0, 0, n);
      c.enqueue(tile(child, 64, frame(1, 1, acks))); c.process(50, 0, 0, n);
      return [c.layerTier[c.data[child * 4]], acks.length];''')
    assert result == [128, 2]


def test_a_shorter_choice_drops_the_extra_children(app_page):
    result = run(app_page, '''
      const acks = [], c = make(4), n = 10;
      c.reset(n, 2); c.setTarget(128); c.setView(0, n, 0, n);
      const f = frame(1, 4, acks);
      for (let s = 0; s < 4; s++) c.enqueue(tile(n + 4 + s, 64, f));
      c.process(50, 1, 0, n);
      c.setCount(1, 4);
      const full = c.has(1, 128);
      c.setCount(1, 2);
      return [full, c.has(1, 128), [0, 1, 2, 3].map((s) => c.data[(n + 4 + s) * 4] !== m.NONE)];''')
    assert result == [True, True, [True, True, False, False]]


def test_reset_counts_asks_again_but_keeps_drawing(app_page):
    result = run(app_page, '''
      const acks = [], c = make(4), n = 10;
      c.reset(n, 2); c.setTarget(128); c.setView(0, n, 0, n);
      c.enqueue(tile(n, 64, frame(1, 1, acks))); c.process(50, 0, 0, n);
      c.setCount(0, 1);
      const before = c.has(0, 128);
      c.resetCounts();
      return [before, c.has(0, 128), c.data[n * 4] !== m.NONE];''')
    assert result == [True, False, True]


def test_the_newest_queued_tile_of_a_child_wins(app_page):
    result = run(app_page, '''
      const acks = [], c = make(4), n = 10, child = n;
      c.reset(n, 2); c.setTarget(256); c.setView(0, n, 0, n);
      c.enqueue(tile(child, 64, frame(1, 1, acks)));
      c.enqueue(tile(child, 128, frame(2, 1, acks)));
      c.process(50, 0, 0, n);
      return [c.layerTier[c.data[child * 4]], acks];''')
    assert result == [128, [1, 2]]


def test_dropping_a_queued_child_acknowledges_its_frame(app_page):
    result = run(app_page, '''
      const acks = [], c = make(4), n = 10;
      c.reset(n, 2); c.setTarget(128); c.setView(0, n, 0, n);
      c.enqueue(tile(n + 3, 64, frame(7, 1, acks)));
      c.setCount(0, 2);
      c.process(50, 0, 0, n);
      return [acks, c.data[(n + 3) * 4] === m.NONE, c.pending.length];''')
    assert result == [[7], True, 0]


def test_slider_mapping_round_trips(app_page):
    result = app_page.evaluate('''async () => {
      const m = await import('/static/js/grid/layout.js');
      const trips = [0, 1, 250, 700, 999, 1000].map((v) => m.cellToSlider(m.sliderToCell(v, 5.4).cell, 5.4));
      return [trips, m.sliderToCell(700, 300), m.cellToSlider(300, 300)];
    }''')
    assert result == [[0, 1, 250, 700, 999, 1000], {'cell': 300, 'fit': True}, 0]
