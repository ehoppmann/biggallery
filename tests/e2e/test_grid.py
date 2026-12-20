import pytest

from biggallery.config import DEFAULT_NAMES_FROM
from conftest import N_IMAGES, click_item, labels, set_slider, wait_painted
from tools.fixturelib import labelled

TO_TOP = "document.querySelector('.grid-scroller').scrollTop = 0"


def test_first_screen_paints_in_natural_order(page, live_server, many_images):
    page.goto(live_server(many_images))
    stats = wait_painted(page)
    assert stats['visible'][0] == 0 and stats['images'] > 20
    set_slider(page, 1000)
    page.evaluate(TO_TOP)
    wait_painted(page)
    shown = labels(page)
    assert shown[:3] == ['img_1.jpg', 'img_2.jpg', 'img_3.jpg']


def test_fit_all_then_largest(page, live_server, many_images):
    page.goto(live_server(many_images))
    wait_painted(page)
    set_slider(page, 0)
    stats = wait_painted(page, timeout=120000)
    assert stats['visible'] == [0, N_IMAGES] and stats['images'] == N_IMAGES
    assert labels(page) == []
    set_slider(page, 1000)
    stats = wait_painted(page)
    assert stats['cell'] == 256 and stats['tier'] == 512


def test_scroll_to_end(page, live_server, many_images):
    page.goto(live_server(many_images))
    set_slider(page, 1000)
    wait_painted(page)
    page.evaluate("(() => { const s = document.querySelector('.grid-scroller'); s.scrollTop = s.scrollHeight; })()")
    stats = wait_painted(page)
    assert stats['visible'][1] == N_IMAGES
    assert labels(page)[-1] == f'img_{N_IMAGES}.jpg'


def test_open_folder_tile_and_go_back(page, live_server, tree):
    page.goto(live_server(tree))
    page.wait_for_function('window.__bg && window.__bg.state.listing')
    root = page.evaluate('window.__bg.state.listing.loc')
    click_item(page, 0)
    page.wait_for_function(f"window.__bg.state.listing.loc !== '{root}'")
    assert page.evaluate('window.__bg.state.listing.crumbs.map(c => c[0])')[-1] == 'albums'
    assert page.locator('#crumbs a').last.text_content() == 'albums'
    page.go_back()
    page.wait_for_function(f"window.__bg.state.listing.loc === '{root}'")


def test_listing_change_remaps_without_blanking(page, live_server, tmp_path):
    root = tmp_path / 'remap'
    root.mkdir()
    for n in range(1, 301):
        labelled(n, (200, 150)).jpegsave(str(root / f'img_{n}.jpg'), Q=70)
    page.goto(live_server(root))
    stats = wait_painted(page)
    gen = page.evaluate('window.__bg.state.listing.gen')
    labelled(999, (200, 150)).jpegsave(str(root / 'a_new.jpg'), Q=70)
    page.keyboard.press('r')
    page.wait_for_function(f"window.__bg.state.listing.gen !== '{gen}'")
    after = page.evaluate('window.__bg.grid.debugStats()')
    assert after['textured'] >= after['images'] - 1 >= stats['images'] - 2
    stats = wait_painted(page)
    assert labels(page)[0] == 'a_new.jpg'


@pytest.mark.parametrize('names_from', [None, 200])
def test_names_show_from_the_configured_cell_size(page, live_server, many_images, names_from):
    page.goto(live_server(many_images) if names_from is None else live_server(many_images, names_from=names_from))
    wait_painted(page)
    threshold = names_from or DEFAULT_NAMES_FROM
    page.wait_for_function(f'window.__bg.grid.namesFrom === {threshold}')
    page.evaluate(f'window.__bg.grid.setCell({threshold - 1})')
    wait_painted(page)
    assert labels(page) == []
    page.evaluate(f'window.__bg.grid.setCell({threshold})')
    page.evaluate(TO_TOP)
    wait_painted(page)
    assert labels(page)[:2] == ['img_1.jpg', 'img_2.jpg']


POINTER_ROW = '''([x, y]) => {
  const g = window.__bg.grid, L = g.layout, r = g.scroller.getBoundingClientRect(), h = g.scroller.clientHeight;
  const m = window.__bgLayout, top = m.contentTop(L, g.scroller.scrollTop, h);
  return { cell: L.cell, cols: L.cols, at: m.itemNear(L, x - r.left, top + y - r.top),
    first: m.itemNear(L, L.left + 1, top + y - r.top) };
}'''


def test_pinch_over_the_grid_resizes_around_the_pointer(page, live_server, many_images):
    page.goto(live_server(many_images))
    wait_painted(page)
    set_slider(page, 400)
    page.evaluate("import('/static/js/grid/layout.js').then((m) => { window.__bgLayout = m; })")
    page.wait_for_function('window.__bgLayout')
    page.evaluate("document.addEventListener('wheel', (e) => { window.__pinches = (window.__pinches || [])"
                  ".concat([e.defaultPrevented]); })")
    page.evaluate("document.querySelector('.grid-scroller').scrollTop = 3000")
    wait_painted(page)
    box = page.locator('.grid-scroller').bounding_box()
    point = [box['x'] + box['width'] / 2, box['y'] + box['height'] / 3]
    page.mouse.move(*point)
    before = page.evaluate(POINTER_ROW, point)
    slider_before = page.evaluate("Number(document.getElementById('size').value)")
    page.keyboard.down('Control')
    for _ in range(4):
        page.mouse.wheel(0, -40)
    page.keyboard.up('Control')
    page.wait_for_function(f"window.__bg.grid.layout.cell > {before['cell']} * 1.4")
    after = page.evaluate(POINTER_ROW, point)
    pinches = page.evaluate('window.__pinches')
    assert pinches and all(pinches)
    assert page.evaluate("Number(document.getElementById('size').value)") > slider_before
    # Rows reflow, so the item that was under the pointer is now somewhere in the row under the pointer.
    assert after['first'] <= before['at'] < after['first'] + after['cols']


def test_pinching_out_reaches_fit_and_in_reaches_the_largest_size(page, live_server, many_images):
    page.goto(live_server(many_images))
    wait_painted(page)
    set_slider(page, 400)
    box = page.locator('.grid-scroller').bounding_box()
    page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
    slider = "Number(document.getElementById('size').value)"
    page.keyboard.down('Control')
    for _ in range(40):
        page.mouse.wheel(0, 40)
    page.wait_for_function('window.__bg.grid.fit')
    assert page.evaluate(slider) == 0
    for _ in range(60):
        page.mouse.wheel(0, -40)
    page.keyboard.up('Control')
    page.wait_for_function('window.__bg.grid.layout.cell === 256')
    assert page.evaluate(slider) == 1000 and not page.evaluate('window.__bg.grid.fit')
