"""Offline tests: python3 -m unittest -v

HTML fixtures follow the markup Steam served on 29 Dec 2026.
"""
import contextlib
import io
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import steamtox as s

NOW = int(time.time())
DAY = s.DAY


def comment(c):
    cid, author, ts, body = c
    return (f'<div class="commentthread_comment" id="comment_{cid}">'
            f'<a class="commentthread_author_link" data-miniprofile="{author}">x</a>'
            f'<div class="commentthread_comment_timestamp" data-timestamp="{ts}">now</div>'
            f'<div class="commentthread_comment_text">{body}</div></div>')


class Resp:
    status_code, headers = 200, {}

    def __init__(self, body):
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        return json.loads(self.text)


class FakeSteam:
    """A tiny Steam: topics = {gid: [comments]}, reviews = [(id, ts, text)]."""

    def __init__(self, topics=None, reviews=None):
        self.headers, self.cookies = {}, mock.Mock()
        self.topics, self.reviews = topics or {}, reviews or []
        self.calls, self.review_queries, self.broken = [], [], set()

    def last(self, gid):
        return max([NOW - 30 * DAY] + [c[2] for c in self.topics[gid]])

    def get(self, url, params=None, timeout=None):
        params = params or {}
        self.calls.append((url, params))
        if "storesearch" in url:
            return Resp({"items": [{"type": "app", "name": "Game Two", "id": 2},
                                   {"type": "app", "name": "Game", "id": 1}]})
        if "appdetails" in url:
            app = str(params["appids"])
            return Resp({app: {"success": True, "data": {
                "name": "Game" if app == "1" else f"Game {app}", "categories": [{"id": 1}]}}})
        if "GetAppReviews" in url:
            q = json.loads(params["input_json"])
            self.review_queries.append(q)
            rows = self.reviews if q["cursor"] == "*" else []
            return Resp({"response": {"cursor": "a+b=", "reviews": [
                {"recommendationid": i, "timestamp_created": ts, "review": t}
                for i, ts, t in sorted(rows, key=lambda r: -r[1])]}})
        if re.search(r"/app/\d+/discussions/$", url):
            if not self.topics:
                return Resp("<html></html>")
            return Resp("".join(
                f'<div class="rightbox_list_option"><a href="https://steamcommunity.com/app/1/'
                f'discussions/{n}/">{name}</a></div>'
                for n, name in ((3, "Read Me First"), (0, "General Discussions"))))
        if url.endswith("/discussions/0/"):
            return Resp("".join(
                f'<div class="forum_topic unread" data-gidforumtopic="{g}">'
                f'<a class="forum_topic_overlay" href="{url}{g}/"></a>'
                f'<div class="forum_topic_lastpost" data-timestamp="{self.last(g)}"></div></div>'
                for g in sorted(self.topics, key=self.last, reverse=True)))
        gid = url.rstrip("/").split("/")[-1]
        if gid in self.broken:
            r = Resp("")
            r.status_code = 404
            return r
        cs, page = self.topics[gid], params.get("ctp", 1)
        lo, hi = 15 * (page - 1), min(15 * page, len(cs))
        pre = "commentthread_ForumTopic_1_2_3_page"
        return Resp(
            f'<div class="forum_op" id="forum_op_{gid}">'
            '<a class="forum_op_author" data-miniprofile="1">op</a>'
            f'<div class="date" data-timestamp="{NOW - 30 * DAY}"></div>'
            '<div class="topic"> Matchmaking </div><div class="content">Is it any good?</div></div>'
            + "".join(map(comment, cs[lo:hi])) +
            f'<span id="{pre}start">{lo + 1}</span><span id="{pre}end">{hi}</span>'
            f'<span id="{pre}total">{len(cs)}</span>')

    def topic_calls(self):
        return [(u.rstrip("/").split("/")[-1], p.get("ctp", 1)) for u, p in self.calls
                if re.search(r"/discussions/0/\w+/$", u)]


class Rules(unittest.TestCase):
    def rules(self, text):
        return set(s.classify_post(text))

    def test_aimed_censored(self):
        for t in ("You ♥♥♥♥ cant help it", "YOUR ♥♥♥♥♥♥♥♥ position 4", "you're a ♥♥♥♥", "youre ♥♥♥♥",
                  "you’re such a ♥♥♥♥♥", "you are all ♥♥♥♥♥♥", "♥♥♥♥ you", "you ♥♥♥♥ing ♥♥♥♥"):
            self.assertIn("aimed, censored", self.rules(t), t)

    def test_censored_but_not_aimed(self):
        for t in ("♥♥♥♥ this patch is broken", "you are ♥♥♥♥ing right", "get your ♥♥♥♥ together",
                  "you ♥♥♥♥ed up", "a button ♥♥♥♥ you over", "your game is ♥♥♥♥"):
            self.assertFalse(self.rules(t), t)

    def test_aimed_uncensored(self):
        for t in ("You Are An Idiot", "youre trash", "your a bot", "you clowns", "ur so dumb"):
            self.assertIn("aimed, uncensored", self.rules(t), t)

    def test_hostile(self):
        for t in ("stfu", "cope", "skill issue", "Just get good.", "go cry about it"):
            self.assertIn("dismissive", self.rules(t), t)

    def test_disruption(self):
        for t in ("low IQ ragebait", "stop derailing the thread", "this is off topic", "nice bait",
                  "you're just trolling"):
            self.assertIn("disruption called out", self.rules(t), t)

    def test_clean_posts(self):
        for t in ("time to get good enemies", "uninstall and reinstall it", "stop baiting the killer",
                  "a bonfire of seething hate", "if you are a troll you get banned", "GTFO or run",
                  "are you using the latest driver?", "your bottom lane", "bait the boss first"):
            self.assertFalse(self.rules(t), t)

    def test_reviews(self):
        for t in ("horrible toxic community", "got called slurs", "I keep getting kicked",
                  "community is awful", "not only toxic but broken", "worst community of all time"):
            self.assertTrue(s.classify_review(t)[1], t)
        for t in ("not toxic", "yet to encounter any toxicity", "best community", "few griefers",
                  "the community is very welcoming", "it doesn't have a very toxic community"):
            praise, complaint, _ = s.classify_review(t)
            self.assertTrue(praise and not complaint, t)
        for t in ("like going back to a toxic ex", "toxic waste level is fun",
                  "not as bad as people make it out to be", "worst community support ever"):
            praise, complaint, _ = s.classify_review(t)
            self.assertFalse(praise or complaint, t)

    def test_cheaters(self):
        for t in ("so many cheaters", "every match has a hacker, hackers everywhere", "full of hacks",
                  "blatantly cheating", "aimbot in every lobby", "he was using cheats"):
            self.assertTrue(s.mentions_cheaters(t), t)
        for t in ("I have never used cheats, hacks", "Easy Anti-Cheat won't install", "cheat codes",
                  "I was not cheating", "no cheaters so far", "the hacking minigame is fun"):
            self.assertFalse(s.mentions_cheaters(t), t)

    def test_english(self):
        for t in ("skill issue", "You ♥♥♥♥ cant help but want to ruin everything huh", "+1", "♥♥♥♥♥",
                  "I die to cheaters every match and it is not fun", "https://example.com/que/de"):
            self.assertTrue(s.is_english(t), t)
        for t in ("У меня тоже такое часто", "¿alguien para jugar? no pido nada, solo que le echen ganas",
                  "还行", "ich habe das Spiel und es ist nicht gut", "이세상에서 제일"):
            self.assertFalse(s.is_english(t), t)


class Structure(unittest.TestCase):
    def posts(self, *rows):
        return [{"id": i, "author": a, "text": t} for i, (a, t) in enumerate(rows)]

    def test_squabble(self):
        fight = [("c", "hello there"), ("a", "no it isn't"), ("b", "yes it is"), ("a", "prove it"),
                 ("b", "you're an idiot"), ("c", "calm down both")]
        self.assertEqual(s.disruptive_posts(self.posts(*fight)), {1, 2, 3, 4})
        civil = [(a, t.replace("you're an idiot", "here you go")) for a, t in fight]
        self.assertEqual(s.disruptive_posts(self.posts(*civil)), set())

    def test_repeats(self):
        spam = self.posts(*[("a", "buy my skins now")] * 4, ("b", "buy my skins now"))
        self.assertEqual(s.disruptive_posts(spam), {2, 3})
        links = self.posts(*[("a", "https://steamcommunity.com/tradeoffer/new/?partner=1")] * 4)
        self.assertEqual(s.disruptive_posts(links), set())


class Scoring(unittest.TestCase):
    def test_order(self):
        nice = s.score(s.Counts(posts=400, reviews=600, praise=30, complaints=2))
        bad = s.score(s.Counts(posts=400, aimed=8, hostile=8, weighted=8, reviews=600, complaints=50))
        self.assertLess(nice["toxicity"], 10)
        self.assertGreater(bad["toxicity"], 65)

    def test_missing_source(self):
        only_reviews = s.score(s.Counts(reviews=600, complaints=60))
        self.assertEqual(only_reviews["toxicity"], only_reviews["reviews"])
        self.assertIsNone(s.score(s.Counts())["toxicity"])


class WithDatabase(unittest.TestCase):
    def setUp(self):
        self.db = s.open_db(":memory:")
        self.addCleanup(self.db.close)

    def steam(self, fake):
        return s.Steam(delay=0, session=fake, verbose=False)

    def check(self, fake):
        steam = self.steam(fake)
        appid = s.register(self.db, steam, "1")
        fake.calls.clear()
        self.assertTrue(s.check(self.db, steam, appid))

    def count(self, table):
        return self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_incremental(self):
        old = NOW - 2 * DAY
        fake = FakeSteam(
            {"t1": [(f"a{i}", i, old + i, f"comment number {i}") for i in range(40)],
             "t2": [("b0", 5, old, "the only reply here")]},
            [("r1", old, "the community is very toxic, avoid"), ("r2", old + 1, "good game"),
             ("r3", old + 2, "The community is very toxic, avoid")])
        self.check(fake)
        self.assertEqual(self.count("posts"), 43)       # 41 comments and 2 opening posts
        self.assertEqual(self.count("reviews"), 1)      # short and duplicate ones skipped
        self.assertEqual(fake.review_queries[0]["purchase_type"], 1)
        self.assertEqual(sorted(fake.topic_calls()), [("t1", 1), ("t1", 2), ("t1", 3), ("t2", 1)])

        self.check(fake)
        self.assertEqual(fake.topic_calls(), [])        # nothing changed, nothing fetched

        fake.topics["t1"] += [(f"n{i}", i, NOW, f"a new comment {i}") for i in range(10)]
        self.check(fake)
        self.assertEqual(self.count("posts"), 53)
        self.assertEqual(fake.topic_calls(), [("t1", 1), ("t1", 3), ("t1", 4)])

    def test_failed_topic_is_retried(self):
        fake = FakeSteam({"t1": [("a", 2, NOW - DAY, "a reply in here")]})
        fake.broken.add("t1")
        self.check(fake)
        self.assertEqual(self.count("posts"), 0)
        fake.broken.clear()
        self.check(fake)
        self.assertEqual(self.count("posts"), 2)

    def test_author_cap_and_quotes(self):
        rant = [(f"x{i}", 9, NOW - 100 + i, f"you are an idiot, reason {i}") for i in range(12)]
        quote = [("q", 8, NOW - 50, "<blockquote>you are an idiot</blockquote>Please be nice")]
        self.check(FakeSteam({"t1": rant + quote}))
        c = s.total(s.daily_counts(self.db, 1, NOW - DAY, NOW + 1).values())
        self.assertEqual((c.posts, c.aimed), (6, 5))

    def test_authors_are_hashed(self):
        self.check(FakeSteam({"t1": [("a", 123456789, NOW, "a reply in here")]}))
        for (author,) in self.db.execute("SELECT author FROM posts"):
            self.assertRegex(author, r"^[0-9a-f]{16}$")

    def test_no_forum(self):
        self.check(FakeSteam(reviews=[("r1", NOW, "the community is very toxic, avoid")]))
        c = s.total(s.daily_counts(self.db, 1, NOW - DAY, NOW + 1).values())
        self.assertIsNone(s.score(c)["forum"])
        self.assertIsNotNone(s.score(c)["toxicity"])

    def test_history(self):
        self.check(FakeSteam({"t1": [("a", 2, NOW - 3 * DAY, "you are an idiot"),
                                     ("b", 3, NOW, "a calm reply in here")]}))
        game = self.db.execute("SELECT * FROM games").fetchone()
        rows = s.history(self.db, game, 10, 2, NOW)
        self.assertEqual(len(rows), 10)
        self.assertEqual([r["aimed"] for r in rows], [0] * 6 + [1, 0, 0, 0])
        self.assertEqual([r["window_posts"] for r in rows][-5:], [0, 1, 1, 0, 1])
        self.assertEqual([r["backfilled"] for r in rows], [True] * 9 + [False])
        json.dumps(rows)

    def test_schedule_spreads_games_over_the_day(self):
        for appid in range(1, 5):
            self.db.execute("INSERT INTO games (appid, name, watched) VALUES (?, 'g', 1)", (appid,))
        runs, start = [], NOW // DAY * DAY
        for t in range(start, start + 4 * DAY, 900):        # a tick every 15 minutes
            appid = s.next_due(self.db, t)
            if appid:
                runs.append((t, appid))
                self.db.execute("UPDATE games SET last_attempt = ? WHERE appid = ?", (t, appid))
        last_day = [(t, a) for t, a in runs if t >= start + 3 * DAY]
        self.assertEqual([a for _, a in last_day], [1, 2, 3, 4])
        self.assertEqual([t - start - 3 * DAY for t, _ in last_day], [0, 21600, 43200, 64800])


class CommandLine(unittest.TestCase):
    def test_commands(self):
        fake = FakeSteam({"t1": [("a", 2, NOW, "you are an idiot")]},
                         [("r1", NOW, "the community is very toxic, avoid")])
        with tempfile.TemporaryDirectory() as tmp:
            def cli(*argv):
                out = io.StringIO()
                with mock.patch.object(s.requests, "Session", lambda: fake), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = s.main(["--db", str(Path(tmp) / "x" / "t.db"), "--delay", "0", *argv])
                return code, out.getvalue()

            self.assertEqual(cli("report", "1")[0], 1)
            self.assertIn("Watching Game (1)", cli("add", "game")[1])
            self.assertEqual(cli("tick")[0], 0)
            self.assertIn("1 (50.0%) aimed at someone", cli("report", "1")[1])
            self.assertIn("Confidence", cli("report")[1])
            data = json.loads(cli("history", "--json")[1])
            today = data[0]["days"][-1]
            self.assertEqual((today["posts"], today["reviews"], today["complaints"]), (1, 1, 1))
            self.assertGreater(today["toxicity_score"], 0)
            self.assertIn("28-day window", cli("history", "1")[1])
            self.assertIn("No longer watching", cli("remove", "Game")[1])
            self.assertEqual(cli("list")[1], "")


if __name__ == "__main__":
    unittest.main()
