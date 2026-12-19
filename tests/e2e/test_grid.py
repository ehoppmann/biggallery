from conftest import N_IMAGES, click_item, labels, set_slider, wait_painted


def test_first_screen_paints_in_natural_order(page, live_server, many_images):
    page.goto(live_server(many_images))
    stats = wait_painted(page)
    assert stats['visible'][0] == 0 and stats['images'] > 20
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
    from tools.fixturelib import labelled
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
