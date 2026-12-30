#!/usr/bin/env python3
"""Unit tests for extraction, sports filtering, URL dedupe, and classification."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from build_news import (  # noqa: E402
    Story,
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
        self.assertEqual(classify_topic(tech), "Business, Markets & Tech")

        weather = Story(
            "Possible 12 feet of snow in Sierra Nevada.",
            "https://weather.com/forecast",
            "https://weather.com/forecast",
            "weather.com",
        )
        self.assertEqual(classify_topic(weather), "Everything Else")

        politics = Story(
            "Ro Khanna announces South Carolina prayer breakfast.",
            "https://abcnews.com/Politics/rep-ro-khanna/story?id=1",
            "https://abcnews.com/Politics/rep-ro-khanna/story?id=1",
            "abcnews.com",
        )
        self.assertEqual(classify_topic(politics), "Politics & Government")
        self.assertEqual(len(DISPLAY_CATEGORIES), 5)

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
        state = {"seen": {"https://example.com/a": now.isoformat()}, "editions": [{"date": "2026-12-30"}]}
        picked, reason = select_new_stories([old, new], state, now, True)
        self.assertEqual([s.normalized for s in picked], ["https://example.com/c"])
        self.assertIn("later run", reason)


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
