"""Spike: run gl_spike.html headed in Chromium and Firefox at 2560x1440 @2x and print the measurements."""
import json
import pathlib
import sys

from playwright.sync_api import sync_playwright


def main():
    page_url = pathlib.Path(__file__).with_name('gl_spike.html').resolve().as_uri()
    with sync_playwright() as p:
        for name in ('chromium', 'firefox'):
            browser = getattr(p, name).launch(headless=False)
            ctx = browser.new_context(viewport={'width': 2560, 'height': 1440}, device_scale_factor=2)
            page = ctx.new_page()
            page.goto(page_url)
            result = page.evaluate('window.spike()')
            print(name, json.dumps(result, indent=1))
            browser.close()


if __name__ == '__main__':
    sys.exit(main())
