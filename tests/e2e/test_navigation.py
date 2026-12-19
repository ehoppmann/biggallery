from conftest import click_item, wait_painted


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
