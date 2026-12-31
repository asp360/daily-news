#!/usr/bin/env python3
"""Unit tests for extraction, sports filtering, URL dedupe, and classification."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from build_news import (  # noqa: E402
    ScrapeError,
    Story,
    build_site,
    merge_rss_gap_stories,
    classify_topic,
    dedupe_stories,
    extract_stories,
    is_quote_link,
    is_skippable,
    is_sports,
    normalize_url,
    select_new_stories,
)
from filters import DISPLAY_CATEGORIES  # noqa: E402
from should_publish import decide  # noqa: E402


SAMPLE_HTML = """
<html><body>
<ul class="wpd-top-links">
<li><a href="https://www.cnbc.com/2026/12/30/us-cuba-attack-trump-un.html" class="headline-link">Trump updates Cuba situation.</a></li>
<li><a href="https://www.cnbc.com/2026/12/30/us-cuba-attack-trump-un.html?utm_source=twitter" class="headline-link">‘Our patience is not unlimited. Marco is speaking to them daily, hourly.’</a></li>
<li><a href="https://www.espn.com/nfl/story/_/id/1/jets" class="headline-link">NY Jets were pissed, and they proved it.</a></li>
<li><a href="https://abcnews.com/amp/Politics/rep-ro-khanna/story?id=139245806" class="headline-link">Ro Khanna announces South Carolina prayer breakfast.</a></li>
<li><a href="https://www.cnbc.com/quotes/XAU=/" class="headline-link">Live quote on gold.</a></li>
<li><a href="https://citizenfreepress.com/breaking/cfp-annual-fund-drive-is-here/" class="headline-link">CFP ANNUAL FUND DRIVE IS HERE</a></li>
<li><a href="https://thenextweb.com/news/claude-code" class="headline-link">Claude AI creator stopped reading new code changes.</a></li>
<li><a href="https://weather.com/2026/12/29/forecast/regional/wet-new-year" class="headline-link">Possible 12 feet of snow in Sierra Nevada.</a></li>
</ul>
<div id="column-1"><a href="https://citizenfreepress.com/column-1/foo/" class="headline-link">Ignore column</a></div>
</body></html>
"""


class PipelineTests(unittest.TestCase):
    def test_extracts_only_top_stack(self):
        stories = extract_stories(SAMPLE_HTML)
        urls = [s.url for s in stories]
        self.assertTrue(any("cnbc.com/2026/12/30/us-cuba" in u for u in urls))
        self.assertFalse(any("column-1" in u for u in urls))
        self.assertFalse(any("citizenfreepress.com" in u for u in urls))

    def test_normalize_strips_tracking_amp_slash(self):
        a = normalize_url("https://abcnews.com/amp/Politics/rep-ro-khanna/story?id=139245806&utm_source=x")
        b = normalize_url("https://www.abcnews.com/Politics/rep-ro-khanna/story/?id=139245806")
        self.assertEqual(a, b)
        self.assertNotIn("utm_", a)
        self.assertNotIn("/amp/", a)

    def test_dedupe_keeps_descriptive_headline(self):
        stories = extract_stories(SAMPLE_HTML)
        cuba = [s for s in stories if "us-cuba-attack" in s.url]
        self.assertEqual(len(cuba), 2)
        deduped = dedupe_stories(cuba)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0].cfp_headline, "Trump updates Cuba situation.")

    def test_sports_filter(self):
        self.assertTrue(is_sports("NY Jets were pissed", "https://www.espn.com/nfl/story/_/id/1/jets"))
        self.assertTrue(is_sports("Major NBA trade involving Draymond Green.", "https://example.com/x"))
        self.assertTrue(
            is_sports(
                "Netflix outbids Fox Sports for World Cup TV rights.",
                "https://sports.yahoo.com/soccer/breaking-news/article/netflix",
            )
        )
        self.assertFalse(
            is_sports(
                "AI just blew massive hole in most famous climate graph — Hockey stick hell",
                "https://www.zerohedge.com/ai/hockey-schtick-ai-just-blew-huge-hole",
            )
        )
        self.assertFalse(
            is_sports(
                "Two National Guard F-16 fighter jets collide on runway",
                "https://www.nbcnews.com/news/us-news/jets",
            )
        )

    def test_quote_links(self):
        self.assertTrue(is_quote_link("Live quote on gold.", "https://www.cnbc.com/quotes/XAU=/"))
        self.assertTrue(is_quote_link("Follow Nasdaq futures, all night.", "https://www.cnbc.com/quotes/@ND.1/"))
        self.assertFalse(is_quote_link("Stocks turn positive in final hour.", "https://www.cnbc.com/2026/12/28/stock-market-today-live-updates.html"))

    def test_skip_internal(self):
        self.assertTrue(is_skippable("CFP ANNUAL FUND DRIVE IS HERE", "https://citizenfreepress.com/breaking/cfp-annual-fund-drive-is-here/"))

    def test_classifier_display_categories(self):
        tech = Story(
            "Claude AI creator stopped reading new code changes.",
            "https://thenextweb.com/news/claude-code",
            "https://thenextweb.com/news/claude-code",
            "thenextweb.com",
        )
        self.assertEqual(classify_topic(tech), "Tech & Science")

        weather = Story(
            "Possible 12 feet of snow in Sierra Nevada.",
            "https://weather.com/forecast",
            "https://weather.com/forecast",
            "weather.com",
        )
        self.assertEqual(classify_topic(weather), "U.S. News")

        politics = Story(
            "Ro Khanna announces South Carolina prayer breakfast.",
            "https://abcnews.com/Politics/rep-ro-khanna/story?id=1",
            "https://abcnews.com/Politics/rep-ro-khanna/story?id=1",
            "abcnews.com",
        )
        self.assertEqual(classify_topic(politics), "U.S. News")
        china = Story(
            "Weak economic numbers from China.",
            "https://www.cnbc.com/2026/12/31/chinas-factory-activity.html",
            "https://cnbc.com/2026/12/31/chinas-factory-activity.html",
            "cnbc.com",
        )
        self.assertEqual(classify_topic(china), "Money & Markets")
        world = Story(
            "China shows off new specialized plane for trips to Antarctica.",
            "https://thedailycpec.com/chinas-y-12e-aircraft",
            "https://thedailycpec.com/chinas-y-12e-aircraft",
            "thedailycpec.com",
        )
        self.assertEqual(classify_topic(world), "World News")
        self.assertEqual(len(DISPLAY_CATEGORIES), 5)

    def test_classifier_review_examples(self):
        cases = [
            ("London is phone snatching capitol of the world.", "World News"),
            ("Man parachutes off Leaning Tower of Pisa.", "Culture & Offbeat"),
            ("Is this city the new Dubai.", "World News"),
            ("Check out the IRGC dude screaming, cry harder.", "World News"),
            ("Tom Homan lays down the law.", "U.S. News"),
            ("El Sayed does not get what he wants — Fetterman does.", "U.S. News"),
            ("Watch Live | Natalie Winters hosts war room.", "U.S. News"),
            ("Sparks fly on CNN — ‘Obama dropped 26,000 bombs on 7 countries, in one year.’", "U.S. News"),
            ("F-16 jets involved in collision at Tucson airport belong to Taiwan.", "U.S. News"),
            ("IBM plans to dominate in quantum computing.", "Tech & Science"),
            ("Analyzing SpaceX revenue and profits — It’s not just Starlink.", "Money & Markets"),
            ("Broadcom is lending Oracle $16 billion to buy their own chip.", "Money & Markets"),
            ("Global banks brace for cyberattacks.", "Tech & Science"),
            ("$847 million Powerball prize still unclaimed.", "Culture & Offbeat"),
            ("Florida mall chaos as 150 teenagers brawl in front of shoppers — here’s the video.", "Culture & Offbeat"),
            ("NYC gay bar apologizes for streaming new Harry Potter series.", "Culture & Offbeat"),
            ("Taylor Sheridan had quite the afternoon.", "Culture & Offbeat"),
            ("New trend in luxury apartments.", "Culture & Offbeat"),
            ("TSA top finds in passenger luggage in 2026.", "Culture & Offbeat"),
            ("City apologizes for playing Nazi song.", "Culture & Offbeat"),
            ("This is the photo that made Peter Walker famous.", "Culture & Offbeat"),
            ("Deep dive into Open AI agent wedding — this piece is fascinating.", "Culture & Offbeat"),
        ]
        for headline, expected in cases:
            story = Story(headline, "https://example.com/story", "https://example.com/story", "example.com")
            self.assertEqual(classify_topic(story), expected, headline)
        snap = Story(
            "Snapchat agrees to pay $500 million fine.",
            "https://example.com/snap",
            "https://example.com/snap",
            "example.com",
        )
        self.assertIn(classify_topic(snap), {"U.S. News", "Tech & Science"})
        # Publisher domain is not a location signal.
        cnn = Story(
            "Tom Homan lays down the law.",
            "https://www.mediaite.com/media/tv/homan",
            "https://mediaite.com/media/tv/homan",
            "mediaite.com",
            article_headline="Border czar says Cuban illegal immigrants will be put on a plane",
        )
        self.assertEqual(classify_topic(cnn), "U.S. News")

    def test_first_run_uses_recent_timestamps(self):
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        recent = Story("New", "https://example.com/a", "https://example.com/a", "example.com")
        recent.published_at = (now - timedelta(hours=3)).isoformat()
        old = Story("Old", "https://example.com/b", "https://example.com/b", "example.com")
        old.published_at = (now - timedelta(hours=40)).isoformat()
        picked, reason = select_new_stories([recent, old], {"seen": {}, "editions": []}, now, True)
        self.assertEqual([s.normalized for s in picked], ["https://example.com/a"])
        self.assertIn("first run", reason)

    def test_later_run_uses_seen_store(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
        old = Story("Old", "https://example.com/a", "https://example.com/a", "example.com")
        new = Story("New", "https://example.com/c", "https://example.com/c", "example.com")
        state = {
            "seen": {"https://example.com/a": now.isoformat()},
            "editions": [{"date": "2026-12-30", "stories": [{"normalized": "https://example.com/a"}], "quotes": []}],
        }
        picked, reason = select_new_stories([old, new], state, now, True)
        self.assertEqual([s.normalized for s in picked], ["https://example.com/c"])
        self.assertIn("later run", reason)

    def test_empty_seen_state_uses_first_run_path(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
        recent = Story("New", "https://example.com/a", "https://example.com/a", "example.com")
        recent.published_at = (now - timedelta(hours=3)).isoformat()
        old = Story("Old", "https://example.com/b", "https://example.com/b", "example.com")
        old.published_at = (now - timedelta(days=10)).isoformat()
        state = {
            "seen": {},
            "editions": [{"date": "2026-12-30", "stories": [], "quotes": []}],
        }
        picked, reason = select_new_stories([recent, old], state, now, True)
        self.assertEqual([s.normalized for s in picked], ["https://example.com/a"])
        self.assertIn("first run", reason)


def _homepage_with_links(count: int, prefix: str = "story") -> str:
    items = []
    for i in range(count):
        items.append(
            f'<li><a href="https://example.com/{prefix}-{i}" class="headline-link">'
            f"Headline {prefix} {i} about politics and congress.</a></li>"
        )
    return '<ul class="wpd-top-links">' + "".join(items) + "</ul>"


class BuildGuardTests(unittest.TestCase):
    def test_near_empty_homepage_leaves_state_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            original = {
                "last_published_date": "2026-12-30",
                "last_published_at": "2026-12-30T16:31:58-05:00",
                "seen": {},
                "editions": [
                    {"date": "2026-12-30", "generated_at": "2026-12-30T16:31:58-05:00", "stories": [], "quotes": []}
                ],
            }
            state_path.write_text(json.dumps(original), encoding="utf-8")
            with self.assertRaises(ScrapeError):
                build_site(
                    Path(tmp) / "out",
                    homepage_html="<html><body>Just a moment...</body></html>",
                    stamps={},
                    skip_fetch=True,
                    state_path=state_path,
                    allow_rss_fallback=False,
                    now=datetime(2026, 12, 31, 10, 0, tzinfo=ZoneInfo("America/New_York")),
                )
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, original)

    def test_three_days_same_homepage_does_not_resurface_old_links(self):
        homepage = _homepage_with_links(120)
        stamps = {}
        now1 = datetime(2026, 12, 31, 10, 0, tzinfo=ZoneInfo("America/New_York"))
        # Half the links are older than 60 days but still on the homepage.
        for i in range(120):
            title = f"Headline story {i} about politics and congress."
            if i < 60:
                stamps[title] = now1 - timedelta(days=90)
            else:
                stamps[title] = now1 - timedelta(hours=2)
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            out = Path(tmp) / "out"
            first = build_site(
                out,
                homepage_html=homepage,
                stamps=stamps,
                skip_fetch=True,
                state_path=state_path,
                allow_rss_fallback=False,
                now=now1,
            )
            self.assertGreater(first["new_stories"], 0)
            self.assertLess(first["new_stories"], 120)
            day2 = build_site(
                out,
                homepage_html=homepage,
                stamps=stamps,
                skip_fetch=True,
                state_path=state_path,
                allow_rss_fallback=False,
                now=now1 + timedelta(days=1),
            )
            day3 = build_site(
                out,
                homepage_html=homepage,
                stamps=stamps,
                skip_fetch=True,
                state_path=state_path,
                allow_rss_fallback=False,
                now=now1 + timedelta(days=2),
            )
            self.assertEqual(day2["new_stories"], 0)
            self.assertEqual(day3["new_stories"], 0)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(state["seen"]), 120)
            # Old publish times must still be present because last_seen was refreshed.
            old_url = normalize_url("https://example.com/story-0")
            self.assertIn(old_url, state["seen"])


class RssGapTests(unittest.TestCase):
    def test_rss_gap_adds_recent_missing_story_not_old_one(self):
        homepage_story = Story(
            "Already on homepage.",
            "https://example.com/old",
            "https://example.com/old",
            "example.com",
        )
        since = datetime(2026, 12, 31, 2, 29, tzinfo=timezone.utc)
        rss_items = [
            {
                "title": "Oil prices jump on new Iran fears.",
                "link": "https://citizenfreepress.com/breaking/oil/",
                "url": "https://finance.yahoo.com/news/oil-prices-rise-more-2-015302131.html",
                "published_at": datetime(2026, 12, 31, 6, 18, tzinfo=timezone.utc),
            },
            {
                "title": "Ancient leftover headline.",
                "link": "https://citizenfreepress.com/breaking/old/",
                "url": "https://example.com/ancient",
                "published_at": datetime(2026, 12, 20, 6, 18, tzinfo=timezone.utc),
            },
        ]
        merged = merge_rss_gap_stories(
            [homepage_story],
            rss_items,
            since,
            seen={"https://example.com/old": {"last_seen": since.isoformat()}},
            resolver=lambda _link: None,
        )
        urls = [s.normalized for s in merged]
        self.assertIn("https://finance.yahoo.com/news/oil-prices-rise-more-2-015302131.html", urls)
        self.assertNotIn("https://example.com/ancient", urls)
        self.assertEqual(len(merged), 2)


class ScheduleTests(unittest.TestCase):
    def test_delayed_run_still_publishes_once(self):
        ny = ZoneInfo("America/New_York")
        delayed = datetime(2026, 12, 30, 11, 40, tzinfo=ny)
        ok, _ = decide(event_name="schedule", now=delayed, last_published_date="2026-12-29")
        self.assertTrue(ok)
        again, reason = decide(event_name="schedule", now=delayed, last_published_date="2026-12-30")
        self.assertFalse(again)
        self.assertIn("already published", reason)

    def test_before_5am_skips(self):
        ny = ZoneInfo("America/New_York")
        early = datetime(2026, 12, 30, 4, 10, tzinfo=ny)
        ok, _ = decide(event_name="schedule", now=early, last_published_date="2026-12-29")
        self.assertFalse(ok)

    def test_manual_always_publishes(self):
        ny = ZoneInfo("America/New_York")
        early = datetime(2026, 12, 30, 4, 10, tzinfo=ny)
        ok, _ = decide(event_name="workflow_dispatch", now=early, last_published_date="2026-12-30")
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
