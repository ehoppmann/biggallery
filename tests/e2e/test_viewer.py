import unicodedata

import pytest

from tools.fixturelib import labelled

READY = 'window.__bg.viewer.natW > 0'
REFITTED = ('(() => { const v = window.__bg.viewer; return Math.abs(v.fitScale - Math.min(1,'
            ' v.root.clientWidth / v.natW, v.root.clientHeight / v.natH)) < 1e-9; })()')
STATE = '(() => { const v = window.__bg.viewer; return [v.scale, v.fitScale, v.tx, v.ty]; })()'
# The image point under pane point (x, y), from the viewer's own transform.
UNDER = '''([x, y]) => {
  const v = window.__bg.viewer, r = v.root.getBoundingClientRect();
  return [(x - r.left - v.tx) / v.scale, (y - r.top - v.ty) / v.scale];
}'''
# Where the image is drawn in the pane after the next frames, and where the viewer's state says it should be.
DRAWN = '''async () => {
  await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  const v = window.__bg.viewer, pane = v.root.getBoundingClientRect(), box = v.img.getBoundingClientRect();
  return [[box.left - pane.left, box.top - pane.top, box.width, box.height],
          [v.tx, v.ty, v.natW * v.scale, v.natH * v.scale]];
}'''


def assert_drawn_as_state(page):
    drawn, state = page.evaluate(DRAWN)
    assert drawn == pytest.approx(state, abs=0.5)
    return drawn


@pytest.fixture
def big_images(tmp_path):
    root = tmp_path / 'big'
    root.mkdir()
    for n in (1, 2):
        labelled(n, (3000, 2000)).jpegsave(str(root / f'big_{n}.jpg'), Q=80)
    labelled(3, (300, 200)).pngsave(str(root / 'été 3.png'))  # PNG bytes, non-ASCII name
    return root


def open_viewer(page, live_server, root):
    page.goto(live_server(root))
    page.wait_for_function('window.__bg && window.__bg.state.listing')
    # The CSS-fit box while loading, recorded before the viewer's own load handler switches to explicit geometry.
    page.evaluate("document.addEventListener('load', (e) => { if (e.target === window.__bg.viewer.img) {"
                  " const p = e.target.parentElement.getBoundingClientRect(), b = e.target.getBoundingClientRect();"
                  " window.__cssFit = [b.left - p.left, b.top - p.top, b.width, b.height]; } }, true)")
    page.evaluate('window.__bg.grid.callbacks.onOpen(0)')
    page.wait_for_function(READY)
    page.evaluate("document.addEventListener('wheel', (e) => { window.__wheels = (window.__wheels || [])"
                  ".concat([e.defaultPrevented]); })")
    box = page.locator('#viewer').bounding_box()
    return box['x'] + box['width'] * 0.3, box['y'] + box['height'] * 0.4


def pinch(page, point, dy, times):
    page.mouse.move(*point)
    page.keyboard.down('Control')
    for _ in range(times):
        page.mouse.wheel(0, dy)
    page.keyboard.up('Control')


def test_pinch_zooms_about_the_pointer_and_drag_pans(page, live_server, big_images):
    point = open_viewer(page, live_server, big_images)
    scale, fit, _, _ = page.evaluate(STATE)
    assert fit < 1 and scale == fit
    assert assert_drawn_as_state(page) == pytest.approx(page.evaluate('window.__cssFit'), abs=0.5)
    under = page.evaluate(UNDER, point)
    pinch(page, point, -40, 4)
    page.wait_for_function(f'window.__bg.viewer.scale > {fit} * 1.4')
    assert page.evaluate(UNDER, point) == pytest.approx(under, abs=1)
    assert_drawn_as_state(page)
    assert page.evaluate('window.__wheels').count(True) >= 1 and all(page.evaluate('window.__wheels'))
    _, _, tx, ty = page.evaluate(STATE)
    page.mouse.move(*point)
    page.mouse.down()
    page.mouse.move(point[0] + 60, point[1] + 30, steps=4)
    page.mouse.up()
    page.wait_for_function(f'window.__bg.viewer.tx !== {tx}')
    _, _, tx2, ty2 = page.evaluate(STATE)
    assert tx2 == pytest.approx(min(0, tx + 60), abs=1) and ty2 == pytest.approx(min(0, ty + 30), abs=1)
    assert_drawn_as_state(page)
    assert page.evaluate("window.__bg.viewer.root.classList.contains('dragging')") is False


def test_zoom_is_capped_and_stepping_resets_to_fit(page, live_server, big_images):
    point = open_viewer(page, live_server, big_images)
    pinch(page, point, -100, 40)
    page.wait_for_function('window.__bg.viewer.scale === 4 / devicePixelRatio')
    page.keyboard.press('ArrowRight')
    page.wait_for_function("window.__bg.viewer.img.alt === 'big_2.jpg' && " + READY)
    scale, fit, _, _ = page.evaluate(STATE)
    assert scale == fit


def test_double_click_toggles_fit_and_actual_pixels(page, live_server, big_images):
    point = open_viewer(page, live_server, big_images)
    under = page.evaluate(UNDER, point)
    page.mouse.dblclick(*point)
    page.wait_for_function('window.__bg.viewer.scale === 1 / devicePixelRatio')
    assert page.evaluate(UNDER, point) == pytest.approx(under, abs=1)
    page.mouse.dblclick(*point)
    page.wait_for_function('window.__bg.viewer.scale === window.__bg.viewer.fitScale')


def test_zoom_input_before_the_image_loads_is_ignored(page, live_server, big_images):
    open_viewer(page, live_server, big_images)
    ignored = page.evaluate('''() => {
      const v = window.__bg.viewer;
      v.show(window.__bg.state.listing, 1);
      const before = [v.scale, v.tx, v.ty];
      const at = { clientX: 300, clientY: 300, bubbles: true, cancelable: true };
      v.root.dispatchEvent(new WheelEvent('wheel', { ...at, ctrlKey: true, deltaY: -100 }));
      v.root.dispatchEvent(new WheelEvent('wheel', { ...at, deltaX: 50, deltaY: 50 }));
      v.root.dispatchEvent(new MouseEvent('dblclick', at));
      const same = JSON.stringify(before) === JSON.stringify([v.scale, v.tx, v.ty]);
      return [v.natW, v.root.classList.contains('loading'), same];
    }''')
    assert ignored == [0, True, True]
    page.wait_for_function(READY)
    scale, fit, _, _ = page.evaluate(STATE)
    assert scale == fit


def test_resizing_refits_at_fit_and_keeps_the_zoom_within_the_pane(page, live_server, big_images):
    open_viewer(page, live_server, big_images)
    page.set_viewport_size({'width': 1000, 'height': 700})
    page.wait_for_function(REFITTED)
    scale, fit, _, _ = page.evaluate(STATE)
    assert scale == fit == pytest.approx(min(page.evaluate('window.__bg.viewer.root.clientWidth') / 3000,
                                             page.evaluate('window.__bg.viewer.root.clientHeight') / 2000))
    assert_drawn_as_state(page)
    box = page.locator('#viewer').bounding_box()
    pinch(page, (box['x'] + 50, box['y'] + 50), -100, 20)
    page.wait_for_function('window.__bg.viewer.scale > window.__bg.viewer.fitScale * 3')
    page.set_viewport_size({'width': 1400, 'height': 900})
    page.wait_for_function(f'window.__bg.viewer.root.clientWidth > 1000 && {REFITTED}')
    left, top, width, height = assert_drawn_as_state(page)
    pane = page.evaluate('[window.__bg.viewer.root.clientWidth, window.__bg.viewer.root.clientHeight]')
    assert left <= 0 and top <= 0 and left + width >= pane[0] and top + height >= pane[1]


def test_the_name_in_the_header_downloads_the_original(page, live_server, big_images):
    open_viewer(page, live_server, big_images)
    for name, steps in (('big_1.jpg', 0), ('été 3.png', 2)):
        for _ in range(steps):
            page.keyboard.press('ArrowRight')
        page.wait_for_function(f'window.__bg.viewer.img.alt === {name!r}')
        with page.expect_download() as info:
            page.click('#status a')
        download = info.value
        assert unicodedata.normalize('NFC', download.suggested_filename) == name
        with open(download.path(), 'rb') as fp:
            assert fp.read() == (big_images / name).read_bytes()
