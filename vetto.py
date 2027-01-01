from __future__ import annotations

import argparse
import random
import re
import shutil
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


def extract_details_text(info_text: str) -> str:
    """Return Info panel text starting after the last Details heading, if present."""
    lines = info_text.splitlines()
    details_indices = [
        idx for idx, line in enumerate(lines) if line.strip() == "Details"
    ]
    if details_indices:
        return "\n".join(lines[details_indices[-1] + 1 :])
    return info_text


def has_exact_filename(info_text: str, expected_filename: str) -> bool:
    """Return True when expected_filename matches a full line in Details."""
    target_lower = expected_filename.strip().lower()
    details_text = extract_details_text(info_text)
    return any(
        line.strip().lower() == target_lower for line in details_text.splitlines()
    )


def resolve_backup_dir(image_dir: Path, backup_dir_path: str | None) -> Path:
    """Resolve backup_dir, defaulting to <image_dir>_backup beside image_dir."""
    if backup_dir_path is not None:
        return Path(backup_dir_path).expanduser().resolve()
    return image_dir.parent / f"{image_dir.name}_backup"


def move_to_backup(
    file_path: Path, backup_dir: Path, *, dry_run: bool = False
) -> tuple[str, str]:
    """Move file_path into backup_dir, returning (outcome, detail)."""
    dest_path = backup_dir / file_path.name
    if dest_path.exists() or dest_path.is_symlink():
        prefix = "would skip" if dry_run else "skipped"
        return "skipped", f"{prefix} (already exists: {dest_path})"

    if dry_run:
        return "would_move", f"would move -> {dest_path}"

    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(file_path), str(dest_path))
    except (OSError, shutil.Error) as exc:
        return "failed", f"move failed: {exc}"

    return "moved", f"moved -> {dest_path}"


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
        f'--remote-debugging-address={host} '
        f'--user-data-dir="{profile_dir}" --no-first-run'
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


def print_summary(
    total_files: int,
    missing_files: list[tuple[str, str]],
    *,
    moved_count: int = 0,
    skipped_files: list[tuple[str, str]] | None = None,
    move_failures: list[tuple[str, str]] | None = None,
    dry_run: bool = False,
) -> None:
    """Print backup verification totals, move outcomes, and missing filenames."""
    skipped = skipped_files or []
    failures = move_failures or []
    found_count = total_files - len(missing_files)

    print("\n--- Summary ---")
    print(f"{'Found:':<13}{found_count}")
    move_label = "Would move:" if dry_run else "Moved:"
    print(f"{move_label:<13}{moved_count}")
    if skipped:
        skip_label = "Would skip:" if dry_run else "Skipped:"
        print(f"{skip_label:<13}{len(skipped)}")
    if failures:
        print(f"{'Move failed:':<13}{len(failures)}")
    print(f"{'Missing:':<13}{len(missing_files)}")

    if skipped:
        heading = "\nFiles that would be skipped:" if dry_run else "\nSkipped files:"
        print(heading)
        for filename, detail in skipped:
            print(f"  - {filename} | {detail}")

    if failures:
        print("\nMove failures:")
        for filename, detail in failures:
            print(f"  - {filename} | {detail}")

    if missing_files:
        print("\nMissing files:")
        for filename, gp_ref in missing_files:
            print(f"  - {filename} | gp: {gp_ref}")


# --- CLI & verification flow (top-to-bottom) ---


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Verify whether local media files are backed up to Google Photos "
            "and move verified files to a backup directory."
        )
    )
    parser.add_argument(
        "image_dir",
        help="Path to the local directory containing media files.",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help=(
            "Directory to move verified files into "
            "(defaults to <image_dir>_backup beside the resolved image_dir)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Verify files and report what would be moved or skipped "
            "without creating the backup directory or moving files."
        ),
    )
    args = parser.parse_args(argv)
    check_folder(args.image_dir, args.backup_dir, dry_run=args.dry_run)


def check_folder(
    image_dir_path: str,
    backup_dir_path: str | None = None,
    *,
    dry_run: bool = False,
) -> None:
    """Verify media files in image_dir_path and move confirmed ones to backup_dir."""
    image_dir = Path(image_dir_path).expanduser().resolve()
    if not image_dir.is_dir():
        print(f"Error: '{image_dir_path}' is not a valid directory.")
        sys.exit(1)

    if backup_dir_path is not None and not backup_dir_path.strip():
        print("Error: --backup-dir cannot be empty.")
        sys.exit(1)

    backup_dir = resolve_backup_dir(image_dir, backup_dir_path)
    if backup_dir.exists() and not backup_dir.is_dir():
        print(f"Error: backup path '{backup_dir}' exists and is not a directory.")
        sys.exit(1)
    if backup_dir == image_dir:
        print(
            f"Error: backup directory cannot be the same as image_dir ('{image_dir}')."
        )
        sys.exit(1)

    files = collect_media_files(image_dir)
    if not files:
        print("No media files found in image_dir.")
        return

    mode = " (dry run)" if dry_run else ""
    print(f"Found {len(files)} media files to check{mode}...")
    print(f"Backup directory: {backup_dir}\n")

    missing: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    move_failures: list[tuple[str, str]] = []
    moved_count = 0

    try:
        with open_photos_tab() as page:
            for idx, file_path in enumerate(files, 1):
                found, gp_ref = check_media_file(page, file_path)
                if found:
                    outcome, move_detail = move_to_backup(
                        file_path, backup_dir, dry_run=dry_run
                    )
                    if outcome in {"moved", "would_move"}:
                        moved_count += 1
                    elif outcome == "skipped":
                        skipped.append((file_path.name, move_detail))
                    else:
                        move_failures.append((file_path.name, move_detail))
                    print(
                        f"[{idx}/{len(files)}] FOUND: {file_path.name} "
                        f"| gp: {gp_ref} | {move_detail}"
                    )
                else:
                    missing.append((file_path.name, gp_ref))
                    print(
                        f"[{idx}/{len(files)}] MISSING: {file_path.name} "
                        f"| gp: {gp_ref}"
                    )

                if idx < len(files):
                    time.sleep(random.uniform(*JITTER_RANGE_SECONDS))
    except BrowserConnectionError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    print_summary(
        len(files),
        missing,
        moved_count=moved_count,
        skipped_files=skipped,
        move_failures=move_failures,
        dry_run=dry_run,
    )
    if move_failures:
        sys.exit(1)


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

    for photo_id, href in results.items():
        item_url = urllib.parse.urljoin(PHOTOS_BASE_URL, href)
        page.goto(item_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        time.sleep(random.uniform(*JITTER_RANGE_SECONDS))

        info_text = read_photo_info_text(page, expected_filename)
        if has_exact_filename(info_text, expected_filename):
            return True, f"{photo_id} (exact filename)"

        found_names = ANY_FILENAME_RE.findall(extract_details_text(info_text))
        detail = ", ".join(dict.fromkeys(found_names)) or "no filename visible"
        print(f"### NO MATCH ({photo_id}): saw [{detail}]")

    if results:
        return False, ", ".join(results.keys())
    return False, "N/A (no matching filename found)"


def read_photo_info_text(page: Page, target_name: str) -> str:
    """Ensure the Info panel is open and return body text once metadata is readable."""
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
        details_text = extract_details_text(body_text)
        has_target = has_exact_filename(body_text, target_name)
        has_any_filename = details.count() > 0 and ANY_FILENAME_RE.search(details_text)
        if has_target or has_any_filename:
            return body_text

    return body_text


if __name__ == "__main__":
    main()
