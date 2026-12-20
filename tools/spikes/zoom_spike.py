"""Viewer zoom spike: transform scale vs layout size for large images, in Chromium and Firefox.

Usage: ./venv/bin/python -m tools.spikes.zoom_spike OUT_DIR [--headed]  (OUT_DIR gets the test images, screenshots
and results.json)
"""
import functools
import os
import shutil
import http.server
import json
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def main():
    import pyvips
    from playwright.sync_api import sync_playwright
    out = sys.argv[1]
    os.makedirs(out, exist_ok=True)
    shutil.copy(os.path.join(HERE, 'zoom_spike.html'), os.path.join(out, 'index.html'))
    for name, w, h in (('cam24.jpg', 6000, 4000), ('pano100.jpg', 20000, 5000)):
        if not os.path.exists(os.path.join(out, name)):
            zone = ((pyvips.Image.zone(w, h, uchar=False) + 1) * 127.5).cast('uchar')
            zone.bandjoin([zone.flip('horizontal'), zone.flip('vertical')]).jpegsave(os.path.join(out, name), Q=90)
    handler = functools.partial(_QuietHandler, directory=out)
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{httpd.server_address[1]}/index.html'
    headed = '--headed' in sys.argv
    results = {}
    with sync_playwright() as p:
        for name in ('chromium', 'firefox'):
            browser = getattr(p, name).launch(headless=not headed)
            page = browser.new_page(viewport={'width': 1400, 'height': 900}, device_scale_factor=2)
            page.goto(url)
            for img in ('cam24.jpg', 'pano100.jpg'):
                shots = {}
                for mode in ('ref', 'a', 'b'):
                    t = time.time()
                    page.evaluate('([s, m]) => window.spike.load(s, m)', [img, mode])
                    time.sleep(1.0)
                    shots[mode] = page.screenshot()
                    load_s = time.time() - t
                    if mode != 'ref':
                        anim = page.evaluate('() => window.spike.animate(2000)')
                        anim2 = page.evaluate('() => window.spike.animate(2000)')
                        results[f'{name} {img} {mode} pinch'] = {'first': anim, 'second': anim2}
                    results[f'{name} {img} {mode} load_s'] = round(load_s, 2)
                ref = pyvips.Image.new_from_buffer(shots['ref'], '').cast('float')
                for mode in ('a', 'b'):
                    other = pyvips.Image.new_from_buffer(shots[mode], '').cast('float')
                    results[f'{name} {img} {mode} diff_vs_ref'] = round((other - ref).abs().avg(), 3)
                for mode, png in shots.items():
                    with open(os.path.join(out, f'{name}_{img}_{mode}.png'), 'wb') as fp:
                        fp.write(png)
            browser.close()
    with open(os.path.join(out, 'results.json'), 'w') as fp:
        json.dump(results, fp, indent=1)


if __name__ == '__main__':
    main()
