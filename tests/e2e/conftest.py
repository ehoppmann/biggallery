import pytest

from tools.fixturelib import SHAPES, labelled

N_IMAGES = 3000


@pytest.fixture(scope='session')
def browser_context_args(browser_context_args):
    # Playwright's string predicates use eval, which the app's CSP forbids; the CSP is tested over HTTP.
    return {**browser_context_args, 'viewport': {'width': 1400, 'height': 900}, 'device_scale_factor': 2,
            'bypass_csp': True}


@pytest.fixture(scope='session')
def many_images(tmp_path_factory):
    root = tmp_path_factory.mktemp('many')
    for n in range(1, N_IMAGES + 1):
        labelled(n, SHAPES[n % 4]).jpegsave(str(root / f'img_{n}.jpg'), Q=70, keep='none')
    return root


PAINTED = '''(() => {
  const s = window.__bg && window.__bg.state.listing && window.__bg.grid.debugStats();
  return !!s && s.images > 0 && s.atTarget === s.images && s.cache.pending === 0;
})()'''


def wait_painted(page, timeout=60000):
    # Let the grid draw a frame first: the check reads the current layout, which may already be complete before
    # the labels for it have been drawn.
    page.evaluate('new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))')
    page.wait_for_function(PAINTED, timeout=timeout, polling=100)
    return page.evaluate('window.__bg.grid.debugStats()')


def set_slider(page, value):
    page.evaluate("(v) => { const s = document.getElementById('size'); s.value = String(v);"
                  " s.dispatchEvent(new Event('input')); }", value)


def labels(page):
    return page.eval_on_selector_all('.label', "els => els.filter(e => e.style.display !== 'none')"
                                     '.map(e => e.textContent)')


def click_item(page, index):
    box = page.evaluate(f'''(() => {{
      const g = window.__bg.grid, L = g.layout, r = g.canvas.getBoundingClientRect();
      const row = Math.floor({index} / L.cols), col = {index} - row * L.cols;
      const top = g.scroller.scrollTop;
      return [r.left + L.left + col * L.pitchX + L.cell / 2, r.top + L.gap + row * L.pitchY + L.cell / 2 - top];
    }})()''')
    page.mouse.click(box[0], box[1])
