#!/usr/bin/env python3
"""
Texts each new Commish Bot recap or preview into an iMessage chat, from a Mac signed into Messages.

Apple has no iMessage API, so this runs on a Mac (on a schedule, via launchd) rather than on GitHub or
the site's server. It checks the live site's /api/news and texts new posts through the Messages app: a gameweek's recap and the
next gameweek's preview go out together in one message, as soon as both are on the site. Sent posts
are remembered in a state file.

    python3 imessage_notify.py --to you@icloud.com            # send whatever is new to one person
    python3 imessage_notify.py --chat "League Chat"           # ...or to a named group chat
    python3 imessage_notify.py --to you@icloud.com --test     # send the newest post now, as a test
    python3 imessage_notify.py --to you@icloud.com --dry-run  # show what would be sent

    python3 imessage_notify.py --chat "League Chat" --install # run every 15 minutes from now on
    python3 imessage_notify.py --uninstall                    # stop

--install copies this script to ~/Library/Application Support/league-hub-imessage/ (background jobs
can't read files on the Desktop) and registers a launchd job that runs it every 15 minutes and when
you log in, logging to ~/Library/Logs/league-hub-imessage.log. Run --install again to change the
recipient, or after editing this script.

A recap waits for its preview (they're normally published together). If one half of the pair hasn't
appeared PAIR_WAIT after the other, or by the next gameweek's kickoff, the half that exists goes out
alone. The first run only records the posts already published, so the chat doesn't get the archive.
If the Mac was asleep for a while, posts that are out of date by the time it wakes are skipped
rather than sent: a preview once its gameweek has kicked off, a recap once a newer one exists,
and anything published more than MAX_AGE ago.

Standard library only, so it runs on macOS's built-in /usr/bin/python3 (3.8).
"""

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_SITE = "https://gentlemens-league-hub.vercel.app"
APP_DIR = Path.home() / "Library" / "Application Support" / "league-hub-imessage"
DEFAULT_STATE = APP_DIR / "sent.json"
JOB_LABEL = "com.leaguehub.imessage-notify"
JOB_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{JOB_LABEL}.plist"
JOB_LOG = Path.home() / "Library" / "Logs" / "league-hub-imessage.log"
JOB_INTERVAL_SECONDS = 15 * 60
MAX_AGE = timedelta(days=3)
PAIR_WAIT = timedelta(hours=24)
LAST_GW = 38

# Sends argv[1] either to the chat named argv[3] (argv[2] = "chat") or to the iMessage address argv[3].
# Text goes in as an argument, never spliced into the script, so quotes in a headline can't break it.
SEND_SCRIPT = """
on run argv
    set msg to item 1 of argv
    set targetKind to item 2 of argv
    set target to item 3 of argv
    tell application "Messages"
        if targetKind is "chat" then
            set matches to (every chat whose name is target)
            if (count of matches) is 0 then error "No Messages chat is named \\"" & target & "\\"."
            if (count of matches) > 1 then error "More than one Messages chat is named \\"" & target & "\\"."
            send msg to item 1 of matches
        else
            set svc to first account whose service type is iMessage
            send msg to participant target of svc
        end if
    end tell
end run
"""


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "league-hub-imessage-notify"})
    with urllib.request.urlopen(req, timeout=30) as res:
        return res.read()


def gameweek_starts(site: str) -> Dict[int, datetime]:
    """Each gameweek's start from the site's data.js ({} if it can't be read; the other staleness
    rules still apply)."""
    try:
        text = fetch(f"{site}/data.js").decode("utf-8")
        i = text.index("{", text.index("gameweekDates:"))
        depth = 0
        for j in range(i, len(text)):
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            if depth == 0:
                break
        dates = json.loads(text[i:j + 1])
        return {int(gw): datetime.fromisoformat(d["start"]) for gw, d in dates.items()}
    except Exception as e:
        print(f"Warning: couldn't read gameweek dates: {e}")
        return {}


def stale_reason(post: Dict[str, Any], posts: List[Dict[str, Any]], starts: Dict[int, datetime], now: datetime) -> Optional[str]:
    """Why a post is too old to be worth texting, or None if it's still news."""
    if now - datetime.fromisoformat(post["published"]) > MAX_AGE:
        return f"published more than {MAX_AGE.days} days ago"
    if any(p["kind"] == post["kind"] and p["gameweek"] > post["gameweek"] for p in posts):
        return f"a newer {post['kind']} is out"
    start = starts.get(post["gameweek"])
    if post["kind"] == "preview" and start and now >= start:
        return f"gameweek {post['gameweek']} has kicked off"
    return None


def message(posts: List[Dict[str, Any]], site: str) -> str:
    """One text for a recap, a preview, or a recap and the next gameweek's preview together."""
    def entry(post: Dict[str, Any]) -> str:
        kind = "Recap" if post["kind"] == "recap" else "Preview"
        return f"GW {post['gameweek']} {kind}: {post['title']}\n{site}/#news/{post['slug']}"
    head = "📰 New from Commish Bot" if len(posts) > 1 else "📰"
    if len(posts) == 1:
        return f"{head} {entry(posts[0])}"
    return head + "\n\n" + "\n\n".join(entry(p) for p in posts)


def pair_key(post: Dict[str, Any]) -> int:
    """Gameweek N's recap pairs with gameweek N+1's preview; both are keyed N (GW 1's preview is 0)."""
    return post["gameweek"] if post["kind"] == "recap" else post["gameweek"] - 1


def plan(posts: List[Dict[str, Any]], sent: List[str], starts: Dict[int, datetime], now: datetime):
    """What to do with each unsent post: yields ("send", [posts]), ("skip", post, reason) and
    ("wait", [posts], reason), pair by pair, oldest first."""
    by_slot = {(p["gameweek"], p["kind"]): p for p in posts}
    keys = sorted({pair_key(p) for p in posts if p["slug"] not in sent})
    for n in keys:
        recap, preview = by_slot.get((n, "recap")), by_slot.get((n + 1, "preview"))
        fresh = []
        for post in (recap, preview):
            if not post or post["slug"] in sent:
                continue
            reason = stale_reason(post, posts, starts, now)
            if reason:
                yield ("skip", post, reason)
            else:
                fresh.append(post)
        if not fresh:
            continue
        # The pair is complete once each half is on the site (sent or not), or isn't coming at all.
        complete = (recap or n == 0) and (preview or n + 1 > LAST_GW)
        if complete:
            yield ("send", fresh)
            continue
        deadline = min(datetime.fromisoformat(p["published"]) for p in fresh) + PAIR_WAIT
        kickoff = starts.get(n + 1)
        if kickoff:
            deadline = min(deadline, kickoff)
        missing = f"GW {n} recap" if not recap else f"GW {n + 1} preview"
        if now >= deadline:
            yield ("send", fresh)
        else:
            yield ("wait", fresh, f"waiting for the {missing} until {deadline.astimezone():%a %d %b %H:%M}")


def send(text: str, to: Optional[str], chat: Optional[str]) -> None:
    kind, target = ("chat", chat) if chat else ("participant", to)
    result = subprocess.run(["osascript", "-", text, kind, target], input=SEND_SCRIPT, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"osascript exited with {result.returncode}")


def _launchctl(*args: str, check: bool = True) -> None:
    subprocess.run(["launchctl", *args], check=check, capture_output=True)


def install(target_args: List[str]) -> None:
    """Copy this script out of the repo and run it every JOB_INTERVAL_SECONDS with target_args."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    script = APP_DIR / "imessage_notify.py"
    shutil.copy2(Path(__file__).resolve(), script)
    JOB_PLIST.parent.mkdir(parents=True, exist_ok=True)
    JOB_LOG.parent.mkdir(parents=True, exist_ok=True)
    with JOB_PLIST.open("wb") as f:
        plistlib.dump({
            "Label": JOB_LABEL,
            "ProgramArguments": ["/usr/bin/python3", str(script), *target_args],
            "StartInterval": JOB_INTERVAL_SECONDS,
            "RunAtLoad": True,
            "StandardOutPath": str(JOB_LOG),
            "StandardErrorPath": str(JOB_LOG),
            "EnvironmentVariables": {"PYTHONIOENCODING": "utf-8"},
        }, f)
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{JOB_LABEL}", check=False)  # replace an earlier install
    _launchctl("bootstrap", domain, str(JOB_PLIST))
    print(f"Installed: runs every {JOB_INTERVAL_SECONDS // 60} minutes as {' '.join(target_args)}. Log: {JOB_LOG}")


def uninstall() -> None:
    _launchctl("bootout", f"gui/{os.getuid()}/{JOB_LABEL}", check=False)
    JOB_PLIST.unlink(missing_ok=True)
    print(f"Uninstalled. The record of sent posts stays in {DEFAULT_STATE}.")


def load_state(path: Path) -> Optional[List[str]]:
    try:
        return json.loads(path.read_text())["sent"]
    except FileNotFoundError:
        return None


def save_state(path: Path, sent: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"sent": sorted(set(sent))}, indent=2))
    tmp.replace(path)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Text new League Hub news posts into an iMessage chat.")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--to", help="an iMessage address (email or phone number) to send to")
    target.add_argument("--chat", help="the name of a Messages group chat to send to")
    parser.add_argument("--site", default=DEFAULT_SITE, help=f"the League Hub's address (default {DEFAULT_SITE})")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE, help="where sent posts are remembered")
    parser.add_argument("--test", action="store_true", help="send the newest post now, whether or not it was sent before")
    parser.add_argument("--dry-run", action="store_true", help="show what would be sent, without sending")
    parser.add_argument("--install", action="store_true", help="run every 15 minutes in the background with these settings")
    parser.add_argument("--uninstall", action="store_true", help="stop the background job")
    args = parser.parse_args(argv)
    site = args.site.rstrip("/")
    if args.uninstall:
        uninstall()
        return 0
    if not (args.to or args.chat):
        parser.error("say who to send to, with --to or --chat")
    if args.install:
        install((["--to", args.to] if args.to else ["--chat", args.chat]) + ["--site", site])
        return 0
    now = datetime.now(timezone.utc)
    print(f"[{now.astimezone():%Y-%m-%d %H:%M}] Checking {site} for news")

    posts = json.loads(fetch(f"{site}/api/news"))["posts"]
    if not posts:
        print("No posts yet.")
        return 0

    if args.test:
        newest = posts[0]
        partner = next((p for p in posts if p is not newest and pair_key(p) == pair_key(newest)), None)
        text = message(sorted([newest] + ([partner] if partner else []), key=lambda p: p["kind"] != "recap"), site)
        print("Test message:\n" + text)
        if not args.dry_run:
            send(text, args.to, args.chat)
            print("Sent.")
        return 0

    sent = load_state(args.state)
    if sent is None:
        # First run: everything already published counts as sent.
        if not args.dry_run:
            save_state(args.state, [p["slug"] for p in posts])
        print(f"First run: recorded {len(posts)} existing posts as already sent. New posts will be texted from now on.")
        return 0

    if not any(p["slug"] not in sent for p in posts):
        print("Nothing new.")
        return 0
    failures = 0
    for step in plan(posts, sent, gameweek_starts(site), now):
        action = step[0]
        if action == "wait":
            print(f"Holding {', '.join(p['slug'] for p in step[1])}: {step[2]}")
            continue
        if action == "skip":
            done = [step[1]]
            print(f"Skipping {step[1]['slug']}: {step[2]}")
        else:
            done = step[1]
            text = message(done, site)
            print(f"{'Would send' if args.dry_run else 'Sending'} {', '.join(p['slug'] for p in done)}:\n{text}")
            if not args.dry_run:
                try:
                    send(text, args.to, args.chat)
                except Exception as e:
                    failures += 1
                    print(f"  FAILED: {e}")  # not recorded, so the next run tries again
                    continue
        if not args.dry_run:
            sent.extend(p["slug"] for p in done)
            save_state(args.state, sent)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
