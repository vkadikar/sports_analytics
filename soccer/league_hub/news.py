"""
Commish Bot's News page: weekly recaps and previews, written once and cached as markdown files.

Each post is news/gw<NN>-<kind>.md, where kind is "recap" (a finished gameweek) or "preview"
(the next one, written before it starts). A file starts with a frontmatter block:

    ---
    kind: recap
    gameweek: 8
    title: The headline
    published: 2026-10-27T08:30:00-04:00
    model: gemini-3.8-flash
    ---
    Markdown body...

Posts are only ever generated when their file is missing, so a published post never changes
unless someone edits or deletes the file (delete it, or pass --force, to have it rewritten).

Run it from the repo root:

    python3 soccer/league_hub/news.py              # sync, then write whatever is missing
    python3 soccer/league_hub/news.py --dry-run    # show what would be written
    python3 soccer/league_hub/news.py --recap 3 --force

The scheduled GitHub Action (.github/workflows/league-news.yml) runs the first form daily and
commits any new posts, which redeploys the site.
"""

import argparse
import base64
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
SOCCER_DIR = BASE_DIR.parent
NEWS_DIR = BASE_DIR / "news"
LEAGUE_TZ = ZoneInfo("America/New_York")

for path in (SOCCER_DIR.parent, SOCCER_DIR, BASE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

KINDS = ("recap", "preview")

# The recap and preview playbooks take several rounds of tool calls, more than a chat reply needs.
NEWS_MAX_TOOL_TURNS = 20
# Anything shorter than this is the bot failing or bailing out, not a post worth caching.
MIN_BODY_CHARS = 600

PUBLISHING_NOTE = (
    "This goes straight onto the league hub's News page: nobody is chatting with you. Don't ask "
    "questions, offer follow-ups, or mention tools, skills, or data sources. Your reply must start "
    "with a single `# ` headline line (the post's title, no gameweek number needed), then the "
    "write-up using `##` section headers."
)


# The Fantrax tools only know each gameweek's head-to-head league matchups. The two cups are separate
# pairings scored on the same gameweek totals, so their fixtures, tables and brackets come from
# sync_data, worked out from the results up to the post's point in time.
CUPS = [
    {
        "name": "Champions League",
        "schedule": "CL_SCHEDULE_DEFS",
        "rounds": "CL_ROUNDS",
        "fixtures": "cl_fixtures",
        "ties": "cl_ties",
        "rules": (
            "Six clubs each play the other five once, one matchday per group-stage gameweek, using that "
            "gameweek's scores (a separate pairing from the league matchup). A win is 3 points and a draw 1, "
            "ranked on points, then points for. The top four go through to two-legged semi-finals on "
            "aggregate (1st v 4th, 2nd v 3rd), then a one-leg final."
        ),
    },
    {
        "name": "Lingineni Cup",
        "schedule": "LINGINENI_SCHEDULE_DEFS",
        "rounds": "LINGINENI_ROUNDS",
        "fixtures": "cup_fixtures",
        "ties": "cup_ties",
        "rules": (
            "Single elimination, using that gameweek's scores (a separate pairing from the league matchup): "
            "the higher score goes through, on aggregate in two-legged ties. Clubs entered by last season's "
            "finish: the bottom four in Round 1, the next six in Round 2, and the top four with byes to the "
            "quarter-finals."
        ),
    },
]


def _num(x: float) -> str:
    return f"{x:g}"


def _club(sd, team: str) -> str:
    """"Team (Manager)", or a placeholder such as "Winner QF1" marked as undecided."""
    meta = sd.TEAM_MANAGER_MAP.get(team)
    return f"{team} ({meta['manager']})" if meta else f"{team} (not decided yet)"


def _tie_gws(schedule: Dict[int, List[Dict[str, Any]]]) -> Dict[str, List[int]]:
    gws: Dict[str, List[int]] = {}
    for gw in sorted(schedule):
        for m in schedule[gw]:
            if "tie" in m:
                gws.setdefault(m["tie"], []).append(gw)
    return gws


def _tie_line(sd, tie: Dict[str, Any], gws: List[int], trophy: str = "") -> str:
    """One knockout tie: who, when, and its result or aggregate so far. `trophy` names the cup for its final."""
    home = _club(sd, tie["home"]) + (" (bye to this round)" if tie["homeBye"] else "")
    away = _club(sd, tie["away"])
    two_legs = len(gws) > 1
    if not tie["legs"]:
        return f"{home} vs {away}, GW {' & '.join(map(str, gws))}" + (" (two legs, on aggregate)" if two_legs else "")
    score = f"{home} {_num(tie['homeScore'])} - {_num(tie['awayScore'])} {away}"
    if two_legs:
        legs = "; ".join(f"GW {l['gw']} {_num(l['homeScore'])} - {_num(l['awayScore'])}" for l in tie["legs"])
        score += f" on aggregate ({legs}, in the same order)"
    if tie["winner"]:
        return f"{score}: {tie['winner']} {'won the ' + trophy if trophy else 'went through'}"
    if tie["level"]:
        return f"{score}: level, waiting on a commissioners' ruling (the bylaws have no tiebreak)"
    return f"{score}, second leg in GW {gws[-1]}"


def _final_tie(sd, cup: Dict[str, Any]) -> str:
    return getattr(sd, cup["rounds"])[-1]["matches"][-1]


def _knockout_line(sd, cup: Dict[str, Any], state: Dict[str, Any], tie_id: str) -> str:
    tie_gws = _tie_gws(getattr(sd, cup["schedule"]))
    trophy = cup["name"] if tie_id == _final_tie(sd, cup) else ""
    return _tie_line(sd, state[cup["ties"]][tie_id], tie_gws[tie_id], trophy)


def _fixture_lines(sd, gw: int, cup: Dict[str, Any], state: Dict[str, Any], score_of, played: bool) -> List[str]:
    lines = []
    for m in state[cup["fixtures"]].get(gw, []):
        if "tie" in m:
            lines.append(f"- {m['stage']}: {_knockout_line(sd, cup, state, m['tie'])}")
        else:
            home, away = _club(sd, m["homeTeam"]), _club(sd, m["awayTeam"])
            score = f"{_num(score_of(gw, m['homeTeam']) or 0)} - {_num(score_of(gw, m['awayTeam']) or 0)}" if played else "vs"
            lines.append(f"- {m['stage']}: {home} {score} {away}")
    return lines


def _standings_lines(sd, cup: Dict[str, Any], state: Dict[str, Any], as_of: int) -> List[str]:
    """The CL group table (up to the end of the group stage) and/or the knockout bracket."""
    lines = []
    group_gws = [g for g, ms in sd.CL_SCHEDULE_DEFS.items() if "tie" not in ms[0]]
    if cup["name"] == "Champions League" and as_of <= max(group_gws):
        left = [g for g in group_gws if g > as_of]
        lines.append(f"Group table after GW {as_of} (group matchdays: GW {', '.join(map(str, group_gws))}; "
                     + (f"still to play: GW {', '.join(map(str, left))}" if left else "group stage finished") + "):")
        for r in state["cl_group_table"]:
            played = r["w"] + r["d"] + r["l"]
            lines.append(f"{r['pos']}. {_club(sd, r['team'])}: P{played} W{r['w']} D{r['d']} L{r['l']}, "
                         f"{r['pts']} pts, {_num(r['pf'])} for, {_num(r['pa'])} against")
        if not state["cl_group_done"]:
            return lines
    lines.append(f"Knockout bracket after GW {as_of}:")
    for rnd in getattr(sd, cup["rounds"]):
        lines.append(f"{rnd.get('round') or rnd.get('name')}:")
        lines += [f"- {_knockout_line(sd, cup, state, t)}" for t in rnd["matches"]]
    return lines


def cup_briefing(gw: int, kind: str, gameweek_matchups: Dict[Any, List[Dict[str, Any]]]) -> str:
    """Prompt text covering both cups for a post: this gameweek's cup fixtures or results, where each
    cup stands, and (in a recap) next gameweek's cup fixtures. Empty in a week with no cup action.
    Everything is as of the post's point in time: after gameweek `gw` for a recap, before it for a preview."""
    import sync_data as sd

    recap = kind == "recap"
    as_of = gw if recap else gw - 1
    scores: Dict[tuple, float] = {}
    for week, fixtures in gameweek_matchups.items():
        if int(week) > as_of:
            continue
        for m in fixtures:
            if m.get("competition") == "league" and m.get("status") == "Final":
                scores[(int(week), m["homeTeam"])] = m["homeScore"]
                scores[(int(week), m["awayTeam"])] = m["awayScore"]
    completed = sorted({week for week, _ in scores})

    def score_of(week: int, team: str):
        return scores.get((week, team))

    state = sd.resolve_tournaments(completed, lambda week: "Final" if week in completed else "Scheduled", score_of)

    sections = []
    for cup in CUPS:
        schedule = getattr(sd, cup["schedule"])
        name = cup["name"]
        if gw in schedule:
            fixtures = _fixture_lines(sd, gw, cup, state, score_of, played=recap)
            standings = _standings_lines(sd, cup, state, as_of)
            if recap:
                ask = (f"Give it its own `## {name}` section after the results (Champions League before Lingineni Cup): "
                       f"every {name} result this gameweek with the key players on each side, then where the "
                       f"competition stands now: who's in the running, who went through or out, and who they "
                       f"meet next.")
            else:
                ask = (f"Give it its own `## {name}` section after the match of the week (Champions League before "
                       f"Lingineni Cup): a pick for every {name} fixture this gameweek (in a second leg, who goes "
                       f"through on aggregate) with each side's key player, then where the competition stands "
                       f"going in and what's riding on this round.")
            sections.append(
                f"This gameweek {'had' if recap else 'has'} {name} fixtures. {cup['rules']} {ask} Take the "
                f"{name}'s fixtures, results, table and bracket only from here, and don't call a club through "
                f"or out unless it says so here.\n\n{name} fixtures in GW {gw}:\n" + "\n".join(fixtures)
                + "\n\n" + "\n".join(standings)
            )
        elif recap and gw + 1 in schedule:
            fixtures = _fixture_lines(sd, gw + 1, cup, state, score_of, played=False)
            sections.append(
                f"The {name} is back in GW {gw + 1}. {cup['rules']} Give its fixtures a line or two in "
                f"\"Looking ahead\", taken only from here:\n" + "\n".join(fixtures)
            )
    return "".join("\n\n" + s for s in sections)


def recap_prompt(gw: int, gameweek_matchups: Dict[Any, List[Dict[str, Any]]]) -> str:
    return (
        f"Write the weekly recap for gameweek {gw}, using the `gameweek_recap` skill.\n\n"
        f"Write it as if it's the morning after gameweek {gw} finished. The tools may return data "
        f"from later gameweeks: ignore all of it. Use get_standings(through_week={gw}) for the table, "
        f"and work out form and season averages from get_weekly_scores rows up to week {gw} only "
        f"(get_form_table covers the whole season so far, so only use it if {gw} is the latest "
        f"played week). For \"Looking ahead\", use get_matchups({gw + 1}) for the fixtures and don't "
        f"mention how they turned out." + cup_briefing(gw, "recap", gameweek_matchups) + "\n\n" + PUBLISHING_NOTE
    )


def preview_prompt(gw: int, gameweek_matchups: Dict[Any, List[Dict[str, Any]]]) -> str:
    fixtures = gameweek_matchups.get(gw) or gameweek_matchups.get(str(gw)) or []
    # Rewriting the preview of a gameweek that has already started (news.py --preview N --force): the
    # tools default to the season so far, so steer them back to what was known before kickoff.
    backfill = any(m.get("status") in ("Live", "Final") for m in fixtures)
    looking_back = (
        f" Write it as if gameweek {gw} hasn't kicked off yet. The tools return data from gameweek {gw} "
        f"and later too: ignore all of it, and never mention how gameweek {gw} turned out. Use "
        f"get_standings(through_week={gw - 1}) for the table, work out form and season averages from "
        f"get_weekly_scores rows up to week {gw - 1} only (not get_form_table), count only "
        f"get_head_to_head meetings before week {gw}, and for players' season points use "
        f"get_player_stats(names, to_week={gw - 1}) instead of get_squad, whose totals include later weeks."
    ) if backfill else ""
    return (
        f"Write the preview of gameweek {gw}, using the `gameweek_preview` skill. "
        f"Gameweek {gw - 1} is the latest finished week." + looking_back
        + cup_briefing(gw, "preview", gameweek_matchups) + "\n\n" + PUBLISHING_NOTE
    )


def post_path(gw: int, kind: str) -> Path:
    return NEWS_DIR / f"gw{gw:02d}-{kind}.md"


def _parse(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    meta: Dict[str, str] = {}
    body = text
    if text.startswith("---"):
        header, _, body = text[3:].partition("\n---")
        for line in header.strip().splitlines():
            key, sep, value = line.partition(":")
            if sep:
                meta[key.strip()] = value.strip()
    return {
        "slug": path.stem,
        "kind": meta.get("kind", "recap"),
        "gameweek": int(meta.get("gameweek", 0)),
        "title": meta.get("title", ""),
        "published": meta.get("published", ""),
        "body": body.strip(),
    }


def list_posts() -> List[Dict[str, Any]]:
    """Every cached post, newest first: later gameweeks first, and a week's recap before its preview."""
    posts = [_parse(p) for p in NEWS_DIR.glob("gw*.md")]
    return sorted(posts, key=lambda p: (p["gameweek"], p["kind"] == "recap"), reverse=True)


def _final_text(steps: List[Dict[str, Any]]) -> str:
    """The bot's reply after its last tool call; anything it said before that was thinking aloud."""
    last_tool = max((i for i, s in enumerate(steps) if s["type"] in ("tool_call", "tool_result")), default=-1)
    return "".join(s["text"] for s in steps[last_tool + 1:] if s["type"] == "message").strip()


def _split_title(text: str) -> tuple[str, str]:
    """Pulls the leading `# headline` off the reply."""
    first, _, rest = text.partition("\n")
    if first.startswith("# "):
        return first[2:].strip().strip("*"), rest.strip()
    return "", text


def generate_post(agent, gw: int, kind: str, matchups: Dict[Any, List[Dict[str, Any]]]) -> Path:
    """Has Commish Bot write one post and saves it. Raises rather than saving a reply that looks broken."""
    prompt = recap_prompt(gw, matchups) if kind == "recap" else preview_prompt(gw, matchups)
    text = _final_text(agent.run(prompt))
    title, body = _split_title(text)
    if len(body) < MIN_BODY_CHARS:
        raise RuntimeError(f"GW {gw} {kind}: reply too short to publish ({len(body)} chars): {text[:300]!r}")
    if not title:
        title = f"Gameweek {gw} {kind}"

    published = datetime.now(LEAGUE_TZ).replace(microsecond=0).isoformat()
    header = f"---\nkind: {kind}\ngameweek: {gw}\ntitle: {title}\npublished: {published}\nmodel: {agent.model}\n---\n\n"
    path = post_path(gw, kind)
    NEWS_DIR.mkdir(exist_ok=True)
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(header + body + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def due_posts(completed_gws: List[int], gameweek_dates: Dict[Any, Dict[str, str]], now: datetime) -> List[tuple[int, str]]:
    """(gameweek, kind) for every post that should exist by now but doesn't: a recap for each
    finished gameweek, and a preview of the next one if it hasn't kicked off yet."""
    due = [(gw, "recap") for gw in sorted(completed_gws) if not post_path(gw, "recap").exists()]
    upcoming = max(completed_gws, default=0) + 1
    dates = gameweek_dates.get(upcoming) or gameweek_dates.get(str(upcoming))
    if upcoming <= 38 and dates and now < datetime.fromisoformat(dates["start"]) and not post_path(upcoming, "preview").exists():
        due.append((upcoming, "preview"))
    return due


def _install_cookie_from_env() -> None:
    """Same as app.py: hosted runs (the GitHub Action) pass the Fantrax cookie base64-encoded."""
    if os.getenv("FANTRAX_COOKIE_B64") and not os.getenv("FANTRAX_COOKIE_PATH"):
        cookie_file = Path(tempfile.gettempdir()) / "fantraxloggedin.cookie"
        cookie_file.write_bytes(base64.b64decode("".join(os.environ["FANTRAX_COOKIE_B64"].split()), validate=True))
        os.environ["FANTRAX_COOKIE_PATH"] = str(cookie_file)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Write Commish Bot's missing recaps and previews.")
    parser.add_argument("--recap", type=int, nargs="*", metavar="GW", help="only these recaps")
    parser.add_argument("--preview", type=int, nargs="*", metavar="GW", help="only these previews")
    parser.add_argument("--force", action="store_true", help="rewrite the posts named by --recap/--preview even if cached")
    parser.add_argument("--dry-run", action="store_true", help="list what would be written, without calling Gemini")
    args = parser.parse_args(argv)

    _install_cookie_from_env()
    import sync_data
    sync = sync_data.main()

    if args.recap is not None or args.preview is not None:
        wanted = [(gw, "recap") for gw in args.recap or []] + [(gw, "preview") for gw in args.preview or []]
        unfinished = [gw for gw, kind in wanted if kind == "recap" and gw not in sync["completed_gws"]]
        if unfinished:
            parser.error(f"gameweeks {unfinished} haven't finished yet")
        todo = [(gw, kind) for gw, kind in wanted if args.force or not post_path(gw, kind).exists()]
    else:
        todo = due_posts(sync["completed_gws"], sync["gameweek_dates"], datetime.now(LEAGUE_TZ))

    if not todo:
        print("News is up to date.")
        return 0
    print("To write: " + ", ".join(f"GW {gw} {kind}" for gw, kind in todo))
    if args.dry_run:
        return 0

    from llm_client import CommishBotAgent
    agent = CommishBotAgent(max_tool_turns=NEWS_MAX_TOOL_TURNS, extra_instructions=sync_data.manager_roster_text())
    failures = 0
    # Each post is saved as soon as it's written, so one failure doesn't lose the others.
    for gw, kind in todo:
        try:
            print(f"Writing GW {gw} {kind}...", flush=True)
            print(f"  saved {generate_post(agent, gw, kind, sync["gameweek_matchups"]).relative_to(BASE_DIR)}")
        except Exception as e:
            failures += 1
            print(f"  FAILED: {e}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
