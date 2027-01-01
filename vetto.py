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

# --- Browser & network configuration ---
CDP_URL = "http://127.0.0.1:9222"
DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / "chrome-cdp-profile"
PHOTOS_BASE_URL = "https://photos.google.com/"
CHROME_BINARIES = {
    "win32": '& "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"',
    "darwin": "/Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome",
}
DEFAULT_CHROME_BINARY = "google-chrome"

ALLOWED_RESOURCE_TYPES = frozenset(
    {"stylesheet", "script", "font", "xhr", "fetch", "document"}
)
BLOCKED_URL_SUBSTRINGS = (
    "lh3.googleusercontent.com/pw/",
    "video-downloads.googleusercontent.com",
)

# --- Supported media & filename patterns ---
MEDIA_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".dng", ".heic", ".webp", ".gif", ".mp4", ".mov"}
)
_EXT_ALTERNATION = "|".join(
    re.escape(ext.lstrip("."))
    for ext in sorted(MEDIA_EXTENSIONS, key=len, reverse=True)
)
ANY_FILENAME_RE = re.compile(rf"[^\s/\\]+\.(?:{_EXT_ALTERNATION})", re.IGNORECASE)
PHOTO_ID_RE = re.compile(r"/photo/([^/?#]+)")

# --- Timeouts, retries & throttling ---
PAGE_TIMEOUT_MS = 60_000
SEARCH_INPUT_TIMEOUT_MS = 10_000
FRESH_RESULT_TIMEOUT_MS = 6_000
ATTACHED_RESULT_TIMEOUT_MS = 4_000
SCROLL_WAIT_TIMEOUT_MS = 2_500
INFO_PANEL_TIMEOUT_MS = 2_500
INFO_PANEL_WAIT_SECONDS = 0.8
INFO_PANEL_MAX_ATTEMPTS = 4
MAX_SCROLLS = 12
JITTER_RANGE_SECONDS = (10.0, 20.0)

# --- Selectors & injected JS ---
INFO_BTN_SELECTOR = (
    "[aria-label='Info'], [aria-label*='Open info'], "
    "[role='button']:has-text('Info'), button:has-text('Info')"
)
SEARCH_INPUT_SELECTOR = "input[role='combobox'][aria-label*='Search' i]"
RESULT_LINK_SELECTOR = "a[href*='/photo/'], a[href^='./photo/']"

EXTRACT_LINKS_JS = """els => els.map(el => {
    const rect = el.getBoundingClientRect();
    return {
        href: el.getAttribute("href"),
        visible: rect.width > 0 && rect.height > 0,
    };
}).filter(item => Boolean(item.href))"""

HAS_FRESH_LINK_JS = """({ selector, staleIds, photoIdPattern }) => {
    const staleSet = new Set(staleIds);
    const idRegex = new RegExp(photoIdPattern);
    const links = Array.from(document.querySelectorAll(selector));
    return links.some((el) => {
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return false;
        const href = el.getAttribute("href") || "";
        const match = href.match(idRegex);
        return Boolean(match && !staleSet.has(match[1]));
    });
}"""

COUNT_LINKS_GREATER_JS = """({ selector, prevCount }) =>
    document.querySelectorAll(selector).length > prevCount"""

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


class BrowserConnectionError(RuntimeError):
    """Raised when Vetto cannot attach to a running Chrome CDP session."""


# --- Small helpers ---


def extract_photo_id(href: str) -> str:
    """Extract the photo ID from a Google Photos href, falling back to href."""
    match = PHOTO_ID_RE.search(href)
    return match.group(1) if match else href


def get_chrome_launch_command(
    profile_dir: Path = DEFAULT_PROFILE_DIR,
    platform: str = sys.platform,
    cdp_url: str = CDP_URL,
) -> str:
    """Return the OS-appropriate command to start Chrome with CDP enabled."""
    parsed = urllib.parse.urlparse(cdp_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 9222
    chrome_cmd = CHROME_BINARIES.get(platform, DEFAULT_CHROME_BINARY)
    return (
        f"{chrome_cmd} --remote-debugging-port={port} "
        f'--remote-debugging-address={host} --user-data-dir="{profile_dir}" --no-first-run'
    )


def block_media(route: Route) -> None:
    """Abort image/video payloads while letting UI styles and scripts load."""
    request = route.request
    should_block = request.resource_type not in ALLOWED_RESOURCE_TYPES and (
        request.resource_type == "media"
        or any(substr in request.url for substr in BLOCKED_URL_SUBSTRINGS)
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


@contextmanager
def open_photos_tab(cdp_url: str = CDP_URL) -> Iterator[Page]:
    """Attach to an existing Chrome CDP session and yield a media-blocked tab."""
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(cdp_url)
        except PlaywrightError as exc:
            if "econnrefused" in str(exc).lower():
                raise BrowserConnectionError(
                    f"Could not connect to Chrome at {cdp_url}. "
                    "Make sure Chrome is running with remote debugging enabled:\n"
                    f"  {get_chrome_launch_command(cdp_url=cdp_url)}"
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


# --- CLI & verification flow (top-to-bottom) ---


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Verify whether local media files are backed up to Google Photos."
    )
    parser.add_argument(
        "folder", help="Path to the local folder containing media files."
    )
    args = parser.parse_args(argv)
    check_folder(args.folder)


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
                if idx < len(files):
                    time.sleep(random.uniform(*JITTER_RANGE_SECONDS))
    except BrowserConnectionError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    print_summary(len(files), missing)


def check_media_file(page: Page, file_path: Path) -> tuple[bool, str]:
    """Search by full filename, falling back to stem, matching exact full name."""
    full_query = file_path.name.strip()
    found, gp_ref = search_and_verify(page, full_query, file_path.name)
    if found:
        return found, gp_ref

    stem_query = file_path.stem.strip()
    if stem_query != full_query:
        print(f"No match for full filename; retrying with stem: {stem_query}")
        return search_and_verify(page, stem_query, file_path.name)

    return found, gp_ref


def search_and_verify(
    page: Page, query: str, expected_filename: str
) -> tuple[bool, str]:
    """Run a UI search for query and verify results strictly against filename."""
    print(f"Searching Google Photos for: {query}")
    stale_ids = search_via_ui(page, query)

    if not wait_for_search_results(page, stale_ids):
        return False, "N/A (not found)"

    return verify_results(page, expected_filename, stale_ids)


def search_via_ui(page: Page, query: str) -> set[str]:
    """Reset to home if needed, submit search via UI, and wait for /search/ URL."""
    on_subpage = "/photo/" in page.url or "/search/" in page.url
    if on_subpage or not page.url.startswith(PHOTOS_BASE_URL):
        page.goto(PHOTOS_BASE_URL, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)

    search_box = page.locator(SEARCH_INPUT_SELECTOR).filter(visible=True).first
    if search_box.count() == 0:
        toggle = (
            page.get_by_role("button", name=re.compile("search", re.IGNORECASE))
            .filter(visible=True)
            .first
        )
        if toggle.count() > 0:
            toggle.click()

    search_box.wait_for(state="visible", timeout=SEARCH_INPUT_TIMEOUT_MS)

    # Snapshot home-timeline IDs so we can skip stale links during SPA transition.
    stale_ids = {
        extract_photo_id(item["href"])
        for item in page.locator(RESULT_LINK_SELECTOR).evaluate_all(EXTRACT_LINKS_JS)
    }

    prev_url = page.url
    search_box.click()
    search_box.fill(query)
    search_box.press("Enter")

    page.wait_for_url(
        lambda url: "/search/" in url and url != prev_url,
        timeout=PAGE_TIMEOUT_MS,
    )
    return stale_ids


def wait_for_search_results(page: Page, stale_ids: set[str]) -> bool:
    """Wait for a fresh visible result link, falling back to any attached link."""
    try:
        page.wait_for_function(
            HAS_FRESH_LINK_JS,
            arg={
                "selector": RESULT_LINK_SELECTOR,
                "staleIds": list(stale_ids),
                "photoIdPattern": PHOTO_ID_RE.pattern,
            },
            timeout=FRESH_RESULT_TIMEOUT_MS,
        )
        return True
    except PlaywrightTimeoutError:
        try:
            page.locator(RESULT_LINK_SELECTOR).first.wait_for(
                state="attached", timeout=ATTACHED_RESULT_TIMEOUT_MS
            )
            return True
        except PlaywrightTimeoutError:
            return False


def collect_result_hrefs(
    page: Page, stale_ids: set[str], max_scrolls: int = MAX_SCROLLS
) -> dict[str, str]:
    """Scroll and collect ordered photo_id -> href mappings from the /search/ page."""
    results: dict[str, str] = {}

    for round_idx in range(max_scrolls + 1):
        before_count = len(results)
        link_info = page.locator(RESULT_LINK_SELECTOR).evaluate_all(EXTRACT_LINKS_JS)

        visible_hrefs = [item["href"] for item in link_info if item["visible"]]
        candidates = visible_hrefs or [item["href"] for item in link_info]
        pairs = [(extract_photo_id(h), h) for h in candidates]
        fresh_pairs = [(pid, h) for pid, h in pairs if pid not in stale_ids]

        for photo_id, href in fresh_pairs or pairs:
            if photo_id not in results:
                print(f"Adding new photo_id: {photo_id}")
                results[photo_id] = href

        print(
            f"[scroll {round_idx}] total_links={len(link_info)} "
            f"visible_links={len(visible_hrefs)} unique_ids={len(results)}"
        )

        if round_idx > 0 and len(results) == before_count:
            break
        if not page.evaluate(SCROLL_RESULTS_JS):
            break

        with suppress(PlaywrightTimeoutError):
            page.wait_for_function(
                COUNT_LINKS_GREATER_JS,
                arg={"selector": RESULT_LINK_SELECTOR, "prevCount": len(link_info)},
                timeout=SCROLL_WAIT_TIMEOUT_MS,
            )

    return results


def verify_results(
    page: Page, expected_filename: str, stale_ids: set[str]
) -> tuple[bool, str]:
    """Open collected results, read the Info panel, and match exact full filename."""
    results = collect_result_hrefs(page, stale_ids)
    print(f"Found {len(results)} search results for '{expected_filename}'")
    target_name = expected_filename.lower()

    for photo_id, href in results.items():
        item_url = urllib.parse.urljoin(PHOTOS_BASE_URL, href)
        page.goto(item_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        time.sleep(random.uniform(*JITTER_RANGE_SECONDS))

        info_text = read_photo_info_text(page, target_name)
        if target_name in info_text.lower():
            return True, f"{photo_id} (exact filename)"

        found_names = ANY_FILENAME_RE.findall(info_text)
        detail = ", ".join(dict.fromkeys(found_names)) or "no filename visible"
        print(f"### NO MATCH ({photo_id}): saw [{detail}]")

    if results:
        return False, ", ".join(results.keys())
    return False, "N/A (no matching filename found)"


def read_photo_info_text(page: Page, target_name: str) -> str:
    """Ensure the Info panel is open and return body text once metadata is readable."""
    target_lower = target_name.lower()
    # Filter to visible nodes so hidden "Details" divs don't hijack .first.
    details = page.get_by_text("Details", exact=True).filter(visible=True).first
    info_btn = page.locator(INFO_BTN_SELECTOR).filter(visible=True).first
    body_text = ""

    for _ in range(INFO_PANEL_MAX_ATTEMPTS):
        if details.count() == 0:
            if info_btn.count() > 0:
                info_btn.click()
            else:
                page.keyboard.press("i")

        with suppress(PlaywrightTimeoutError):
            details.wait_for(state="visible", timeout=INFO_PANEL_TIMEOUT_MS)

        time.sleep(INFO_PANEL_WAIT_SECONDS)
        body_text = page.inner_text("body")
        has_target = target_lower in body_text.lower()
        has_any_filename = details.count() > 0 and ANY_FILENAME_RE.search(body_text)
        if has_target or has_any_filename:
            return body_text

    return body_text


if __name__ == "__main__":
    main()
