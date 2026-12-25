#!/usr/bin/env python3
"""Build the profile README: count authored lines per language, draw the SVG cards.

Usage:
    profile.py            count everything through the GitHub API and git, then draw
    profile.py --static   draw only the cards that need no data

Environment:
    PROFILE_LOGIN   GitHub login to count
    PROFILE_TOKEN   token used for the API and for cloning

This repository is public, so its Actions logs are public too. Never print a
repository name, a URL or git's own output from here: they can name private work.
"""

import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections import defaultdict
from html import escape
from pathlib import Path

# --------------------------------------------------------------------- profile

NAME = "Rafał Okuniewski"
HOST = "rafal@github"
ABOUT = "I build Android and iOS apps in Kotlin and Swift."
INFO = [
    ("role", "Mobile developer"),
    ("platforms", "Android, iOS"),
    ("languages", "Kotlin, Swift"),
]

# ------------------------------------------------------------- what is counted

LANGUAGES = {
    "Kotlin": "kt kts",
    "Swift": "swift",
    "Java": "java",
    "Objective-C": "m mm",
    "C / C++": "c h cc cpp cxx hpp",
    "C#": "cs",
    "Dart": "dart",
    "JavaScript": "js jsx mjs cjs",
    "TypeScript": "ts tsx",
    "Python": "py",
    "Go": "go",
    "Rust": "rs",
    "Ruby": "rb",
    "PHP": "php",
    "Groovy": "groovy gradle",
    "Shell": "sh bash zsh",
    "SQL": "sql",
    "HTML": "html htm",
    "CSS": "css scss sass less",
    "XML": "xml",
    "Vue": "vue",
    "GLSL": "glsl vert frag",
    "Metal": "metal",
}
BY_EXTENSION = {ext: lang for lang, exts in LANGUAGES.items() for ext in exts.split()}

# Third-party, generated and build output: not written by hand.
SKIP = re.compile(
    r"(^|/)(Pods|Carthage|DerivedData|node_modules|vendor|third[-_]?party|build|dist"
    r"|generated|\.gradle|\.idea|\.build)/"
    r"|\.(min\.(js|css)|pb\.swift|g\.dart|freezed\.dart|generated\.swift)$",
    re.IGNORECASE,
)

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "generated"
README = ROOT / "README.md"
API = os.environ.get("GITHUB_GRAPHQL_URL", "https://api.github.com/graphql")


class ProfileError(Exception):
    """A failure whose message is safe to show in a public log."""


# ------------------------------------------------------------------ collecting


def gql(query, **variables):
    request = urllib.request.Request(
        API,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['PROFILE_TOKEN']}",
            "Content-Type": "application/json",
            "User-Agent": "profile-readme",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.load(response)
    except urllib.error.HTTPError as error:
        hint = " Is PROFILE_TOKEN expired?" if error.code == 401 else ""
        raise ProfileError(f"GitHub API answered HTTP {error.code}.{hint}") from None
    except (urllib.error.URLError, TimeoutError):
        raise ProfileError("GitHub API could not be reached.") from None

    # An organization that blocks the token yields FORBIDDEN next to usable data.
    kinds = {e.get("type", "UNKNOWN") for e in body.get("errors", [])}
    if not body.get("data") or kinds - {"FORBIDDEN"}:
        raise ProfileError(f"GitHub API query failed: {', '.join(sorted(kinds))}")
    return body["data"]


def fetch_user(login):
    user = gql(
        """query($login: String!) { user(login: $login) {
             id
             pullRequests { totalCount }
             contributionsCollection { contributionYears }
           } }""",
        login=login,
    )["user"]
    return {
        "id": user["id"],
        "pull_requests": user["pullRequests"]["totalCount"],
        "years": user["contributionsCollection"]["contributionYears"],
    }


def fetch_calendar(login, years):
    """Contributions per day, over every year with activity."""
    today = dt.datetime.now(dt.timezone.utc).date()
    days = {}
    for year in years:
        weeks = gql(
            """query($login: String!, $from: DateTime!, $to: DateTime!) {
                 user(login: $login) { contributionsCollection(from: $from, to: $to) {
                   contributionCalendar { weeks { contributionDays { date contributionCount } } }
                 } } }""",
            login=login,
            **{"from": f"{year}-01-01T00:00:00Z", "to": f"{year}-12-31T23:59:59Z"},
        )["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
        for week in weeks:
            for day in week["contributionDays"]:
                date = dt.date.fromisoformat(day["date"])
                if date <= today:
                    days[date] = day["contributionCount"]
    return days


REPO_LISTS = {
    "repositories": "affiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER], "
    "ownerAffiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER]",
    "repositoriesContributedTo": "includeUserRepositories: true, contributionTypes: [COMMIT]",
}


def fetch_repos(login):
    repos = {}
    for field, arguments in REPO_LISTS.items():
        cursor = None
        while True:
            page = gql(
                f"""query($login: String!, $cursor: String) {{ user(login: $login) {{
                      list: {field}(first: 100, after: $cursor, {arguments}) {{
                        nodes {{ id url }}
                        pageInfo {{ hasNextPage endCursor }}
                      }} }} }}""",
                login=login,
                cursor=cursor,
            )["user"]["list"]
            repos.update({r["id"]: r["url"] for r in page["nodes"] if r})
            if not page["pageInfo"]["hasNextPage"]:
                break
            cursor = page["pageInfo"]["endCursor"]
    return repos


def fetch_commits(repo_id, author_id):
    """The author's non-merge commits on the repository's default branch."""
    shas, cursor = set(), None
    while True:
        node = gql(
            """query($repo: ID!, $author: ID!, $cursor: String) { node(id: $repo) {
                 ... on Repository { defaultBranchRef { target { ... on Commit {
                   history(first: 100, after: $cursor, author: {id: $author}) {
                     nodes { oid parents { totalCount } }
                     pageInfo { hasNextPage endCursor }
                   } } } } } } }""",
            repo=repo_id,
            author=author_id,
            cursor=cursor,
        )["node"]
        if not node or not node["defaultBranchRef"]:
            return shas
        history = node["defaultBranchRef"]["target"]["history"]
        shas |= {c["oid"] for c in history["nodes"] if c["parents"]["totalCount"] < 2}
        if not history["pageInfo"]["hasNextPage"]:
            return shas
        cursor = history["pageInfo"]["endCursor"]


def run_git(*arguments, stdin=None):
    login = base64.b64encode(f"x-access-token:{os.environ['PROFILE_TOKEN']}".encode()).decode()
    environment = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {login}",
    }
    done = subprocess.run(
        ["git", "-c", "core.quotePath=false", *arguments],
        input=stdin,
        capture_output=True,
        env=environment,
        encoding="utf-8",
        errors="replace",
    )
    if done.returncode:
        raise ProfileError("git could not read one of the repositories.")
    return done.stdout


def language_of(path):
    # Renames read "old => new" or "dir/{old => new}/file"; keep the new side.
    path = re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", path.strip('"')).split(" => ")[-1]
    path = path.replace("//", "/")
    if SKIP.search(path):
        return None
    return BY_EXTENSION.get(path.rpartition(".")[2].lower())


def count_lines(numstat, totals):
    for line in numstat.splitlines():
        added, _, rest = line.partition("\t")
        removed, _, path = rest.partition("\t")
        if not (added.isdigit() and removed.isdigit()):  # commit header or binary file
            continue
        language = language_of(path)
        if language:
            totals[language][0] += int(added)
            totals[language][1] += int(removed)


def collect(login):
    user = fetch_user(login)
    totals = defaultdict(lambda: [0, 0])
    seen = set()  # a fork shares commits with its parent: count each one once
    repositories = 0
    for repo_id, url in fetch_repos(login).items():
        commits = fetch_commits(repo_id, user["id"])
        repositories += bool(commits)
        fresh = commits - seen
        if not fresh:
            continue
        with tempfile.TemporaryDirectory() as folder:
            run_git("clone", "--quiet", "--bare", "--single-branch", "--no-tags", url, folder)
            numstat = run_git(
                "-C", folder, "log", "--no-walk", "--stdin", "--ignore-missing",
                "--numstat", "-M", "--format=",
                stdin="\n".join(sorted(fresh)) + "\n",
            )
        count_lines(numstat, totals)
        seen |= fresh
    return {
        "languages": sorted(
            ((name, added, removed) for name, (added, removed) in totals.items() if added),
            key=lambda row: -row[1],
        ),
        "commits": len(seen),
        "repositories": repositories,
        "pull_requests": user["pull_requests"],
        "days": fetch_calendar(login, user["years"]),
    }


def longest_streak(days):
    best = run = 0
    previous = None
    for date in sorted(d for d, count in days.items() if count):
        run = run + 1 if previous and (date - previous).days == 1 else 1
        best, previous = max(best, run), date
    return best


# --------------------------------------------------------------------- drawing

THEMES = {
    "dark": {
        "surface": "#12141c", "raised": "#1b1e2a", "border": "#2c3040",
        "text": "#e9ebf2", "muted": "#9aa1b4",
        "kotlin": "#9887ef", "swift": "#e76624", "other": "#5f6880",
        "keyword_kt": "#b3a6f5", "keyword_sw": "#f59a6b", "string": "#7cc7a4",
        "heat": ["#1f2331", "#3d3476", "#5d4db3", "#8270e2", "#b3a6f5"],
    },
    "light": {
        "surface": "#ffffff", "raised": "#f4f5f9", "border": "#d6dae4",
        "text": "#171a24", "muted": "#596073",
        "kotlin": "#6a4ce2", "swift": "#f47230", "other": "#98a0b3",
        "keyword_kt": "#5a3cd0", "keyword_sw": "#b8420f", "string": "#1c6e4a",
        "heat": ["#eceef4", "#d0c7f9", "#a797f1", "#7f68e8", "#5333c4"],
    },
}
BRAND = {"Kotlin": "kotlin", "Swift": "swift"}
FONT = "ui-monospace,SFMono-Regular,'SF Mono',Menlo,Consolas,'Liberation Mono',monospace"

NARROW, WIDE, FULL = 250, 570, 832
GAP = 4  # transparent margin around every card, so that wrapped cards never touch
MAX_ROWS = 8


def text(x, y, content, fill, size=13, weight=400, anchor="start", extra=""):
    return (
        f'<text x="{x}" y="{y}" fill="{fill}" font-size="{size}" font-weight="{weight}" '
        f'text-anchor="{anchor}" xml:space="preserve"{extra}>{content}</text>'
    )


def svg(width, height, title, body, style=""):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width + 2 * GAP}" height="{height + 2 * GAP}" '
        f'viewBox="{-GAP} {-GAP} {width + 2 * GAP} {height + 2 * GAP}" role="img" font-family="{FONT}">\n'
        f"<title>{escape(title)}</title>\n<style>{style}</style>\n"
        + "\n".join(body)
        + "\n</svg>\n"
    )


def card(width, height, theme):
    return (
        f'<rect x=".5" y=".5" width="{width - 1}" height="{height - 1}" rx="12" '
        f'fill="{theme["surface"]}" stroke="{theme["border"]}"/>'
    )


def number(value):
    return f"{value:,}" if value < 1_000_000 else f"{value / 1_000_000:.2f}M"


def share(part, whole):
    percent = 100 * part / whole
    return "<1%" if percent < 1 else f"{percent:.0f}%"


KOTLIN = """\
[data class] Dev(
  [val] name: String,
  [val] builds: List<String>
)

[val] me = Dev(
  name = "Rafał",
  builds = listOf(
    "Android",
    "iOS"
  )
)"""
SWIFT = """\
[struct] Dev {
  [let] name: String
  [let] builds: [String]
}

[let] me = Dev(
  name: "Rafał",
  builds: [
    "Android",
    "iOS"
  ]
)"""
KEYWORD = re.compile(r"\[(data class|val|struct|let)\]")
HERO_HEIGHT = 420


def code(source, x, y, theme, keyword):
    lines = []
    for index, line in enumerate(source.splitlines()):
        line = escape(line, quote=False)
        line = re.sub(r'("[^"]*")', rf'<tspan fill="{theme["string"]}">\1</tspan>', line)
        line = KEYWORD.sub(rf'<tspan fill="{keyword}">\1</tspan>', line)
        lines.append(text(x, y + index * 17, line, theme["text"], 11))
    return "".join(lines)


def draw_phone(theme):
    def screen(name, tab_x, source, accent, keyword, call, output):
        return (
            f'<g class="{name}"><rect x="{tab_x}" y="78" width="76" height="2" rx="1" fill="{accent}"/>'
            + code(source, 38, 106, theme, keyword)
            + text(48, 334, call, theme["muted"], 10.5)
            + text(48, 354, escape(output, quote=False), theme["text"], 10.5)
            + "</g>"
        )

    body = [
        f'<rect x="21" y="112" width="4" height="44" rx="2" fill="{theme["border"]}"/>',
        f'<rect x="225" y="132" width="4" height="62" rx="2" fill="{theme["border"]}"/>',
        f'<rect x="25" y="4" width="200" height="412" rx="36" fill="{theme["border"]}"/>',
        f'<rect x="30" y="9" width="190" height="402" rx="31" fill="{theme["surface"]}"/>',
        f'<rect x="98" y="18" width="54" height="15" rx="7.5" fill="{theme["border"]}"/>',
        text(38, 70, "Dev.kt", theme["text"], 11),
        text(124, 70, "Dev.swift", theme["text"], 11),
        f'<rect x="30" y="80" width="190" height="1" fill="{theme["border"]}"/>',
        f'<rect x="38" y="314" width="174" height="54" rx="8" fill="{theme["raised"]}"/>',
        screen("kt", 38, KOTLIN, theme["kotlin"], theme["keyword_kt"],
               "println(me.builds)", "[Android, iOS]"),
        screen("sw", 124, SWIFT, theme["swift"], theme["keyword_sw"],
               "print(me.builds)", '["Android", "iOS"]'),
        f'<rect x="90" y="398" width="70" height="4" rx="2" fill="{theme["muted"]}"/>',
    ]
    style = (
        ".kt{animation:kt 12s infinite}.sw{opacity:0;animation:sw 12s infinite}"
        "@keyframes kt{0%{opacity:0}2%,48%{opacity:1}50%,100%{opacity:0}}"
        "@keyframes sw{0%,50%{opacity:0}52%,98%{opacity:1}100%{opacity:0}}"
        "@media(prefers-reduced-motion:reduce){.kt,.sw{animation:none}}"
    )
    title = "A phone showing the same small program in Kotlin and in Swift"
    return svg(NARROW, HERO_HEIGHT, title, body, style)


def draw_terminal(theme, data):
    body = [
        card(WIDE, HERO_HEIGHT, theme),
        f'<path d="M1 36.5H{WIDE - 1}" stroke="{theme["border"]}"/>',
        *(f'<circle cx="{x}" cy="18.5" r="5" fill="{theme["border"]}"/>' for x in (20, 38, 56)),
        text(WIDE / 2, 23, HOST, theme["muted"], 12, anchor="middle"),
    ]
    clock = 0.3
    y = 70

    def command(content):
        nonlocal clock, y
        typing = len(content) * 0.045
        body.append(text(24, y, "$", theme["kotlin"], 14, 700, extra=f' class="in" style="animation-delay:{clock:.2f}s"'))
        body.append(text(42, y, escape(content), theme["text"], 14, extra=(
            f' class="type" style="animation-duration:{typing:.2f}s;'
            f'animation-delay:{clock:.2f}s;animation-timing-function:steps({len(content)})"')))
        clock += typing + 0.25

    def reveal(*parts):
        nonlocal clock
        body.append(f'<g class="in" style="animation-delay:{clock:.2f}s">{"".join(parts)}</g>')
        clock += 0.12

    def pair(label, value):
        nonlocal y
        reveal(text(24, y, label, theme["muted"], 14), text(150, y, escape(value), theme["text"], 14))
        y += 23

    command("whoami")
    y += 36
    reveal(text(24, y, NAME, theme["text"], 30, 700))
    y += 42
    command("cat about.txt")
    y += 25
    reveal(text(24, y, ABOUT, theme["text"], 14))
    y += 28
    for label, value in INFO:
        pair(label, value)
    if data:
        lines = sum(added for _, added, _ in data["languages"])
        gone = sum(removed for _, _, removed in data["languages"])
        top, top_added, _ = data["languages"][0]
        y += 13
        command("python3 scripts/profile.py")
        y += 25
        pair("lines added", number(lines))
        pair("removed", number(gone))
        pair("most used", f"{top}, {share(top_added, lines)}")
    y += 13
    body.append(
        f'<g class="in" style="animation-delay:{clock:.2f}s">'
        + text(24, y, "$", theme["kotlin"], 14, 700)
        + f'<rect class="cursor" x="42" y="{y - 12}" width="8" height="16" fill="{theme["text"]}"/></g>'
    )
    style = (
        ".in{animation:in .01s both}.type{animation:type 1s both}.cursor{animation:blink 1.1s steps(1) infinite}"
        "@keyframes in{from{opacity:0}to{opacity:1}}"
        "@keyframes type{from{clip-path:inset(0 100% 0 0)}to{clip-path:inset(0 0 0 0)}}"
        "@keyframes blink{50%{opacity:0}}"
        "@media(prefers-reduced-motion:reduce){.in,.type,.cursor{animation:none}}"
    )
    return svg(WIDE, HERO_HEIGHT, f"{NAME}. Mobile developer. {ABOUT}", body, style)


def fold(languages):
    """At most MAX_ROWS rows; the tail becomes one 'Other' row."""
    if len(languages) <= MAX_ROWS:
        return languages
    tail = languages[MAX_ROWS - 1:]
    other = ("Other", sum(r[1] for r in tail), sum(r[2] for r in tail))
    return [*languages[: MAX_ROWS - 1], other]


def stats_height(data):
    return max(290, 96 + 30 * len(fold(data["languages"])))


def draw_languages(theme, data):
    rows = fold(data["languages"])
    height = stats_height(data)
    total = sum(row[1] for row in rows)
    longest = max(row[1] for row in rows)
    pitch = min(44, (height - 96) / len(rows))
    bar_x, bar_width = 122, 200
    columns = ((412, "added"), (492, "removed"), (546, "share"))
    body = [
        card(WIDE, height, theme),
        text(24, 36, "Lines I wrote, by language", theme["text"], 16, 700),
        *(text(x, 66, label, theme["muted"], 11, anchor="end") for x, label in columns),
        f'<path d="M{bar_x - .5} 76V{height - 20}" stroke="{theme["border"]}"/>',
    ]
    for index, (name, added, removed) in enumerate(rows):
        middle = 78 + pitch * (index + 0.5)
        base = round(middle + 4.5, 1)
        width = max(3, bar_width * added / longest)
        radius = min(4, width)
        top = round(middle - 7, 1)
        body += [
            text(24, base, escape(name), theme["text"], 13),
            f'<path class="bar" style="animation-delay:{index * .07:.2f}s" fill="{theme[BRAND.get(name, "other")]}" '
            f'd="M{bar_x} {top}h{width - radius:.1f}a{radius:.1f} {radius:.1f} 0 0 1 {radius:.1f} {radius:.1f}'
            f'v{14 - 2 * radius:.1f}a{radius:.1f} {radius:.1f} 0 0 1 -{radius:.1f} {radius:.1f}H{bar_x}z"/>',
            text(412, base, number(added), theme["text"], 13, 700, "end"),
            text(492, base, number(removed), theme["muted"], 13, anchor="end"),
            text(546, base, escape(share(added, total)), theme["muted"], 13, anchor="end"),
        ]
    style = (
        f".bar{{transform-origin:{bar_x}px 0;animation:grow .7s cubic-bezier(.2,.8,.2,1) both}}"
        "@keyframes grow{from{transform:scaleX(0)}}"
        "@media(prefers-reduced-motion:reduce){.bar{animation:none}}"
    )
    title = "Lines I wrote, by language: " + ", ".join(f"{n} {number(a)}" for n, a, _ in rows)
    return svg(WIDE, height, title, body, style)


def draw_totals(theme, data):
    height = stats_height(data)
    streak = longest_streak(data["days"])
    tiles = [
        ("Commits", number(data["commits"])),
        ("Repositories", number(data["repositories"])),
        ("Pull requests", number(data["pull_requests"])),
        ("Longest streak", f"{number(streak)} day{'' if streak == 1 else 's'}"),
    ]
    pitch = (height - 28) / len(tiles)
    body = [card(NARROW, height, theme)]
    for index, (label, value) in enumerate(tiles):
        top = 14 + pitch * index
        if index:
            body.append(f'<path d="M24 {top:.1f}H{NARROW - 24}" stroke="{theme["border"]}"/>')
        body += [
            text(24, round(top + pitch / 2 - 9, 1), label, theme["muted"], 12),
            text(24, round(top + pitch / 2 + 17, 1), value, theme["text"], 24, 700),
        ]
    return svg(NARROW, height, ", ".join(f"{a}: {b}" for a, b in tiles), body)


def draw_calendar(theme, data):
    today = max(data["days"])
    # 53 columns, Sunday first, ending with the current week.
    start = today - dt.timedelta(days=(today.weekday() + 1) % 7 + 52 * 7)
    window = {d: c for d, c in data["days"].items() if d >= start}
    busy = sorted(c for c in window.values() if c)
    cuts = [busy[len(busy) * q // 4] for q in (1, 2, 3)] if busy else []
    total = sum(window.values())
    left, top, step = 20, 74, 15  # 53 columns fill the card from 20 to FULL - 20
    body = [
        card(FULL, 212, theme),
        text(left, 36, "Contributions in the last year", theme["text"], 16, 700),
        text(FULL - left, 36, number(total), theme["text"], 16, 700, "end"),
    ]
    months = []  # (first week, name)
    for offset in range((today - start).days + 1):
        date = start + dt.timedelta(days=offset)
        week, weekday = divmod(offset, 7)
        count = window.get(date, 0)
        level = 1 + sum(count > cut for cut in cuts) if count else 0
        body.append(
            f'<rect x="{left + week * step}" y="{top + weekday * step}" width="12" height="12" rx="3" '
            f'fill="{theme["heat"][level]}"/>'
        )
        if weekday == 0 and (not months or months[-1][1] != f"{date:%b}"):
            months.append((week, f"{date:%b}"))
    for (week, name), (following, _) in zip(months, [*months[1:], (53, "")]):
        if following - week >= 3:  # a shorter stretch has no room for its label
            body.append(text(left + week * step, top - 9, name, theme["muted"], 11))
    key_x = FULL - left - 32 - 5 * step
    body.append(text(key_x - 6, 199, "Less", theme["muted"], 11, anchor="end"))
    body += [
        f'<rect x="{key_x + i * step}" y="189" width="12" height="12" rx="3" fill="{color}"/>'
        for i, color in enumerate(theme["heat"])
    ]
    body.append(text(FULL - left, 199, "More", theme["muted"], 11, anchor="end"))
    return svg(FULL, 212, f"{number(total)} contributions in the last year", body)


# ---------------------------------------------------------------------- output


def picture(name, width, alt):
    return (
        "<picture>"
        f'<source media="(prefers-color-scheme: dark)" srcset="generated/{name}-dark.svg">'
        f'<img src="generated/{name}-light.svg" width="{width + 2 * GAP}" alt="{escape(alt)}">'
        "</picture>"
    )


def stats_section(data):
    total = sum(row[1] for row in data["languages"])
    table = "\n".join(
        f"| {name} | {added:,} | {removed:,} | {share(added, total)} |"
        for name, added, removed in data["languages"]
    )
    return f"""\
<p align="center">
{picture("languages", WIDE, "Lines of code I wrote, by language. The table below has the same numbers.")}
{picture("totals", NARROW, "Totals: commits, repositories, pull requests, longest streak")}
{picture("calendar", FULL, "Calendar of my contributions in the last year")}
</p>

<details>
<summary>All languages, and how the lines are counted</summary>

| Language | Lines added | Lines removed | Share of added |
|:--|--:|--:|--:|
{table}

The numbers come from the diffs of commits I authored on default branches, in public and private repositories.
Third-party code, generated files, documentation and data formats are left out.

</details>"""


def write(data):
    OUT.mkdir(exist_ok=True)
    cards = {"phone": draw_phone, "terminal": lambda theme: draw_terminal(theme, data)}
    if data:
        cards["languages"] = lambda theme: draw_languages(theme, data)
        cards["totals"] = lambda theme: draw_totals(theme, data)
        cards["calendar"] = lambda theme: draw_calendar(theme, data)
    for name, draw in cards.items():
        for mode, theme in THEMES.items():
            (OUT / f"{name}-{mode}.svg").write_text(draw(theme), encoding="utf-8")

    section = stats_section(data) if data else ""
    readme, found = re.subn(
        r"(<!-- stats:start -->\n).*?(<!-- stats:end -->)",
        lambda m: m[1] + (section + "\n" if section else "") + m[2],
        README.read_text(encoding="utf-8"),
        flags=re.DOTALL,
    )
    if not found:
        raise ProfileError("README.md has lost its stats:start and stats:end markers.")
    README.write_text(readme, encoding="utf-8")


def main():
    data = None
    if "--static" not in sys.argv[1:]:
        data = collect(os.environ["PROFILE_LOGIN"])
        if not data["languages"]:
            print("No source code found with this token, so the stats stay hidden.")
            data = None
    write(data)


if __name__ == "__main__":
    try:
        main()
    except ProfileError as error:
        sys.exit(f"error: {error}")
