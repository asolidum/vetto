from __future__ import annotations

import argparse
import random
import sys
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import Page, Route

MEDIA_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".heic", ".webp", ".gif", ".mp4", ".mov"}
)
CDP_URL = "http://127.0.0.1:9222"
DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / "chrome-cdp-profile"
PHOTOS_SEARCH_URL = "https://photos.google.com/search/{query}"

PAGE_TIMEOUT_MS = 15_000
RESULT_WAIT_SECONDS = 1.5
JITTER_RANGE_SECONDS = (1.0, 2.0)
MISSING_INDICATORS = ("No results", "Try another search")

CHROME_BINARIES = {
    "win32": '& "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"',
    "darwin": "/Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome",
}
DEFAULT_CHROME_BINARY = "google-chrome"


class BrowserConnectionError(RuntimeError):
    """Raised when Vetto cannot attach to a running Chrome CDP session."""


def get_chrome_launch_command(
    profile_dir: Path = DEFAULT_PROFILE_DIR, platform: str = sys.platform
) -> str:
    """Return the OS-appropriate command to start Chrome with CDP enabled."""
    chrome_cmd = CHROME_BINARIES.get(platform, DEFAULT_CHROME_BINARY)
    return (
        f"{chrome_cmd} --remote-debugging-port=9222 "
        f'--remote-debugging-address=127.0.0.1 --user-data-dir="{profile_dir}" --no-first-run'
    )


def block_media(route: Route) -> None:
    """Abort only image/video payloads while letting UI styles and scripts load."""
    request = route.request
    if request.resource_type in {"stylesheet", "script", "font", "xhr", "fetch", "document"}:
        route.continue_()
        return

    should_block = (
        request.resource_type == "media"
        or "lh3.googleusercontent.com/pw/" in request.url
        or "video-downloads.googleusercontent.com" in request.url
    )
    if should_block:
        route.abort()
    else:
        route.continue_()


def collect_media_files(folder: Path) -> list[str]:
    """Return sorted media filenames directly inside ``folder``."""
    return sorted(
        entry.name
        for entry in folder.iterdir()
        if entry.is_file() and entry.suffix.lower() in MEDIA_EXTENSIONS
    )


def is_missing_in_results(body_text: str) -> bool:
    """Return True when the Google Photos search page indicates no matches."""
    return any(indicator in body_text for indicator in MISSING_INDICATORS)


@contextmanager
def open_photos_tab(cdp_url: str = CDP_URL) -> Iterator[Page]:
    """Attach to an existing Chrome CDP session and yield a media-blocked tab."""
    from playwright.sync_api import Error as PlaywrightError, sync_playwright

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
            # Close only the temporary tab; leave the user's Chrome window running.
            page.close()


def check_media_file(page: Page, filename: str) -> bool:
    """Search Google Photos for ``filename`` and return True if found."""
    encoded_name = urllib.parse.quote(filename)
    url = PHOTOS_SEARCH_URL.format(query=encoded_name)
    page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)

    # Allow search results or the empty-state text to render.
    time.sleep(RESULT_WAIT_SECONDS)
    body_text = page.inner_text("body")
    return not is_missing_in_results(body_text)


def print_summary(total_files: int, missing_files: list[str]) -> None:
    """Print backup verification totals and any missing filenames."""
    print("\n--- Summary ---")
    print(f"Found:   {total_files - len(missing_files)}")
    print(f"Missing: {len(missing_files)}")
    if not missing_files:
        return

    print("\nMissing files:")
    for filename in missing_files:
        print(f"  - {filename}")


def check_folder(folder_path: str) -> None:
    """Verify whether media files in ``folder_path`` appear in Google Photos."""
    folder = Path(folder_path)
    if not folder.is_dir():
        print(f"Error: '{folder_path}' is not a valid directory.")
        sys.exit(1)

    files = collect_media_files(folder)
    if not files:
        print("No media files found in folder.")
        return

    print(f"Found {len(files)} media files to check...\n")
    missing: list[str] = []

    try:
        with open_photos_tab() as page:
            for idx, filename in enumerate(files, 1):
                found = check_media_file(page, filename)
                status = "FOUND" if found else "MISSING"
                if not found:
                    missing.append(filename)

                print(f"[{idx}/{len(files)}] {status}: {filename}")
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
    parser.add_argument("folder", help="Path to the local folder containing media files.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    check_folder(args.folder)


if __name__ == "__main__":
    main()
