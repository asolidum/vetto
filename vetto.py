from __future__ import annotations

import argparse
import random
import re
import sys
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, Route, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

MEDIA_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".heic", ".webp", ".gif", ".mp4", ".mov"}
)
CDP_URL = "http://127.0.0.1:9222"
DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / "chrome-cdp-profile"
PHOTOS_BASE_URL = "https://photos.google.com/"
PAGE_TIMEOUT_MS = 60_000
INFO_PANEL_WAIT_SECONDS = 0.8
INFO_BTN_SELECTOR = (
    "[aria-label='Info'], [aria-label*='Open info'], "
    "[role='button']:has-text('Info'), button:has-text('Info')"
)
JITTER_RANGE_SECONDS = (10.0, 20.0)
SCROLL_WAIT_TIMEOUT = 2_500
MISSING_INDICATORS = ("No results", "Try another search")
RESULT_LINK_SELECTOR = "a[href*='/photo/'], a[href^='./photo/']"
PHOTO_ID_RE = re.compile(r"/photo/([^/?#]+)")
ANY_FILENAME_RE = re.compile(
    r"[^\s/\\]+\.(?:jpe?g|png|heic|webp|gif|mp4|mov)", re.IGNORECASE
)
SCROLL_RESULTS_JS = """() => {
    const beforeY = window.scrollY;
    window.scrollBy(0, Math.round(window.innerHeight * 1.8));
    if (window.scrollY !== beforeY) return true;

    const containers = Array.from(document.querySelectorAll("div, main, section"))
        .filter((el) => el.scrollHeight > el.clientHeight + 250)
        .sort((a, b) => b.scrollHeight - a.scrollHeight);

    for (const el of containers) {
        const prev = el.scrollTop;
        el.scrollTop = Math.min(
            el.scrollHeight,
            el.scrollTop + Math.round(el.clientHeight * 1.8)
        );
        if (el.scrollTop !== prev) return true;
    }
    return false;
}"""
CHROME_BINARIES = {
    "win32": '& "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"',
    "darwin": "/Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome",
}
DEFAULT_CHROME_BINARY = "google-chrome"


class BrowserConnectionError(RuntimeError):
    """Raised when Vetto cannot attach to a running Chrome CDP session."""


def extract_photo_id(href: str) -> str:
    """Extract the photo ID from a Google Photos href, falling back to href."""
    match = PHOTO_ID_RE.search(href)
    return match.group(1) if match else href


def get_chrome_launch_command(
    profile_dir: Path = DEFAULT_PROFILE_DIR, platform: str = sys.platform
) -> str:
    """Return the OS-appropriate command to start Chrome with CDP enabled."""
    chrome_cmd = CHROME_BINARIES.get(platform, DEFAULT_CHROME_BINARY)
    return (
        f"{chrome_cmd} --remote-debugging-port=9222 "
        f'--remote-debugging-address=127.0.0.1 --user-data-dir="{profile_dir}" --no-first-run'
    )


def build_search_query(filename: str) -> str:
    """Preserve literal filename tokens (including '_' and '.') for Google Photos search."""
    return filename.strip()


def block_media(route: Route) -> None:
    """Abort only image/video payloads while letting UI styles and scripts load."""
    request = route.request
    allowed = request.resource_type in {
        "stylesheet",
        "script",
        "font",
        "xhr",
        "fetch",
        "document",
    }
    should_block = not allowed and (
        request.resource_type == "media"
        or "lh3.googleusercontent.com/pw/" in request.url
        or "video-downloads.googleusercontent.com" in request.url
    )
    if should_block:
        route.abort()
    else:
        route.continue_()


def collect_media_files(folder: Path) -> list[Path]:
    """Return sorted media file paths directly inside folder."""
    return sorted(
        (
            entry
            for entry in folder.iterdir()
            if entry.is_file() and entry.suffix.lower() in MEDIA_EXTENSIONS
        ),
        key=lambda p: p.name,
    )


def is_missing_in_results(body_text: str) -> bool:
    """Return True when the Google Photos search page indicates no matches."""
    return any(indicator in body_text for indicator in MISSING_INDICATORS)


@contextmanager
def open_photos_tab(cdp_url: str = CDP_URL) -> Iterator[Page]:
    """Attach to an existing Chrome CDP session and yield a media-blocked tab."""

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(cdp_url)
        except PlaywrightError as exc:
            if "econnrefused" in str(exc).lower():
                launch_cmd = get_chrome_launch_command()
                raise BrowserConnectionError(
                    f"Could not connect to Chrome at {cdp_url}. "
                    "Make sure Chrome is running with remote debugging enabled:\n"
                    f"  {launch_cmd}"
                ) from exc
            raise BrowserConnectionError(
                f"Failed to connect to Chrome at {cdp_url}: {exc}"
            ) from exc

        if not browser.contexts:
            raise BrowserConnectionError(
                "No open browser context found in Chrome CDP session."
            )

        page = browser.contexts[0].new_page()
        page.route("**/*", block_media)
        try:
            yield page
        finally:
            page.close()


def collect_result_hrefs(
    page: Page, stale_ids: set[str] | None = None, max_scrolls: int = 12
) -> tuple[list[str], set[str]]:
    """Scroll and collect deduplicated photo result hrefs on the active /search/ page."""

    stale_ids = stale_ids or set()
    seen_ids: set[str] = set()
    hrefs: list[str] = []

    for round_idx in range(max_scrolls + 1):
        before_count = len(seen_ids)

        link_info = page.locator(RESULT_LINK_SELECTOR).evaluate_all(
            """els => els.map(el => {
                const rect = el.getBoundingClientRect();
                return {
                    href: el.getAttribute('href'),
                    visible: rect.width > 0 && rect.height > 0,
                };
            }).filter(item => Boolean(item.href))"""
        )

        visible_hrefs = [item["href"] for item in link_info if item["visible"]]
        candidate_hrefs = visible_hrefs or [item["href"] for item in link_info]

        # Only filter stale_ids if there are non-stale results available.
        non_stale_hrefs = [
            h for h in candidate_hrefs if extract_photo_id(h) not in stale_ids
        ]
        selected_hrefs = non_stale_hrefs if non_stale_hrefs else candidate_hrefs

        for href in selected_hrefs:
            photo_id = extract_photo_id(href)
            if photo_id in seen_ids:
                continue
            print(f"Adding new photo_id: {photo_id}")
            seen_ids.add(photo_id)
            hrefs.append(href)

        print(
            f"[scroll {round_idx}] total_links={len(link_info)} "
            f"visible_links={len(visible_hrefs)} unique_ids={len(seen_ids)}"
        )

        if round_idx >= 1 and len(seen_ids) == before_count:
            break

        moved = page.evaluate(SCROLL_RESULTS_JS)
        if not moved:
            break

        with suppress(PlaywrightTimeoutError):
            page.wait_for_function(
                """({ selector, prevCount }) =>
                    document.querySelectorAll(selector).length > prevCount""",
                arg={"selector": RESULT_LINK_SELECTOR, "prevCount": len(link_info)},
                timeout=SCROLL_WAIT_TIMEOUT,
            )

    return hrefs, seen_ids


def _search_and_verify(
    page: Page, query: str, expected_filename: str
) -> tuple[bool, str]:
    """Search Google Photos for query and verify strictly against expected_filename."""

    stale_ids = search_via_ui(page, query)
    print(f"Searching Google Photos for: {query}")

    # Prefer waiting for a fresh (non-stale) visible link so we skip home-feed transitions.
    try:
        page.wait_for_function(
            """({ selector, staleIds }) => {
                const links = Array.from(document.querySelectorAll(selector));
                return links.some((el) => {
                    const rect = el.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) return false;
                    const href = el.getAttribute("href") || "";
                    const match = href.match(/\\/photo\\/([^/?#]+)/);
                    return match && !staleIds.includes(match[1]);
                });
            }""",
            arg={"selector": RESULT_LINK_SELECTOR, "staleIds": list(stale_ids)},
            timeout=6_000,
        )
    except PlaywrightTimeoutError:
        # Fallback: the real match may already be in stale_ids or inside a 0x0 anchor.
        try:
            page.locator(RESULT_LINK_SELECTOR).first.wait_for(
                state="attached", timeout=4_000
            )
        except PlaywrightTimeoutError:
            return False, "N/A (not found)"

    return verify_item_in_results(page, expected_filename, stale_ids=stale_ids)


def read_photo_info_text(page: Page, target_name: str) -> str:
    """Open the Info panel if needed and wait until filename metadata is readable."""

    # Filter to visible nodes so hidden/stale "Details" divs don't hijack .first.
    details = page.get_by_text("Details", exact=True).filter(visible=True).first
    info_btn = page.locator(INFO_BTN_SELECTOR).filter(visible=True).first
    body_text = ""

    for _ in range(4):
        if details.count() == 0:
            if info_btn.count() > 0:
                info_btn.click()
            else:
                page.keyboard.press("i")

        with suppress(PlaywrightTimeoutError):
            details.wait_for(state="visible", timeout=2_500)

        time.sleep(INFO_PANEL_WAIT_SECONDS)
        body_text = page.inner_text("body")
        lower_text = body_text.lower()
        if target_name in lower_text or (
            details.count() > 0 and ANY_FILENAME_RE.search(body_text)
        ):
            break

    return body_text


def verify_item_in_results(
    page: Page, expected_filename: str, stale_ids: set[str] | None = None
) -> tuple[bool, str]:
    """Open search results, read Info panel, and match exact full filename."""

    result_links = page.locator(RESULT_LINK_SELECTOR)
    try:
        result_links.first.wait_for(state="attached", timeout=5_000)
    except PlaywrightTimeoutError:
        return False, "N/A (no clickable results)"

    hrefs, seen_ids = collect_result_hrefs(
        page, stale_ids=stale_ids, max_scrolls=12
    )
    print(f"Found {len(hrefs)} search results for '{expected_filename}'")
    target_name = expected_filename.lower()

    for href in hrefs:
        item_url = urllib.parse.urljoin(PHOTOS_BASE_URL, href)
        page.goto(item_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        time.sleep(random.uniform(*JITTER_RANGE_SECONDS))

        info_text = read_photo_info_text(page, target_name)
        if target_name not in info_text.lower():
            found_names = ANY_FILENAME_RE.findall(info_text)
            detail = ", ".join(dict.fromkeys(found_names)) or "no filename visible"
            print(f"### NO MATCH ({extract_photo_id(href)}): saw [{detail}]")
            continue

        return True, f"{extract_photo_id(href)} (exact filename)"

    if seen_ids:
        return False, ", ".join(seen_ids)

    return False, "N/A (no matching filename found)"


def search_via_ui(page: Page, query: str) -> set[str]:
    """Reset to home if needed, submit search via UI, and wait for a new /search/ URL."""
    if (
        "/photo/" in page.url
        or "/search/" in page.url
        or not page.url.startswith(PHOTOS_BASE_URL)
    ):
        page.goto(PHOTOS_BASE_URL, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)

    search_box = page.locator(
        "input[role='combobox'][aria-label*='Search' i]"
    ).filter(visible=True).first

    if search_box.count() == 0:
        toggle = (
            page.get_by_role("button", name=re.compile("search", re.IGNORECASE))
            .filter(visible=True)
            .first
        )
        if toggle.count() > 0:
            toggle.click()

    search_box.wait_for(state="visible", timeout=10_000)

    # Snapshot IDs on the clean home timeline so we don't scrape them.
    stale_ids = {
        extract_photo_id(href)
        for href in page.locator(RESULT_LINK_SELECTOR).evaluate_all(
            "els => els.map(el => el.getAttribute('href')).filter(Boolean)"
        )
    }

    prev_url = page.url
    search_box.click()
    search_box.fill(query)
    search_box.press("Enter")

    # Wait until the SPA actually navigates to a new /search/ results URL.
    page.wait_for_url(
        lambda url: "/search/" in url and url != prev_url,
        timeout=PAGE_TIMEOUT_MS,
    )
    return stale_ids


def check_media_file(page: Page, file_path: Path) -> tuple[bool, str]:
    """Search by full filename, falling back to stem, while verifying the full filename."""
    full_query = build_search_query(file_path.name)
    found, gp_ref = _search_and_verify(page, full_query, file_path.name)
    if found:
        return found, gp_ref

    stem_query = build_search_query(file_path.stem)
    if stem_query != full_query:
        print(f"No match for full filename; retrying with stem: {stem_query}")
        return _search_and_verify(page, stem_query, file_path.name)

    return found, gp_ref


def print_summary(total_files: int, missing_files: list[tuple[str, str]]) -> None:
    """Print backup verification totals and any missing filenames."""
    print("\n--- Summary ---")
    print(f"Found:   {total_files - len(missing_files)}")
    print(f"Missing: {len(missing_files)}")
    if not missing_files:
        return
    print("\nMissing files:")
    for filename, gp_ref in missing_files:
        print(f"  - {filename} | gp: {gp_ref}")


def check_folder(folder_path: str) -> None:
    """Verify whether media files in folder_path appear in Google Photos."""
    folder = Path(folder_path)
    if not folder.is_dir():
        print(f"Error: '{folder_path}' is not a valid directory.")
        sys.exit(1)

    files = collect_media_files(folder)
    if not files:
        print("No media files found in folder.")
        return

    print(f"Found {len(files)} media files to check...\n")
    missing: list[tuple[str, str]] = []
    try:
        with open_photos_tab() as page:
            for idx, file_path in enumerate(files, 1):
                found, gp_ref = check_media_file(page, file_path)
                status = "FOUND" if found else "MISSING"
                if not found:
                    missing.append((file_path.name, gp_ref))
                print(f"[{idx}/{len(files)}] {status}: {file_path.name} | gp: {gp_ref}")
                time.sleep(random.uniform(*JITTER_RANGE_SECONDS))
    except BrowserConnectionError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    print_summary(len(files), missing)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for Vetto."""
    parser = argparse.ArgumentParser(
        description="Verify whether local media files are backed up to Google Photos."
    )
    parser.add_argument(
        "folder", help="Path to the local folder containing media files."
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    check_folder(args.folder)


if __name__ == "__main__":
    main()
