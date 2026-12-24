"""Check the built site in real Chromium at desktop and phone widths."""

import argparse
import json
import os
import subprocess
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import expect, sync_playwright
from RangeHTTPServer import RangeRequestHandler

HERE = Path(__file__).resolve().parent


class Handler(RangeRequestHandler):
    def handle(self):
        # Browser navigation can cancel an in-flight lazy image response.
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        pass


def assert_menu_unobscured(menu):
    """The dropdown must receive pointer hits above wrapped navigation controls."""
    obstruction = menu.locator(".abx-app-links").evaluate(
        """panel => {
        const bounds = panel.getBoundingClientRect();
        for (let y = Math.max(0, bounds.top) + 16; y < Math.min(innerHeight, bounds.bottom) - 16; y += 12) {
            for (let x = Math.max(0, bounds.left) + 16; x < Math.min(innerWidth, bounds.right) - 16; x += 12) {
                const target = document.elementFromPoint(x, y);
                if (!target || !panel.contains(target)) {
                    return {x, y, target: target?.outerHTML.slice(0, 300)};
                }
            }
        }
        return null;
    }""",
    )
    assert obstruction is None, f"Apps dropdown is obscured: {obstruction}"


def verify(output, evidence):
    config = json.loads((HERE / "site.json").read_text())
    evidence.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        partial(Handler, directory=str(output.resolve())),
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    # The public relay only accepts published origins. Give this browser's
    # ephemeral origin its own loopback instance of the same relay.
    relay = subprocess.Popen(
        ["node", "archivebox-unkernel/wisp.js"],
        env={**os.environ, "ARCHIVEBOX_EXTENSION_ORIGIN": origin},
    )
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                args=json.loads(os.environ.get("CHROME_ARGS_EXTRA", "[]")),
                ignore_default_args=["--hide-scrollbars"],
            )
            for name in config["pages"]:
                route = name.removesuffix("index.html")
                page = browser.new_page(reduced_motion="reduce")
                errors = []
                missing = []
                page.on(
                    "pageerror",
                    lambda error, errors=errors: errors.append(str(error)),
                )
                page.on(
                    "response",
                    lambda response, missing=missing: (
                        missing.append(response.url)
                        if response.url.startswith(origin) and response.status >= 400
                        else None
                    ),
                )
                for width in [1716, 2560, 390, 510]:
                    page.set_viewport_size({"width": width, "height": 900})
                    page.goto(f"{origin}/{route}", wait_until="domcontentloaded")
                    if not route:
                        # Read the real guest's output, then exercise its interactive
                        # shell. A loaded iframe alone does not establish a working VM.
                        # Users scroll past Quick Start before typing; keep the
                        # terminal visible so Chromium also paints its output.
                        page.locator(".hero-vm iframe").scroll_into_view_if_needed()
                        guest = page.frame_locator(".hero-vm iframe")
                        expect(guest.locator("#status")).to_have_text(
                            "Linux · arm64",
                            timeout=120000,
                        )
                        expect(
                            guest.locator(".xterm-accessibility-tree"),
                        ).to_contain_text("Uninstall a binary", timeout=60000)
                        expect(guest.locator("#loading")).to_be_hidden()
                        expect(guest.locator("#error")).to_be_hidden()
                        expect(guest.locator(".window-controls i")).to_have_count(3)
                        if width >= 800:
                            # The complete saved help and live prompt fit together;
                            # a screenshot of its first lines alone hid boot errors.
                            expect(
                                guest.locator(".xterm-accessibility-tree"),
                            ).to_contain_text("$ abxpkg --help")
                            expect(
                                guest.locator(".xterm-accessibility-tree"),
                            ).to_contain_text("Show the package version report")
                            bounds = page.locator(".hero-vm").bounding_box()
                            assert bounds is not None and bounds["height"] >= 650

                        terminal = guest.locator(".xterm-helper-textarea")
                        terminal.focus()
                        terminal.press_sequentially(
                            'python -c "print(6 * 7)"',
                            delay=30,
                        )
                        terminal.press("Enter")
                        expect(
                            guest.locator(".xterm-accessibility-tree"),
                        ).to_contain_text("42", timeout=30000)
                        if width == 1716:
                            # Exercise the reported slow command in the actual
                            # restored guest, including its completion status.
                            terminal.press_sequentially(
                                "abxpkg env; printf '\\nENV_EXIT=%s\\n' \"$?\"",
                            )
                            terminal.press("Enter")
                            expect(
                                guest.locator(".xterm-accessibility-tree"),
                            ).to_contain_text("ENV_EXIT=0", timeout=30000)
                            # A real install catches working terminals whose
                            # guest network cannot reach package registries.
                            terminal.press_sequentially(
                                "abxpkg install yt-dlp && abxpkg run yt-dlp --version; printf '\\nINSTALL_EXIT=%s\\n' \"$?\"",
                            )
                            terminal.press("Enter")
                            expect(
                                guest.locator(".xterm-accessibility-tree"),
                            ).to_contain_text("INSTALL_EXIT=0", timeout=180000)
                    if route == "playground/":
                        expect(page.locator("#vm-container iframe")).to_have_count(1)
                        # Unkernel focuses its terminal when it mounts. If that
                        # happens between focusing Apps and pressing Enter, the
                        # keystroke goes to the guest instead of the menu.
                        expect(
                            page.frame_locator("#vm-container iframe")
                            .locator("textarea")
                            .first,
                        ).to_be_attached()
                        expect(
                            page.get_by_role("button", name="Start VM", exact=True),
                        ).to_have_count(0)
                    # Focusing the guest terminal can scroll its parent frame.
                    page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
                    header = page.locator(".abx-header")
                    expect(header).to_have_count(1)
                    expect(header).to_be_visible()
                    expect(header).to_be_in_viewport()
                    brand = header.locator(".abx-brand")
                    expect(brand).to_be_visible()
                    expect(brand).to_contain_text("ArchiveBox")
                    expect(brand.locator(".abx-logo")).to_be_visible()
                    expect(brand.locator(".abx-logo")).to_be_in_viewport()
                    expect(header).to_have_css("display", "flex")
                    expect(page.locator(".abx-footer")).to_have_count(1)
                    expect(page.locator(".abx-footer-column")).to_have_count(3)
                    expect(header.locator(".abx-cta")).to_be_visible()
                    menu = header.locator(".abx-apps")
                    menu.locator("summary").press("Enter")
                    expect(menu).to_have_attribute("open", "")
                    expect(menu.locator("a").first).to_be_visible()
                    assert_menu_unobscured(menu)
                    # Hosted terminals can autofocus while booting. Target
                    # the menu control so this tests its keyboard behavior,
                    # rather than sending Escape into a different document.
                    menu.locator("summary").press("Escape")
                    expect(menu).not_to_have_attribute("open", "")
                    menu.locator("summary").click()
                    box = header.bounding_box()
                    assert box
                    page.mouse.click(box["x"] + 2, box["y"] + 5)
                    expect(menu).not_to_have_attribute("open", "")
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= document.documentElement.clientWidth",
                    ), f"{name}: overflow at {width}"
                    if not route and "screenshots/index.html" in config["pages"]:
                        strips = page.locator(".abx-marquee")
                        assert strips.count() > 0, (
                            "Homepage must use its screenshot gallery"
                        )
                        for strip in strips.all():
                            strip.scroll_into_view_if_needed()
                            bounds = strip.bounding_box()
                            usable_width = page.evaluate(
                                "document.documentElement.clientWidth",
                            )
                            assert bounds and abs(bounds["x"]) < 1
                            assert abs(bounds["width"] - usable_width) < 1
                            assert not strip.inner_text().strip(), (
                                "Screenshot strips should have no visible captions or links"
                            )
                            cards = strip.locator(".abx-marquee-card")
                            assert cards.count() > 0, "Screenshot strip is empty"
                            expect(strip.locator("button")).to_have_count(0)
                            expect(
                                strip.locator("a:not(.abx-marquee-card)"),
                            ).to_have_count(0)
                            viewport = strip.locator(".abx-marquee-viewport")
                            overflowing = viewport.evaluate(
                                "node => node.scrollWidth > node.clientWidth",
                            )
                            if overflowing:
                                page.mouse.move(0, 0)
                                page.emulate_media(reduced_motion="no-preference")
                                initial = viewport.evaluate("node => node.scrollLeft")
                                page.wait_for_function(
                                    "([node, initial]) => node.scrollLeft > initial",
                                    arg=[viewport.element_handle(), initial],
                                )
                                viewport.hover()
                                stopped = viewport.evaluate("node => node.scrollLeft")
                                viewport.evaluate(
                                    "node => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))",
                                )
                                assert (
                                    viewport.evaluate("node => node.scrollLeft")
                                    == stopped
                                )
                                page.emulate_media(reduced_motion="reduce")
                                page.mouse.move(0, 0)
                                stopped = viewport.evaluate("node => node.scrollLeft")
                                viewport.evaluate(
                                    "node => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))",
                                )
                                assert (
                                    viewport.evaluate("node => node.scrollLeft")
                                    == stopped
                                )
                                viewport.focus()
                                page.keyboard.press("ArrowRight")
                                assert viewport.evaluate(
                                    "node => node.scrollWidth > node.clientWidth",
                                )
                            else:
                                centered = viewport.evaluate(
                                    """node => {
                                        const view = node.getBoundingClientRect();
                                        const track = node.querySelector('.abx-marquee-track').getBoundingClientRect();
                                        return Math.abs((track.left - view.left) - (view.right - track.right)) < 2;
                                    }""",
                                )
                                assert centered, (
                                    "Short screenshot strips must be centered"
                                )
                            for card in cards.all():
                                href = card.get_attribute("href")
                                assert href and "/screenshots/" in href
                                response = page.request.get(urljoin(page.url, href))
                                assert response.ok, f"Broken screenshot link: {href}"
                                anchor = urlsplit(href).fragment
                                if anchor:
                                    assert f'id="{anchor}"' in response.text(), (
                                        f"Missing screenshot anchor: {href}"
                                    )
                    # Decode every local content image using the real browser loader,
                    # including images in offscreen carousel tracks and lazy galleries.
                    images = page.locator("main img").evaluate_all(
                        "nodes => [...new Set(nodes.map(image => image.src))]",
                    )
                    local_images = [
                        url for url in images if url.startswith(origin + "/")
                    ]
                    page.evaluate(
                        """async urls => {
                        for (const url of urls) {
                            const image = new Image();
                            image.src = url;
                            await image.decode();
                            if (!image.naturalWidth) throw new Error(`Broken image: ${url}`);
                        }
                    }""",
                        local_images,
                    )
                    page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
                    page.evaluate(
                        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))",
                    )
                    page.screenshot(
                        path=str(
                            evidence
                            / f"{route.replace('/', '-') or 'home-'}{width}.png",
                        ),
                    )
                    page.locator(".abx-footer").screenshot(
                        path=str(
                            evidence
                            / f"{route.replace('/', '-') or 'home-'}footer-{width}.png",
                        ),
                    )
                    for link in header.locator(".abx-nav > a").all():
                        url = urlsplit(link.get_attribute("href") or "")
                        if url.scheme or url.netloc:
                            continue
                        response = page.request.get(urljoin(page.url, url.geturl()))
                        assert response.ok, f"Broken navigation: {url.geturl()}"
                        if url.fragment:
                            body = response.text()
                            assert (
                                f'id="{url.fragment}"' in body
                                or f"id='{url.fragment}'" in body
                            ), f"Missing navigation anchor: {url.geturl()}"
                    if route == "" and page.locator("#resources").count():
                        page.goto(f"{origin}/#resources")
                        expect(page.locator("#resources")).to_be_visible()
                assert not errors, errors
                assert not missing, missing
                page.close()
                context = browser.new_context(
                    java_script_enabled=False,
                    viewport={"width": 390, "height": 900},
                )
                plain = context.new_page()
                plain.goto(f"{origin}/{route}", wait_until="domcontentloaded")
                expect(plain.locator(".abx-header")).to_be_visible()
                expect(plain.locator(".abx-header .abx-brand")).to_be_in_viewport()
                expect(plain.locator(".abx-header .abx-logo")).to_be_visible()
                plain.locator(".abx-apps summary").click()
                expect(plain.locator(".abx-app-links a").first).to_be_visible()
                expect(plain.locator(".abx-footer-column a").first).to_be_visible()
                if not route and "screenshots/index.html" in config["pages"]:
                    assert plain.locator(".abx-marquee-card").count() > 0
                    for strip in plain.locator(".abx-marquee").all():
                        bounds = strip.bounding_box()
                        usable_width = plain.evaluate(
                            "document.documentElement.clientWidth",
                        )
                        assert bounds and abs(bounds["x"]) < 1
                        assert abs(bounds["width"] - usable_width) < 1
                    assert plain.evaluate(
                        "document.documentElement.scrollWidth <= document.documentElement.clientWidth",
                    )
                    expect(plain.locator(".abx-marquee button")).to_have_count(0)
                    expect(plain.locator(".abx-marquee-card").first).to_be_visible()
                context.close()
                print(
                    f"PASS {name}: desktop/mobile, keyboard, no-JS, images and resources",
                    flush=True,
                )
            browser.close()
    finally:
        relay.terminate()
        relay.wait()
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--evidence", type=Path, default=Path("test-results/site"))
    args = parser.parse_args()
    verify(args.output, args.evidence)
