"""Spike: run gl_spike.html in Chromium and Firefox at 2560x1440 @2x and print the measurements.

Usage: python -m tools.spikes.gl_spike [--headless]
"""
import argparse
import json
import pathlib
import sys

from playwright.sync_api import sync_playwright


def main():
    """Run the spike page in each browser and print its measurements."""
    ap = argparse.ArgumentParser()
    ap.add_argument('--headless', action='store_true', help='numbers are not representative of the GPU path')
    headless = ap.parse_args().headless
    page_url = pathlib.Path(__file__).with_name('gl_spike.html').resolve().as_uri()
    with sync_playwright() as p:
        for name in ('chromium', 'firefox'):
            args = ['--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding',
                    '--disable-background-timer-throttling'] if name == 'chromium' else []
            browser = getattr(p, name).launch(headless=headless, args=args)
            ctx = browser.new_context(viewport={'width': 2560, 'height': 1440}, device_scale_factor=2)
            page = ctx.new_page()
            page.on('console', lambda m, n=name: print(n, 'console:', m.text, flush=True))
            page.goto(page_url)
            page.bring_to_front()
            result = page.evaluate('window.spike()')
            print(name, 'headless' if headless else 'headed', json.dumps(result, indent=1), flush=True)
            browser.close()


if __name__ == '__main__':
    sys.exit(main())
