from conftest import click_item, wait_painted
from tools.fixturelib import labelled


def sidebar_rows(page):
    return page.eval_on_selector_all('#sidebar .row', "els => els.filter(e => e.style.display !== 'none')"
                                     '.map(e => e.textContent)')


def test_sidebar_drills_down_and_up(page, live_server, tree):
    page.goto(live_server(tree))
    page.wait_for_function('window.__bg && window.__bg.state.listing')
    rows = sidebar_rows(page)
    assert '..' not in rows and rows[:4] == ['albums', 'comic.cbz', 'flat.zip', 'odd.zip']
    page.click('#sidebar .row >> text=albums')
    page.wait_for_function("window.__bg.state.listing.crumbs.length === 2")
    assert sidebar_rows(page)[:4] == ['..', 'deep', 'empty', 'one']
    page.click('#sidebar .row >> text=..')
    page.wait_for_function("window.__bg.state.listing.crumbs.length === 1")


def test_viewer_steps_closes_and_keeps_scroll(page, live_server, many_images):
    page.goto(live_server(many_images))
    wait_painted(page)
    page.evaluate("(() => { const s = document.querySelector('.grid-scroller'); s.scrollTop = 4000; })()")
    wait_painted(page)
    top = page.evaluate("document.querySelector('.grid-scroller').scrollTop")
    v0, v1 = page.evaluate('window.__bg.grid.debugStats().visible')
    first = (v0 + v1) // 2 - 1
    click_item(page, first + 1)
    page.wait_for_function("!document.getElementById('viewer').hidden")
    page.wait_for_function("document.querySelector('#viewer img').complete && "
                           "document.querySelector('#viewer img').naturalWidth > 0")
    assert page.text_content('#status').startswith(f'img_{first + 2}.jpg')
    page.keyboard.press('ArrowRight')
    page.wait_for_function(f"document.getElementById('status').textContent.startsWith('img_{first + 3}.jpg')")
    page.keyboard.press('ArrowLeft')
    page.keyboard.press('ArrowLeft')
    page.wait_for_function(f"document.getElementById('status').textContent.startsWith('img_{first + 1}.jpg')")
    page.keyboard.press('Escape')
    page.wait_for_function("document.getElementById('viewer').hidden")
    assert page.evaluate("document.querySelector('.grid-scroller').scrollTop") == top


def test_back_closes_viewer_and_reload_restores_it(page, live_server, many_images):
    base = live_server(many_images)
    page.goto(base)
    wait_painted(page)
    click_item(page, 4)
    page.wait_for_function("!document.getElementById('viewer').hidden")
    url = page.url
    page.go_back()
    page.wait_for_function("document.getElementById('viewer').hidden")
    page.goto(url)
    page.wait_for_function("!document.getElementById('viewer').hidden")
    page.reload()
    page.wait_for_function("window.__bg && window.__bg.state.listing && !document.getElementById('viewer').hidden")
    assert page.text_content('#status').startswith('img_5.jpg')


def test_viewer_freezes_grid_and_esc_stays_in_app(page, live_server, many_images):
    base = live_server(many_images)
    page.goto(base)
    wait_painted(page)
    click_item(page, 2)
    page.wait_for_function("!document.getElementById('viewer').hidden")
    url = page.url
    for key in ('PageDown', 'End', 'ArrowDown', ' '):
        page.keyboard.press(key)
    assert page.evaluate("document.querySelector('.grid-scroller').scrollTop") == 0
    fresh = page.context.new_page()
    fresh.goto(url)
    fresh.wait_for_function("window.__bg && !document.getElementById('viewer').hidden")
    fresh.keyboard.press('Escape')
    fresh.wait_for_function("document.getElementById('viewer').hidden")
    assert fresh.url.startswith(base) and '#' in fresh.url
    fresh.close()


def test_refresh_keeps_sidebar_scroll_and_shown_image(page, live_server, tmp_path):
    root = tmp_path / 'many_dirs'
    for n in range(150):
        (root / f'dir_{n}').mkdir(parents=True)
    for n in range(1, 6):
        labelled(n, (200, 150)).jpegsave(str(root / f'img_{n}.jpg'), Q=70)
    page.goto(live_server(root))
    page.wait_for_function('window.__bg && window.__bg.state.listing')
    page.evaluate("document.querySelector('#sidebar .list-scroller').scrollTop = 1200")
    page.evaluate("window.__bg.grid.callbacks.onOpen(window.__bg.state.listing.names.indexOf('img_3.jpg'))")
    page.wait_for_function("document.querySelector('#viewer img').complete && "
                           "document.querySelector('#viewer img').naturalWidth > 0")
    src = page.get_attribute('#viewer img', 'src')
    gen = page.evaluate('window.__bg.state.listing.gen')
    labelled(99, (200, 150)).jpegsave(str(root / 'img_0.jpg'), Q=70)
    page.keyboard.press('r')
    page.wait_for_function(f"window.__bg.state.listing.gen !== '{gen}'")
    assert page.evaluate("document.querySelector('#sidebar .list-scroller').scrollTop") == 1200
    assert page.get_attribute('#viewer img', 'src') == src
    assert page.text_content('#status').startswith('img_3.jpg')


def test_previews_paint_and_archives_browse(page, live_server, tree):
    page.goto(live_server(tree))
    page.wait_for_function("(() => { const s = window.__bg && window.__bg.state.listing"
                           " && window.__bg.grid.debugStats(); return !!s && s.containers === 4"
                           " && s.previews === 4; })()", timeout=60000)
    click_item(page, 1)
    page.wait_for_function("window.__bg.state.listing.crumbs.length === 2")
    click_item(page, 0)
    page.wait_for_function("window.__bg.state.listing.crumbs.length === 3")
    stats = wait_painted(page)
    assert stats['images'] == 12
    click_item(page, 0)
    page.wait_for_function("document.querySelector('#viewer img').complete && "
                           "document.querySelector('#viewer img').naturalWidth > 0")
    assert page.text_content('#status').startswith('page_1.jpg')
    page.keyboard.press('Escape')
    page.wait_for_function("document.getElementById('viewer').hidden")


def test_folder_tiles_fill_from_subfolders_and_r_rechecks_them(page, live_server, tmp_path):
    root = tmp_path / 'parents'
    (root / 'years' / '2023').mkdir(parents=True)
    (root / 'empty').mkdir()
    for n in range(1, 4):
        labelled(n, (200, 150)).jpegsave(str(root / 'years' / '2023' / f'img_{n}.jpg'), Q=70)
    page.goto(live_server(root))
    counts = '(window.__bg.state.listing ? JSON.stringify(Array.from(window.__bg.grid.cache.childCount)) : "")'
    page.wait_for_function(f"{counts} === '[0,3]'")
    labelled(9, (200, 150)).jpegsave(str(root / 'empty' / 'new.jpg'), Q=70)
    page.keyboard.press('r')
    page.wait_for_function(f"{counts} === '[1,3]'")
    page.wait_for_function('(() => { const c = window.__bg.grid.cache; return c.data[c.n * 4] !== 0xffff; })()')
