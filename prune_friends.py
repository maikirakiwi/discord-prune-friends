#!/usr/bin/env python3
"""Scan Discord's Friends list through Chrome on macOS."""

import argparse
import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from urllib.parse import urlsplit

DISCORD = "https://discord.com"
FRIENDS = "/channels/@me"
DM_PATH = re.compile(r"/channels/@me/(\d+)")
ALL_FRIENDS = re.compile(r"^All Friends\s*[-–—:]\s*([\d,]+)$", re.IGNORECASE)
FRIEND_KEY = re.compile(r"people-list___\d+")
PEOPLE_LIST = '[data-list-id="people-list"]'
FRIEND_ROW = '[class*="peopleListItem_"]'
FRIEND_SEARCH = 'input[aria-label="Search"]'
DISCORD_EPOCH = datetime(2015, 1, 1, tzinfo=timezone.utc)
PROFILE = Path.home() / "Library/Application Support/Discord Prune Friends"
SCAN_DB = Path(__file__).resolve().with_name("dm-scans.sqlite3")
LEGACY_SCAN_DB = PROFILE / SCAN_DB.name


class CannotVerify(RuntimeError):
    """Discord did not show enough information to safely proceed."""


@dataclass(frozen=True)
class Friend:
    name: str
    key: str


class ScanCache:
    def __init__(self, db, account):
        self.db = db
        self.account = account
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS dm_scans (
                account TEXT NOT NULL,
                friend TEXT NOT NULL,
                latest_message TEXT NOT NULL,
                scanned_at TEXT NOT NULL,
                PRIMARY KEY (account, friend)
            )
        """)

    def latest(self, friend):
        row = self.db.execute(
            "SELECT latest_message FROM dm_scans WHERE account = ? AND friend = ?",
            (self.account, friend.key),
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def save(self, friend, latest):
        with self.db:
            self.db.execute("""
                INSERT INTO dm_scans (account, friend, latest_message, scanned_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (account, friend) DO UPDATE SET
                    latest_message = excluded.latest_message, scanned_at = excluded.scanned_at
            """, (self.account, friend.key, latest.isoformat(), datetime.now(timezone.utc).isoformat()))


def migrate_scan_db():
    if SCAN_DB.exists() or not LEGACY_SCAN_DB.is_file():
        return
    # SQLite's backup includes committed WAL data. Publish only the complete copy.
    with NamedTemporaryFile(dir=SCAN_DB.parent, prefix=f".{SCAN_DB.name}.") as temporary:
        with closing(sqlite3.connect(f"{LEGACY_SCAN_DB.as_uri()}?mode=ro", uri=True)) as old:
            with closing(sqlite3.connect(temporary.name)) as new:
                old.backup(new)
        try:
            SCAN_DB.hardlink_to(temporary.name)
        except FileExistsError:
            pass


def account_id(page, timeout_error):
    avatar = page.locator('[class*="panels_"] img[src*="/avatars/"]')
    try:
        src = avatar.first.get_attribute("src", timeout=2_000)
    except timeout_error:
        return None
    url = urlsplit(src or "")
    match = re.match(r"/avatars/(\d+)/", url.path)
    return match[1] if match and url.hostname == "cdn.discordapp.com" else None


def parse_cutoff(value):
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return datetime.combine(date.fromisoformat(value), time.min).astimezone()
        except (ValueError, OverflowError, OSError):
            pass
    raise argparse.ArgumentTypeError("enter a valid date in YYYY-MM-DD format")


def message_date(message_id: int) -> datetime:
    # Discord's rendered message IDs encode the message creation time.
    return DISCORD_EPOCH + timedelta(milliseconds=message_id >> 22)


def all_tab(page):
    return page.get_by_role("tab", name="All", exact=True).or_(
        page.get_by_role("button", name="All", exact=True)
    )


def open_friends(page):
    if urlsplit(page.url).path != FRIENDS:
        # Discord changes the route when the Friends row opens its DM.
        page.go_back(wait_until="domcontentloaded")
        if urlsplit(page.url).path != FRIENDS:
            page.goto(f"{DISCORD}{FRIENDS}", wait_until="domcontentloaded")
    tab = all_tab(page)
    if tab.get_attribute("aria-selected") != "true":
        tab.click()


def roster_pages(page, people):
    """Yield visible batches with overlap until the list stops advancing."""
    rows = people.locator(FRIEND_ROW)
    people.hover()
    height = people.bounding_box()["height"]
    page.mouse.wheel(0, -100_000)
    sleep(0.25)
    stagnant = 0
    previous = None
    while stagnant < 4:
        batch = []
        # Hold one snapshot of the nodes while Discord recycles row positions.
        for row in rows.element_handles():
            button = row.query_selector('[data-list-item-id^="people-list___"]')
            username = row.query_selector('[class*="username_"]')
            if button is None or username is None:
                continue
            key = button.get_attribute("data-list-item-id")
            label = (username.text_content() or "").strip()
            if not key or not FRIEND_KEY.fullmatch(key) or not label:
                raise CannotVerify("A Friends row is missing its name or stable ID.")
            batch.append(Friend(label, key))
        if batch != previous:
            yield batch
            previous, stagnant = batch, 0
        else:
            stagnant += 1
        page.mouse.wheel(0, max(1, int(height * 0.55)))
        sleep(0.22)


def read_roster(page):
    open_friends(page)
    heading = page.get_by_text(ALL_FRIENDS).first
    heading.wait_for()
    search = page.locator(FRIEND_SEARCH)
    if search.input_value():
        search.fill("")
    total_text = heading.inner_text().strip()
    total_match = ALL_FRIENDS.fullmatch(total_text)
    if not total_match:
        raise CannotVerify("Could not read Discord's All Friends count.")
    total = int(total_match[1].replace(",", ""))
    print(f"Reading the All Friends list ({total} friends)…", flush=True)
    if not total:
        return []
    found = {}
    for batch in roster_pages(page, page.locator(PEOPLE_LIST)):
        for friend in batch:
            found[friend.key] = friend
        if len(found) >= total:
            break
    # The virtual list also unmounts the heading while it is off screen.
    page.mouse.wheel(0, -100_000)
    if len(found) != total or heading.inner_text().strip() != total_text:
        raise CannotVerify(f"Read {len(found)} of {total} Friends rows. The list changed or stopped scrolling.")
    return list(found.values())


def find_friend_button(page, friend, timeout_error):
    people = page.locator(PEOPLE_LIST)
    button = people.locator(f'[data-list-item-id="{friend.key}"]')
    search = page.locator(FRIEND_SEARCH)
    open_friends(page)
    if not button.is_visible():
        search.fill(friend.name)
        try:
            button.wait_for(timeout=1_000)
        except timeout_error:
            # Search can miss a nickname or return too many rows to render at once.
            search.fill("")
            for batch in roster_pages(page, people):
                if any(item.key == friend.key for item in batch):
                    break
    button.wait_for()
    return button


def open_friend_dm(page, friend, timeout_error):
    find_friend_button(page, friend, timeout_error).click()
    page.wait_for_url(re.compile(r"https://discord\.com/channels/@me/\d+$"))


def newest_message(page, path):
    match = DM_PATH.fullmatch(path)
    if not match or urlsplit(page.url).path != path:
        raise CannotVerify("The expected direct message is not open.")
    timeline = page.locator('[data-list-id="chat-messages"]:visible')
    timeline.wait_for(timeout=10_000)
    scroller = timeline.locator(
        'xpath=ancestor::div[contains(concat(" ", normalize-space(@class)), " scroller_")][1]'
    )
    spacer = scroller.locator('[class*="scrollerSpacer_"]:visible')
    jump = page.get_by_text(re.compile(r"^Jump to Present$", re.I)).first
    if jump.is_visible():
        jump.click()
    scroller.hover()
    page.mouse.wheel(0, 100_000)

    deadline = monotonic() + 10
    stable_since = monotonic()
    previous = None
    while monotonic() < deadline:
        if urlsplit(page.url).path != path:
            raise CannotVerify("The active conversation changed during the scan.")
        if jump.is_visible():
            jump.click()
            previous = None
            continue
        viewport = scroller.bounding_box(timeout=1_000)
        bottom = spacer.bounding_box(timeout=1_000) if spacer.count() == 1 else None
        latest = None
        if viewport and bottom:
            scrolled_to_bottom = (
                viewport["y"] <= bottom["y"] + bottom["height"]
                <= viewport["y"] + viewport["height"] + 2
            )
        else:
            scrolled_to_bottom = False
        if scrolled_to_bottom:
            rows = timeline.locator('[id^="chat-messages-"]:visible')
            if rows.count():
                row_id = rows.last.get_attribute("id", timeout=1_000) or ""
                parts = re.fullmatch(rf"chat-messages-(?:{match[1]}-)?(\d+)", row_id)
                if not parts:
                    raise CannotVerify("Unexpected message row in the current conversation.")
                latest = int(parts[1])
        if latest is not None:
            if latest != previous:
                previous, stable_since = latest, monotonic()
            elif monotonic() - stable_since >= 0.8:
                return message_date(latest)
        else:
            previous = None
        sleep(0.15)
    raise CannotVerify("Empty DM or unable to verify the newest message at the bottom of the conversation.")


def scan(page, cutoff, timeout_error, cache, refresh):
    friends = read_roster(page)
    print(f"Scanning {len(friends)} friends. Cutoff: {cutoff.isoformat()}", flush=True)
    candidates = 0
    visited = set()
    skipped = 0
    reused = 0
    for index, friend in enumerate(friends, start=1):
        label = f"[{index}/{len(friends)}] {friend.name!r}"
        latest = None if refresh else cache.latest(friend)
        source = ""
        if latest is None:
            try:
                open_friend_dm(page, friend, timeout_error)
            except timeout_error:
                print(f"{label}: SKIP — could not open the DM from its Friends row.", flush=True)
                skipped += 1
                continue
            path = urlsplit(page.url).path
            if path in visited:
                raise CannotVerify("Two Friends rows opened the same DM. Restart to get a consistent list.")
            visited.add(path)
            try:
                latest = newest_message(page, path)
            except (CannotVerify, timeout_error) as error:
                reason = str(error) if isinstance(error, CannotVerify) else "message list or scroll area did not load"
                print(f"{label}: SKIP — {reason}", flush=True)
                skipped += 1
                continue
            cache.save(friend, latest)
        else:
            source = " (saved)"
            reused += 1
        if latest < cutoff:
            candidates += 1
        action = "CANDIDATE" if latest < cutoff else "KEEP"
        print(f"{label}: {action} — {latest.astimezone().isoformat(timespec='seconds')}{source}", flush=True)
    return candidates, skipped, reused


def remove_friend(page, candidate, timeout_error):
    stage = "find the Friends row"
    try:
        friend_button = find_friend_button(page, candidate, timeout_error)
        row = friend_button.locator('xpath=ancestor::*[contains(@class, "peopleListItem_")][1]')
        stage = "open More options on the Friends row"
        row.get_by_role("button", name=re.compile(r"^More options for ")).click()
        # Discord can leave the previous prompt visible during the next removal.
        title = f"Remove '{candidate.name}'"
        prompt = page.get_by_role("alertdialog", name=title, exact=True).or_(
            page.get_by_role("dialog", name=title, exact=True)
        )
        stage = "wait for an earlier prompt with the same name to clear"
        prompt.first.wait_for(state="hidden")
        stage = "select Remove Friend in the menu"
        page.get_by_role("menuitem", name="Remove Friend", exact=True).click()
        stage = "click Remove Friend in the confirmation prompt"
        confirm = prompt.get_by_role("button", name="Remove Friend", exact=True)
        confirm.click()
    except timeout_error as error:
        raise CannotVerify(f"timed out trying to {stage}") from error
    print(f"{candidate.name!r}: submitted Remove Friend.", flush=True)


def apply_saved(page, cutoff, timeout_error, cache):
    friends = read_roster(page)
    candidates = []
    missing = 0
    for friend in friends:
        latest = cache.latest(friend)
        if latest is None:
            missing += 1
        elif latest < cutoff:
            candidates.append((friend, latest))

    print(f"Apply from saved scans: {len(candidates)} candidates before {cutoff.isoformat()}, "
          f"{missing} skipped without a saved timestamp.", flush=True)
    failed = 0
    for candidate, latest in candidates:
        print(f"{candidate.name!r}: applying cleanup from saved timestamp "
              f"{latest.astimezone().isoformat(timespec='seconds')}.", flush=True)
        try:
            remove_friend(page, candidate, timeout_error)
        except CannotVerify as error:
            print(f"{candidate.name!r}: SKIP — {error}.", flush=True)
            failed += 1
            page.keyboard.press("Escape")
    if failed:
        print(f"Skipped {failed} candidates after Discord controls timed out.", flush=True)
    return missing + failed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", action="store_true", help="submit friend removals using saved timestamps")
    parser.add_argument("--before", type=parse_cutoff, default="2020-01-01", metavar="YYYY-MM-DD",
                        help="qualify DMs strictly before this local date (default: 2020-01-01)")
    modes.add_argument("--refresh", action="store_true", help="check every DM again in a dry run")
    args = parser.parse_args()
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError:
        parser.exit(1, "Install Playwright with: python3 -m pip install -r requirements.txt\n")

    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(PROFILE), channel="chrome", headless=False, viewport=None,
            )
            try:
                page = context.pages[0]
                page.set_default_timeout(6_000)
                page.goto(f"{DISCORD}{FRIENDS}", wait_until="domcontentloaded")
                print("Sign in if prompted, then open Friends in Discord. The script will start when All is visible.", flush=True)
                all_tab(page).wait_for(timeout=300_000)
                account = account_id(page, TimeoutError)
                if account is None:
                    if args.apply:
                        raise CannotVerify("Could not identify the Discord account to load its saved scans.")
                    print("Could not identify the Discord account. Scan results will be kept for this run only.", flush=True)
                else:
                    migrate_scan_db()
                with closing(sqlite3.connect(SCAN_DB if account else ":memory:")) as db:
                    cache = ScanCache(db, account or "current-run")
                    if args.apply:
                        skipped = apply_saved(page, args.before, TimeoutError, cache)
                    else:
                        candidates, skipped, reused = scan(page, args.before, TimeoutError, cache, args.refresh)
                        print(f"Scan complete: {candidates} candidates, {skipped} skipped, {reused} reused.", flush=True)
                        print("Dry run. Add --apply to the same command to remove qualifying friends.", flush=True)
                return 2 if skipped else 0
            finally:
                context.close()
    except (CannotVerify, Error, OSError, sqlite3.Error) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
