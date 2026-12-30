#!/usr/bin/env python3
"""steamtox - track how toxic Steam games' communities are over time.

  steamtox.py check "deep rock galactic"   check now and print a report
  steamtox.py add 730 570                  watch games daily
  steamtox.py tick                         run from cron: checks at most one due game
  steamtox.py report                       compare everything collected so far
  steamtox.py history 730 --json           daily series, ready to graph

English only. No API key or login needed.
"""

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

__version__ = "2.0.0"

COMMUNITY = "https://steamcommunity.com"
STORE = "https://store.steampowered.com"
REVIEWS = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"
DEFAULT_DB = Path.home() / ".local" / "share" / "steamtox.db"
DAY = 86400

# Collection limits. The first check of a game reads further back than later ones.
FIRST_TOPICS, DAILY_TOPICS = 75, 150
TOPIC_PAGES = 4                 # comment pages per topic per check, newest first
FIRST_REVIEWS = 600             # written reviews wanted on the first check
MAX_REVIEW_PAGES = 60           # 100 reviews each
MAX_AGE = 365 * DAY
OVERLAP = 3600                  # re-read an hour, in case clocks disagree
MIN_WORDS = 5                   # shorter reviews ("good game") can't mention players

# Scoring. See "Calibration" in the README.
FORUM_WEIGHT = 0.25
FORUM_CEILING = 0.04            # weighted hostile/disruptive share of posts scoring 100
REVIEW_CEILING = 0.10           # share of reviews complaining about players scoring 100
CHEAT_CEILING = 0.20            # share mentioning cheaters scoring 100
MAX_POSTS_PER_AUTHOR = 5        # per topic, so one angry regular can't dominate
SQUABBLE = 4                    # consecutive posts by the same two people
REPEATS = 3                     # times one person posts the same message in a topic

# Store category ids that mean you can end up playing with other people online.
ONLINE_CATEGORIES = {1, 9, 20, 27, 36, 38}

# --- Rules -------------------------------------------------------------------
# Steam replaces profanity and slurs with hearts before the page is sent. Hearts
# straight after "you", "your" or "you're" are assumed to be aimed at someone, and
# uncensored insults get the same test.

YOU = (
    r"(?<!\bif )\b(?:you(?:'|’)?re|you are|your|all of you|ur|you|u r|u)\s+"
    r"(?:(?:are|just|all|such|an?|the|so|really|actually|literally|clearly|obviously"
    r"|guys|people|must be|sound|little|absolute|complete|total|♥{2,}ing)\s+){0,4}"
)
INSULT = (
    r"(?:idiots?|morons?|imbeciles?|stupid|dumb(?:ass)?|pathetic|clowns?|trash|garbage"
    r"|losers?|brain ?dead|brainless|delusional|clueless|trolls?|cry ?bab(?:y|ies)|toxic"
    r"|disgusting|scum(?:bags?)?|retard\w*|noobs?|manchild(?:ren)?|weirdos?|ignorant"
    r"|cowards?|liars?|shills?|bots?)"
)

POST_RULES = {
    # Aimed at a person: full weight.
    "aimed, censored": (
        # Not "you ♥♥♥♥ed up", "your ♥♥♥♥ing PC" or "get your ♥♥♥♥ together".
        YOU + r"♥{2,}(?![\w♥])(?! (?:together|up|over|off|out|on|in|with|around)\b)"
        r"|♥{2,} (?:off|you)\b(?! (?:over|up)\b)"
    ),
    "aimed, uncensored": YOU + INSULT + r"(?!\w)",
    "slur or threat": (
        r"\bkys\b|\bkill (?:your|ur) ?sel(?:f|ves)\b|\bn[i1!]gg\w*|\bf[a4]gg?[o0]ts?\b"
        r"|\btr[a4]nn(?:y|ies)\b|\bk[i1]kes?\b|\bhope you (?:die|get cancer)\b|\bsubhumans?\b"
    ),
    # Hostile in tone: half weight.
    "dismissive": (
        r"\bstfu\b|\bgtfo\b(?! (?:or|back)\b)|\bshut (?:the (?:\S+ )?)?up\b"
        r"|\b(?:go|keep|stop) (?:cry|crying|whining|whine)\b|\bcry (?:more|harder)\b"
        r"|\bcope (?:harder|and seethe)\b|^\W*(?:cope|l2p)\W*$"
        r"|^\W*(?:\w+\W+){0,3}skill issue(?:\W+\w+){0,2}\W*$|\byour skill issue\b"
        r"|(?:^|[.!?,]\s*|\bjust )g[ei]t (?:good|gud)(?=\W*$|\s*[.!?,])"
        r"|\btouch (?:some )?grass\b|\bnobody (?:asked|cares)\b|\bget a life\b"
        r"|\bmad cuz bad\b|\bseethe\b|(?:^|[.!?,]\s*|\bjust )grow up\b"
    ),
    "name-calling": (
        r"\b(?:idiots?|morons?|retard(?:s|ed)?|imbeciles?|clowns|losers?|manchild(?:ren)?"
        r"|cry ?bab(?:y|ies)|scumbags?|snowflakes?|dumbass(?:es)?|bootlick\w*|incels?"
        r"|degenerates?|shills?)\b(?! plot)"
    ),
    # Someone calling out bait, trolling or derailment. "Bait" alone is a game term.
    "disruption called out": (
        r"\brage ?bait\w*|\b(?:bait|troll) (?:post|thread|topic)s?\b"
        r"|\b(?:obvious|nice|low effort) (?:bait|troll)\b|\boff[- ]?topic\b"
        r"|\b(?:derail|hijack)\w* (?:the |this |my |every |your )?(?:thread|topic|discussion"
        r"|conversation|post)s?\b|\b(?:back|stay|keep it) on topic\b"
        r"|\bstop (?:trolling|spamming)\b|\bfeed(?:ing)? the trolls?\b"
        r"|\b(?:farm|farming|fishing for) (?:awards|jesters|clown awards|steam points)\b"
        r"|\b(?:you(?:'|’)?re|you are|ur|op is) (?:just |clearly |obviously )?"
        r"trolling\b"
        r"|\b(?:your|an?|his|her) alt account\b"
    ),
}
AIMED = {"aimed, censored", "aimed, uncensored", "slur or threat"}
HOSTILE = AIMED | {"dismissive", "name-calling"}

PEOPLE = (
    r"(?:community(?! (?:support|manage\w*|devel\w*))|player ?base|fan ?base|players"
    r"|people(?! (?:make|say|think|claim))|team ?mates?|randoms?|everyone)"
)
TOX = r"(?:toxic\w*|griefers?|griefing|racis[mt]s?)"
NICE = (
    r"(?:friendly|helpful|nice|kind|welcoming|wholesome|amazing|great|awesome|chill"
    r"|lovely|supportive|fantastic|incredible)"
)
PRAISE = (
    # "not toxic", "few griefers", "yet to encounter any toxicity"
    r"\b(?:not(?! only)|isn(?:'|’)?t|aren(?:'|’)?t|wasn(?:'|’)?t|non|never|no|zero|without|least"
    r"|less|barely|hardly|few|rarely)[- ](?:[\w'’]+\s+){0,3}" + TOX +
    r"|\b(?:(?:doesn|don|haven|hasn|didn)(?:'|’)?t (?:have|seen?|met|encounter(?:ed)?|had)"
    r"|(?:yet|difficult|hard) to|can(?:'|’)?t (?:even )?remember)\s+(?:[\w'’]+\s+){0,4}" + TOX +
    # "the community is really friendly"
    r"|\b(?:community|player ?base|fan ?base|players|team ?mates?|randoms|everyone"
    r"|people (?:are|were|i\W?ve met|in|on|here|who))\b"
    r"(?:\s+(?!not\b|isn|aren|never|no\b|toxic|but\b|game\b)[\w'’,]+){0,4}\s+" + NICE + r"\b"
    # "great community"
    r"|\b(?:" + NICE + r"|nicest|best|good|friendliest)\s+(?:and \w+ )?" + PEOPLE + r"\b"
)
COMPLAINT = (
    r"\btoxic\w*\b(?! (?:waste|gas|damage|ex|relation\w*|girl\w*|boy\w*)\b)"
    r"|\bgrief(?:ers?|ing|ed)\b"
    r"|\b(?:get|gets|got|getting|being|vote|auto)[- ](?:\w+ )?kick(?:ed|ing)\b"
    r"(?! (?:back|in|down|off)\b)"
    r"|\b(?:harass(?:ed|ing|ment)|racists?|racism|sexists?|homophob\w+|slurs?|nazis?)\b"
    r"|\bteam ?killers?\b"
    r"|\b(?:worst|terrible|awful|horrible|bad|rude|elitist|disgusting|cancerous"
    r"|♥{2,}(?:ing|y)?|trash|garbage)\s+(?:(?!as\b)\w+ )?" + PEOPLE + r"\b"
    r"|\b" + PEOPLE + r"\b\s+(?:(?:is|are|was|were|full|of|so|very|just|all|the|most|really"
    r"|absolute|absolutely|pretty|completely|in|this|game|here)\s+){1,5}"
    r"(?:awful|terrible|horrible|rude|hostile|elitist|assholes?|♥{2,}|trash|garbage"
    r"|cancer|worst|trolls?|idiots|braindead|mean|miserable)"
)
# Removed first, so denials ("I never cheat") and the software itself don't count.
NOT_CHEATERS = (
    r"\banti[- ]?cheat\w*|\bcheat (?:codes?|engine|sheet)\b"
    r"|\b(?:not|never|no|zero|without|isn(?:'|’)?t|aren(?:'|’)?t|wasn(?:'|’)?t|don(?:'|’)?t"
    r"|didn(?:'|’)?t|haven(?:'|’)?t|few|rarely)\s+(?:[\w'’]+\s+){0,4}"
    r"(?:cheat\w*|hacks?|hackers?|aim ?bot\w*)(?:\s*(?:,|or|and)\s*hack\w*)?"
)
CHEATERS = (
    r"\b(?:cheaters?|hackers?|cheating|aim ?bot\w*|wall ?hack\w*|spin ?bot\w*)\b"
    r"|\b(?:using|with|uses?|has|have|full of) (?:cheats|hacks)\b"
)

# ASCII word boundaries: hearts and other scripts must not count as letters.
_F = re.IGNORECASE | re.ASCII
POST_RX = {k: re.compile(v, _F | re.MULTILINE) for k, v in POST_RULES.items()}
PRAISE_RX = re.compile(PRAISE, _F)
COMPLAINT_RX = re.compile(COMPLAINT, _F)
NOT_CHEATERS_RX = re.compile(NOT_CHEATERS, _F)
CHEATERS_RX = re.compile(CHEATERS, _F)

ENGLISH = set("""the and to of is it in that this for you not are was with have but be on as
they if my so just what can do get like your or there all when from people an at me would
no don't it's i'm how will has more why because then who really been did does good game
play fun very one we want need know please help""".split())
FOREIGN = set("""que de la el los las un una es por para pero como muy juego esto não uma
os em um com jogo mais muito eu le les des et est je une dans pour pas ce jeu qui sur der
das und ist nicht ich ein eine mit zu auf spiel aber nie się na jest gra jak ale bir ve bu
için oyun çok il che di non gioco sono het een van niet ik og jeg det som inte och att
jag på är nu si cu ya mi al se lo""".split())


def is_english(text):
    """Cheap language check. Very short posts are assumed English if in Latin script."""
    text = re.sub(r"https?://\S+", " ", text)
    letters = [c for c in text if c.isalpha()]
    if letters and sum(c > "\u024f" for c in letters) / len(letters) > 0.2:
        return False
    words = re.findall(r"[^\W\d_]+(?:['’][^\W\d_]+)?", text.lower().replace("’", "'"))
    english, foreign = sum(w in ENGLISH for w in words), sum(w in FOREIGN for w in words)
    if len(words) < 4:
        return foreign == 0 or english > 0
    return english >= foreign and (english > 0 or len(words) < 8)


def classify_post(text):
    """Return {rule: match} for every rule the post trips."""
    return {k: m for k, rx in POST_RX.items() if (m := rx.search(text))}


def classify_review(text):
    """Return (praise?, complaint match, text the match refers to)."""
    rest = PRAISE_RX.sub(" ¤ ", text)   # so "not toxic" isn't also a complaint
    return rest != text, COMPLAINT_RX.search(rest), rest


def mentions_cheaters(text):
    return CHEATERS_RX.search(NOT_CHEATERS_RX.sub(" ¤ ", text)) is not None


# --- Fetching ----------------------------------------------------------------
class SteamError(RuntimeError):
    pass


class Steam:
    def __init__(self, delay=2.0, session=None, verbose=True):
        self.delay, self.verbose, self.requests, self._last = delay, verbose, 0, 0.0
        self.http = session or requests.Session()
        self.http.headers["User-Agent"] = f"steamtox/{__version__}"
        for domain in ("steamcommunity.com", "store.steampowered.com"):
            for key, value in (("Steam_Language", "english"), ("birthtime", "0"),
                               ("wants_mature_content", "1")):
                self.http.cookies.set(key, value, domain=domain)

    def log(self, msg):
        if self.verbose:
            print(msg, file=sys.stderr, flush=True)

    def get(self, url, **params):
        problem = "no response"
        for attempt in range(4):
            time.sleep(max(0.0, self.delay - (time.monotonic() - self._last)))
            wait = 5 * 2 ** attempt
            self.requests += 1
            try:
                r = self.http.get(url, params=params or None, timeout=20)
            except requests.RequestException as e:
                problem = type(e).__name__
            else:
                if r.status_code == 200:
                    return r
                problem = f"HTTP {r.status_code}"
                if r.status_code != 429 and r.status_code < 500:
                    break
                retry_after = r.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = min(int(retry_after), 120)
            finally:
                self._last = time.monotonic()
            if attempt < 3:
                self.log(f"  {problem}, retrying in {wait}s")
                time.sleep(wait)
        raise SteamError(f"{problem} from {url}")

    def get_json(self, url, **params):
        try:
            return self.get(url, **params).json()
        except ValueError:
            raise SteamError(f"expected JSON from {url}") from None

    def resolve(self, query):
        """Turn an app id, a store/community URL or a name into an app id."""
        m = re.fullmatch(r"\s*(\d+)\s*", query) or re.search(r"/app/(\d+)", query)
        if m:
            return int(m[1])
        found = self.get_json(f"{STORE}/api/storesearch/", term=query, cc="gb", l="english")
        items = [i for i in found.get("items", []) if i.get("type", "app") == "app"]
        if not items:
            raise SteamError(f"no game found for {query!r}")
        exact = [i for i in items if i["name"].lower() == query.strip().lower()]
        pick = (exact or items)[0]
        if not exact and len(items) > 1:
            others = ", ".join(f"{i['name']} ({i['id']})" for i in items[1:4])
            self.log(f"{query!r}: using {pick['name']} ({pick['id']}). Others: {others}")
        return int(pick["id"])

    def details(self, appid):
        """Return (name, playable online?), with None for anything Steam won't say."""
        try:
            data = self.get_json(f"{STORE}/api/appdetails", appids=appid,
                                 filters="basic,categories", l="english")
            info = (data or {}).get(str(appid)) or {}
        except SteamError:
            info = {}
        if not info.get("success"):
            return None, None
        cats = {int(c["id"]) for c in info["data"].get("categories", [])}
        return info["data"].get("name"), bool(cats & ONLINE_CATEGORIES)


# --- Parsing -----------------------------------------------------------------
def _int(text):
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else 0


def _text(node):
    """Visible text without quoted posts, so an insult isn't counted per quote."""
    if node is None:
        return ""
    for quote in node.select("blockquote"):
        quote.decompose()
    for br in node.select("br"):
        br.replace_with("\n")
    return re.sub(r"[^\S\n]+", " ", node.get_text()).strip()


@dataclass
class Topic:
    gid: str
    url: str
    last_ts: int
    sticky: bool


@dataclass
class Post:
    id: str
    author: str
    ts: int
    text: str


def parse_general_forum(soup, appid):
    """URL of the 'General Discussion' board, if the game lists one.

    The default board isn't always it: some games open on a read-only notice board.
    """
    for a in soup.select(".rightbox_list_option a[href]"):
        if re.search(rf"/app/{appid}/discussions/\d+/?$", a["href"]) \
                and "general" in a.get_text().lower():
            return a["href"]
    return None


def parse_topics(soup):
    topics = []
    for row in soup.select(".forum_topic"):
        link = row.select_one("a.forum_topic_overlay")
        last = row.select_one(".forum_topic_lastpost")
        if link and last and row.get("data-gidforumtopic"):
            topics.append(Topic(row["data-gidforumtopic"], link["href"],
                                _int(last.get("data-timestamp")), "sticky" in row["class"]))
    return topics


def parse_posts(soup):
    """Return (posts, total comments, comments per full page or 0 if unknown)."""
    posts = []

    def add(node, prefix, author, text):
        a, when = node.select_one(author), node.select_one("[data-timestamp]")
        posts.append(Post(node["id"].removeprefix(prefix),
                          a.get("data-miniprofile", "") if a else "",
                          _int(when.get("data-timestamp")) if when else 0, text))

    op = soup.select_one(".forum_op[id]")
    if op:
        title, body = _text(op.select_one(".topic")), _text(op.select_one(".content"))
        add(op, "forum_op_", ".forum_op_author", f"{title}\n{body}".strip())
    for c in soup.select(".commentthread_comment[id]"):
        add(c, "comment_", ".commentthread_author_link",
            _text(c.select_one(".commentthread_comment_text")))
    count = {k: _int(n.text) if (n := soup.select_one(f"[id^=commentthread_][id$=_page{k}]"))
             else 0 for k in ("total", "start", "end")}
    full = count["end"] < count["total"]
    return posts, count["total"], count["end"] - count["start"] + 1 if full else 0


# --- Storage -----------------------------------------------------------------
# Raw text is kept and classified when reporting, so improving a rule rescores the
# whole history instead of putting a step in the graph. Authors are only needed to
# tell people apart, so they're stored as salted hashes.
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS games (
  appid INTEGER PRIMARY KEY, name TEXT NOT NULL, online INTEGER, watched INTEGER NOT NULL DEFAULT 0,
  first_check INTEGER, last_attempt INTEGER, forum_ok INTEGER, reviews_ok INTEGER);
CREATE TABLE IF NOT EXISTS topics (
  gid TEXT PRIMARY KEY, appid INTEGER NOT NULL, last_ts INTEGER NOT NULL,
  comments INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS posts (
  id TEXT PRIMARY KEY, appid INTEGER NOT NULL, topic TEXT NOT NULL, author TEXT NOT NULL,
  ts INTEGER NOT NULL, english INTEGER NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS posts_by_time ON posts (appid, ts);
CREATE TABLE IF NOT EXISTS reviews (
  id TEXT PRIMARY KEY, appid INTEGER NOT NULL, ts INTEGER NOT NULL, digest TEXT NOT NULL,
  english INTEGER NOT NULL, text TEXT NOT NULL, UNIQUE (appid, digest));
CREATE INDEX IF NOT EXISTS reviews_by_time ON reviews (appid, ts);
CREATE TABLE IF NOT EXISTS checks (
  appid INTEGER NOT NULL, ts INTEGER NOT NULL, requests INTEGER NOT NULL,
  posts INTEGER NOT NULL, reviews INTEGER NOT NULL, notes TEXT NOT NULL);
"""


def open_db(path):
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30, isolation_level=None)    # autocommit
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    db.execute("INSERT OR IGNORE INTO meta VALUES ('salt', ?)", (secrets.token_hex(16),))
    return db


def register(db, steam, query):
    """Resolve a game, make sure it has a row, and return its app id."""
    row = db.execute("SELECT appid FROM games WHERE name = ? COLLATE NOCASE", (query,)).fetchone()
    appid = row["appid"] if row else steam.resolve(query)
    row = db.execute("SELECT online FROM games WHERE appid = ?", (appid,)).fetchone()
    if row is None or row["online"] is None:
        name, online = steam.details(appid)
        db.execute(
            "INSERT INTO games (appid, name, online) VALUES (?, ?, ?) ON CONFLICT (appid) "
            "DO UPDATE SET name = coalesce(?, name), online = excluded.online",
            (appid, name or f"App {appid}", online, name))
    return appid


# --- Collecting --------------------------------------------------------------
def collect_forum(db, steam, appid, now):
    """Store posts from topics that changed since the last good check."""
    game = db.execute("SELECT * FROM games WHERE appid = ?", (appid,)).fetchone()
    salt = db.execute("SELECT value FROM meta WHERE key = 'salt'").fetchone()[0]
    since, cap = ((game["forum_ok"] - OVERLAP, DAILY_TOPICS) if game["forum_ok"]
                  else (now - MAX_AGE, FIRST_TOPICS))
    notes, changed, seen = [], [], set()

    def soup(url, **params):
        return BeautifulSoup(steam.get(url, **params).text, "html.parser")

    url = f"{COMMUNITY}/app/{appid}/discussions/"
    listing = soup(url)
    general = parse_general_forum(listing, appid)
    if general:
        url, listing = general, soup(general)
    page = 1
    while topics := [t for t in parse_topics(listing) if t.gid not in seen]:
        seen.update(t.gid for t in topics)
        recent = [t for t in topics if t.last_ts >= since and not t.sticky]
        for t in recent:
            known = db.execute("SELECT * FROM topics WHERE gid = ?", (t.gid,)).fetchone()
            if known is None or known["last_ts"] < t.last_ts:
                changed.append((t, known["comments"] if known else 0))
        # Newest activity first after the stickies, so a page with nothing recent is the end.
        if len(changed) >= cap or (not recent and page > 1):
            break
        page += 1
        listing = soup(url, fp=page)
    if not seen:
        notes.append("no Steam forum found, or it has no topics")
    if len(changed) > cap and game["forum_ok"]:
        notes.append(f"busy forum: only the {cap} most recently active topics were read")

    added, parsed, failed = 0, 0, 0
    for i, (t, known) in enumerate(changed[:cap], 1):
        if i % 25 == 0:
            steam.log(f"  forum topics {i}/{min(len(changed), cap)}")
        try:
            posts, total, per_page = parse_posts(soup(t.url))
            if per_page:
                last = math.ceil(total / per_page)
                # Resume at the page holding the first comment we haven't got.
                start = max(2, min(known, total) // per_page + 1, last - TOPIC_PAGES + 2)
                for n in range(start, last + 1):
                    posts += parse_posts(soup(t.url, ctp=n))[0]
        except SteamError as e:
            failed += 1
            steam.log(f"  skipped a topic: {e}")
            continue
        parsed += len(posts)
        db.execute("BEGIN")
        for p in posts:
            if p.text and p.ts:
                author = hashlib.sha256((salt + p.author).encode()).hexdigest()[:16]
                added += db.execute(
                    "INSERT OR IGNORE INTO posts VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (p.id, appid, t.gid, author, p.ts, is_english(p.text), p.text)).rowcount
        db.execute("INSERT OR REPLACE INTO topics VALUES (?, ?, ?, ?)",
                   (t.gid, appid, t.last_ts, total))
        db.execute("COMMIT")
    if failed:
        notes.append(f"{failed} topics failed and will be retried next time")
    elif changed and not parsed:
        notes.append("topics loaded but no posts parsed: Steam's page layout may have changed")
    else:
        db.execute("UPDATE games SET forum_ok = ? WHERE appid = ?", (now, appid))
    return added, notes


def collect_reviews(db, steam, appid, now):
    """Store written reviews since the last good check, newest first.

    Popular free games get floods of tiny or copy-pasted reviews, so short ones are
    skipped and duplicate text is stored once.
    """
    last_ok = db.execute("SELECT reviews_ok FROM games WHERE appid = ?", (appid,)).fetchone()[0]
    since, cursor, added = (last_ok - OVERLAP if last_ok else now - MAX_AGE), "*", 0
    for _ in range(MAX_REVIEW_PAGES):
        query = {
            "appid": appid, "filter": 1,        # 1 = most recent
            "languages": ["english"], "review_type": 0,
            "purchase_type": 1,                 # 1 = all; the default hides most F2P reviews
            "num_per_page": 100, "cursor": cursor,
        }
        data = steam.get_json(REVIEWS, input_json=json.dumps(query)).get("response", {})
        batch = data.get("reviews") or []
        db.execute("BEGIN")
        for r in batch:
            text, ts = (r.get("review") or "").strip(), r.get("timestamp_created", 0)
            if ts >= since and len(text.split()) >= MIN_WORDS:
                digest = hashlib.sha256(text.lower().encode()).hexdigest()[:32]
                added += db.execute(
                    "INSERT OR IGNORE INTO reviews VALUES (?, ?, ?, ?, ?, ?)",
                    (r["recommendationid"], appid, ts, digest, is_english(text), text)).rowcount
        db.execute("COMMIT")
        nxt = data.get("cursor")
        if not batch or batch[-1].get("timestamp_created", 0) < since or not nxt \
                or nxt == cursor or (not last_ok and added >= FIRST_REVIEWS):
            break
        cursor = nxt
    db.execute("UPDATE games SET reviews_ok = ? WHERE appid = ?", (now, appid))
    return added


def check(db, steam, appid):
    """Collect everything new for one game. Returns True if either source worked."""
    now, before = int(time.time()), steam.requests
    db.execute("UPDATE games SET last_attempt = ?, first_check = coalesce(first_check, ?) "
               "WHERE appid = ?", (now, now, appid))
    name = db.execute("SELECT name FROM games WHERE appid = ?", (appid,)).fetchone()[0]
    steam.log(f"Checking {name} ({appid})")
    posts, reviews, notes, worked = 0, 0, [], 0
    try:
        posts, notes = collect_forum(db, steam, appid, now)
        worked += 1
    except SteamError as e:
        notes.append(f"forum unavailable: {e}")
    try:
        reviews = collect_reviews(db, steam, appid, now)
        worked += 1
    except SteamError as e:
        notes.append(f"reviews unavailable: {e}")
    db.execute("INSERT INTO checks VALUES (?, ?, ?, ?, ?, ?)",
               (appid, now, steam.requests - before, posts, reviews, "; ".join(notes)))
    steam.log(f"  {posts} new posts, {reviews} new reviews, {steam.requests - before} requests"
              + (f" ({'; '.join(notes)})" if notes else ""))
    return worked > 0


def next_due(db, now):
    """The watched game whose daily slot has passed, or None.

    Each game gets its own slot, spaced evenly round the clock. Slots missed while the
    machine was off are caught up one per tick.
    """
    games = db.execute("SELECT * FROM games WHERE watched ORDER BY appid").fetchall()
    due = []
    for i, g in enumerate(games):
        offset = i * DAY // len(games)
        slot = (now - offset) // DAY * DAY + offset
        if g["last_attempt"] is None or g["last_attempt"] < slot:
            due.append(g)
    return min(due, key=lambda g: g["last_attempt"] or 0)["appid"] if due else None


# --- Scoring -----------------------------------------------------------------
@dataclass
class Counts:
    """Additive totals, so days can be summed into any window."""
    posts: int = 0
    aimed: int = 0
    hostile: int = 0            # includes aimed
    disruptive: int = 0
    weighted: float = 0.0
    post_cheat: int = 0
    reviews: int = 0
    complaints: int = 0
    praise: int = 0
    review_cheat: int = 0
    kinds: Counter = field(default_factory=Counter)

    def __iadd__(self, other):
        for k, v in vars(other).items():
            setattr(self, k, getattr(self, k) + v)
        return self


def disruptive_posts(posts):
    """Ids of posts that derail a topic, judged from its structure.

    Two patterns: the same two people trading SQUABBLE or more posts in a row where at
    least one is hostile, and one person posting the same message REPEATS or more times.
    """
    found, said, run = set(), Counter(), []

    def close(run):
        if len(run) >= SQUABBLE and len({p["author"] for p in run}) == 2 \
                and any(HOSTILE & classify_post(p["text"]).keys() for p in run):
            found.update(p["id"] for p in run)

    for p in posts:
        # Links are ignored: re-posting a trade offer in a trading topic is normal.
        words = re.sub(r"https?://\S+|\W+", " ", p["text"].lower()).split()
        key = (p["author"], " ".join(words))
        said[key] += 1
        if len(words) >= 3 and said[key] >= REPEATS:
            found.add(p["id"])
        if len({q["author"] for q in run} | {p["author"]}) > 2:
            close(run)
            # Keep the unbroken tail by the previous speaker; it may start the next run.
            tail = run[-1]["author"]
            while run and any(q["author"] != tail for q in run):
                run.pop(0)
        run.append(p)
    close(run)
    return found


def daily_counts(db, appid, start, end, examples=None):
    """Classify stored text and return {date: Counts}. Fills `examples` if given."""
    days = defaultdict(Counts)

    def day(ts):
        return days[datetime.fromtimestamp(ts, timezone.utc).date()]

    topics = defaultdict(list)
    # Whole topics are read even if only part is in the window, to see the structure.
    for p in db.execute(
            "SELECT * FROM posts WHERE topic IN (SELECT topic FROM posts WHERE appid = ? "
            "AND ts >= ? AND ts < ?) ORDER BY ts, id", (appid, start, end)):
        topics[p["topic"]].append(p)
    for posts in topics.values():
        derailing, per_author = disruptive_posts(posts), Counter()
        for p in posts:
            if not (start <= p["ts"] < end and p["english"]):
                continue
            per_author[p["author"]] += 1
            if per_author[p["author"]] > MAX_POSTS_PER_AUTHOR:
                continue
            hits, c = classify_post(p["text"]), day(p["ts"])
            kinds = set(hits)
            if p["id"] in derailing:
                kinds.add("thread disrupted")
            c.posts += 1
            c.aimed += bool(kinds & AIMED)
            c.hostile += bool(kinds & HOSTILE)
            c.disruptive += bool(kinds - HOSTILE)
            c.weighted += 1.0 if kinds & AIMED else 0.5 if kinds else 0.0
            c.post_cheat += mentions_cheaters(p["text"])
            c.kinds.update(kinds)
            if examples is not None and hits:
                kind, match = next(iter(hits.items()))
                examples.append((p["ts"], kind, snippet(p["text"], match)))
    for r in db.execute("SELECT * FROM reviews WHERE appid = ? AND ts >= ? AND ts < ? AND english",
                        (appid, start, end)):
        praise, complaint, rest = classify_review(r["text"])
        c = day(r["ts"])
        c.reviews += 1
        c.praise += praise
        c.complaints += bool(complaint)
        c.review_cheat += mentions_cheaters(r["text"])
        if examples is not None and complaint:
            examples.append((r["ts"], "review", snippet(rest, complaint)))
    return days


def score(c):
    """Turn totals into 0-100 scores. None where there's nothing to go on."""
    def rate(hits, n):
        return hits / n if n else None

    def capped(value, ceiling):
        return None if value is None else 100 * min(value / ceiling, 1)

    def blend(forum, reviews):
        if forum is None or reviews is None:
            return reviews if forum is None else forum
        return FORUM_WEIGHT * forum + (1 - FORUM_WEIGHT) * reviews

    forum = capped(rate(c.weighted, c.posts), FORUM_CEILING)
    reviews = None
    if c.reviews:
        # Half: how often players are complained about. Half: complaints versus praise,
        # smoothed by one of each so a couple of mentions can't max it out.
        balance = (c.complaints + 1) / (c.complaints + c.praise + 2)
        reviews = capped(c.complaints / c.reviews, REVIEW_CEILING) / 2 + 50 * balance
    out = {"toxicity": blend(forum, reviews), "forum": forum, "reviews": reviews,
           "cheating": blend(capped(rate(c.post_cheat, c.posts), CHEAT_CEILING),
                             capped(rate(c.review_cheat, c.reviews), CHEAT_CEILING))}
    return {k: None if v is None else round(v, 1) for k, v in out.items()}


def confidence(c):
    mentions = c.complaints + c.praise
    if c.reviews >= 300 and mentions >= 15:
        return "good" if c.posts >= 200 else "fair"
    return "fair" if c.reviews >= 300 or mentions >= 8 else "low"


def band(value):
    if value is None:
        return "no data"
    return ("low" if value < 25 else "moderate" if value < 45
            else "high" if value < 65 else "very high")


def total(days):
    c = Counts()
    for d in days:
        c += d
    return c


def history(db, game, days, window, now):
    """One row per day: that day's counts, plus scores over the trailing window.

    Single days hold too few posts to score, so scores use the window.
    """
    today = now // DAY
    first = today - days + 1
    counts = daily_counts(db, game["appid"], (first - window + 1) * DAY, now + 1)
    by_day = {(d.toordinal() - 719163): c for d, c in counts.items()}   # days since epoch
    rows = []
    for n in range(first, today + 1):
        c = by_day.get(n, Counts())
        span = total(by_day[k] for k in range(n - window + 1, n + 1) if k in by_day)
        row = {k: v for k, v in vars(c).items() if k not in ("kinds", "weighted")}
        rows.append({
            "date": datetime.fromtimestamp(n * DAY, timezone.utc).date().isoformat(),
            # Before the first check, only what was still online then could be collected.
            "backfilled": n < (game["first_check"] or 0) // DAY,
            **row, "window_posts": span.posts, "window_reviews": span.reviews,
            "confidence": confidence(span),
            **{f"{k}_score": v for k, v in score(span).items()}})
    return rows


# --- Output ------------------------------------------------------------------
def snippet(text, match, width=45):
    a, b = max(0, match.start() - width), min(len(text), match.end() + width)
    s = re.sub(r"\s+", " ", text[a:b]).strip()
    return ("…" if a else "") + s + ("…" if b < len(text) else "")


def clean(text):
    """Drop control characters: post text is untrusted and goes to a terminal."""
    return "".join(c for c in text if c.isprintable())


def num(value):
    return "-" if value is None else f"{value:.0f}"


def share(hits, n):
    return f"{hits} ({100 * hits / n:.1f}%)" if n else "0"


def print_report(db, game, days, examples):
    now = int(time.time())
    found = []
    c = total(daily_counts(db, game["appid"], now - days * DAY, now + 1, found).values())
    s = score(c)
    print(f"\n{clean(game['name'])} ({game['appid']}), last {days} days")
    if s["toxicity"] is None:
        print("  Nothing collected for this period.")
    else:
        print(f"  Toxicity  {num(s['toxicity']):>3}/100  {band(s['toxicity'])}"
              f"  (reviews {num(s['reviews'])}, forum {num(s['forum'])}; "
              f"confidence: {confidence(c)})")
        print(f"  Cheating  {num(s['cheating']):>3}/100  {band(s['cheating'])}")
        print(f"  {c.reviews} reviews: {share(c.complaints, c.reviews)} complain about players, "
              f"{share(c.praise, c.reviews)} praise them, "
              f"{share(c.review_cheat, c.reviews)} mention cheaters")
        print(f"  {c.posts} posts: {share(c.aimed, c.posts)} aimed at someone, "
              f"{share(c.hostile - c.aimed, c.posts)} otherwise hostile, "
              f"{share(c.disruptive, c.posts)} disruptive, "
              f"{share(c.post_cheat, c.posts)} mention cheaters")
        for kind, n in c.kinds.most_common():
            print(f"      {n:>4}  {kind}")
    if game["online"] == 0:
        print("  ! Steam doesn't list this as an online multiplayer game.")
    last = db.execute("SELECT notes FROM checks WHERE appid = ? ORDER BY ts DESC LIMIT 1",
                      (game["appid"],)).fetchone()
    if last and last["notes"]:
        print(f"  ! Last check: {clean(last['notes'])}")
    for title, items in (("reviews", [f for f in found if f[1] == "review"]),
                         ("posts", [f for f in found if f[1] != "review"])):
        if examples and items:
            print(f"  Latest matching {title}:")
            for _, kind, text in sorted(items, reverse=True)[:examples]:
                label = "" if kind == "review" else f"[{kind}] "
                print(f"    - {label}{clean(text)}")


def print_table(db, games, days):
    now, rows = int(time.time()), []
    for g in games:
        c = total(daily_counts(db, g["appid"], now - days * DAY, now + 1).values())
        rows.append((g["name"], score(c), confidence(c)))
    print(f"\n{'Game (last ' + str(days) + ' days)':<34}{'Toxicity':>9}  {'Band':<10}"
          f"{'Cheating':>9}  Confidence")
    for name, s, conf in sorted(rows, key=lambda r: (r[1]["toxicity"] is None,
                                                     r[1]["toxicity"] or 0)):
        print(f"{clean(name)[:33]:<34}{num(s['toxicity']):>9}  {band(s['toxicity']):<10}"
              f"{num(s['cheating']):>9}  {conf}")


# --- Commands ----------------------------------------------------------------
def find_games(db, names):
    """Look up stored games by app id, URL or name, without touching Steam."""
    if not names:
        return db.execute("SELECT * FROM games WHERE first_check IS NOT NULL").fetchall()
    out = []
    for q in names:
        m = re.fullmatch(r"\d+", q) or re.search(r"/app/(\d+)", q)
        row = db.execute("SELECT * FROM games WHERE appid = ? OR name = ? COLLATE NOCASE",
                         (int(m[m.lastindex or 0]) if m else -1, q)).fetchone()
        if row is None:
            raise SteamError(f"{q!r} hasn't been checked yet")
        out.append(row)
    return out


def run(args, db):
    steam = Steam(args.delay, verbose=not args.quiet)
    if args.command == "add":
        for q in args.games:
            appid = register(db, steam, q)
            db.execute("UPDATE games SET watched = 1 WHERE appid = ?", (appid,))
            print(f"Watching {find_games(db, [str(appid)])[0]['name']} ({appid})")
    elif args.command == "remove":
        for g in find_games(db, args.games):
            db.execute("UPDATE games SET watched = 0 WHERE appid = ?", (g["appid"],))
            print(f"No longer watching {g['name']} (collected data kept)")
    elif args.command == "list":
        for g in db.execute("SELECT * FROM games WHERE watched ORDER BY appid"):
            when = (datetime.fromtimestamp(g["last_attempt"]).strftime("%Y-%m-%d %H:%M")
                    if g["last_attempt"] else "never")
            print(f"{g['appid']:>8}  {clean(g['name']):<40} last checked {when}")
    elif args.command == "tick":
        appid = next_due(db, int(time.time()))
        if appid is not None:
            return 0 if check(db, steam, appid) else 1
    elif args.command == "check":
        ids = [register(db, steam, q) for q in args.games]
        ok = [check(db, steam, i) for i in ids]
        games = find_games(db, [str(i) for i in ids])
        for g in games:
            print_report(db, g, args.days, args.examples)
        if len(games) > 1:
            print_table(db, games, args.days)
        return 0 if all(ok) else 1
    elif args.command == "report":
        games = find_games(db, args.games)
        if args.games:
            for g in games:
                print_report(db, g, args.days, args.examples)
        if len(games) != 1 or not args.games:
            print_table(db, games, args.days)
    elif args.command == "history":
        now, out = int(time.time()), []
        for g in find_games(db, args.games):
            out.append({"appid": g["appid"], "name": g["name"], "window_days": args.window,
                        "days": history(db, g, args.days, args.window, now)})
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            for g in out:
                print(f"\n{clean(g['name'])}, {args.window}-day window")
                print(f"{'Date':<12}{'Toxicity':>9}{'Cheating':>9}{'Posts':>7}{'Reviews':>9}")
                for d in g["days"]:
                    print(f"{d['date']:<12}{num(d['toxicity_score']):>9}{num(d['cheating_score']):>9}"
                          f"{d['posts']:>7}{d['reviews']:>9}"
                          f"{'  backfilled' if d['backfilled'] else ''}")
    return 0


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return n


def main(argv=None):
    p = argparse.ArgumentParser(prog="steamtox", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=os.environ.get("STEAMTOX_DB", DEFAULT_DB),
                   help=f"database file (default {DEFAULT_DB}, or $STEAMTOX_DB)")
    p.add_argument("--delay", type=float, default=2.0, help="seconds between requests (default 2)")
    p.add_argument("-q", "--quiet", action="store_true", help="hide progress")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    def command(name, text, games=None, days=None):
        c = sub.add_parser(name, help=text)
        if games:
            c.add_argument("games", nargs=games, help="app id, store URL or name (quote names)")
        if days:
            c.add_argument("--days", type=positive, default=days,
                           help=f"period to cover (default {days})")
        return c

    command("add", "watch games daily", "+")
    command("remove", "stop watching games", "+")
    command("list", "show watched games")
    command("tick", "check at most one due game (for cron)")
    for name, text, games in (("check", "check games now and report", "+"),
                              ("report", "report from collected data", "*")):
        command(name, text, games, 90).add_argument(
            "--examples", type=int, default=3, help="matched text to show (default 3)")
    h = command("history", "daily series for graphing", "*", 90)
    h.add_argument("--window", type=positive, default=28,
                   help="days each score looks back over (default 28)")
    h.add_argument("--json", action="store_true", help="print JSON")
    args = p.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):    # legacy Windows consoles can't print hearts
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    with closing(open_db(args.db)) as db:
        try:
            return run(args, db)
        except SteamError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
