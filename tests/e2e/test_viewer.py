import pytest

from tools.fixturelib import labelled

READY = 'window.__bg.viewer.natW > 0'
STATE = '(() => { const v = window.__bg.viewer; return [v.scale, v.fitScale, v.tx, v.ty]; })()'
# The image point under pane point (x, y), from the viewer's own transform.
UNDER = '''([x, y]) => {
  const v = window.__bg.viewer, r = v.root.getBoundingClientRect();
  return [(x - r.left - v.tx) / v.scale, (y - r.top - v.ty) / v.scale];
}'''


@pytest.fixture
def big_images(tmp_path):
    root = tmp_path / 'big'
    root.mkdir()
    for n in (1, 2):
        labelled(n, (3000, 2000)).jpegsave(str(root / f'big_{n}.jpg'), Q=80)
    return root


def open_viewer(page, live_server, root):
    page.goto(live_server(root))
    page.wait_for_function('window.__bg && window.__bg.state.listing')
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
    under = page.evaluate(UNDER, point)
    pinch(page, point, -40, 4)
    page.wait_for_function(f'window.__bg.viewer.scale > {fit} * 1.4')
    assert page.evaluate(UNDER, point) == pytest.approx(under, abs=1)
    assert page.evaluate('window.__wheels').count(True) >= 1 and all(page.evaluate('window.__wheels'))
    _, _, tx, ty = page.evaluate(STATE)
    page.mouse.move(*point)
    page.mouse.down()
    page.mouse.move(point[0] + 60, point[1] + 30, steps=4)
    page.mouse.up()
    page.wait_for_function(f'window.__bg.viewer.tx !== {tx}')
    _, _, tx2, ty2 = page.evaluate(STATE)
    assert tx2 == pytest.approx(min(0, tx + 60), abs=1) and ty2 == pytest.approx(min(0, ty + 30), abs=1)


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
    page.mouse.dblclick(*point)
    page.wait_for_function('window.__bg.viewer.scale === 1 / devicePixelRatio')
    page.mouse.dblclick(*point)
    page.wait_for_function('window.__bg.viewer.scale === window.__bg.viewer.fitScale')


def test_zoom_input_before_the_image_loads_is_ignored(page, live_server, big_images):
    open_viewer(page, live_server, big_images)
    ignored = page.evaluate('''() => {
      const v = window.__bg.viewer;
      v.show(window.__bg.state.listing, 1);
      v.root.dispatchEvent(new WheelEvent('wheel', { ctrlKey: true, deltaY: -100, clientX: 300, clientY: 300,
        bubbles: true, cancelable: true }));
      return [v.natW, v.root.classList.contains('loading')];
    }''')
    assert ignored == [0, True]
    page.wait_for_function(READY)
    scale, fit, _, _ = page.evaluate(STATE)
    assert scale == fit
