#!/usr/bin/env python3
"""Build Aaron's daily news site from the Citizen Free Press homepage.

Stdlib only. Safe to run locally or in GitHub Actions.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import html as htmlmod
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from filters import (  # noqa: E402
    CULTURE_RULES,
    DISPLAY_CATEGORIES,
    HARD_NEWS_RULES,
    MONEY_RULES,
    TECH_DOMAINS,
    TECH_RULES,
    US_RULES,
    WORLD_RULES,
    QUOTE_HEADLINE_PATTERNS,
    QUOTE_PATH_MARKERS,
    SKIP_HEADLINE_PATTERNS,
    SKIP_HOSTS,
    SPORTS_DOMAINS,
    SPORTS_HOST_SUFFIXES,
    SPORTS_KEYWORDS,
    SPORTS_PATH_MARKERS,
    TOPIC_ORDER,
    TOPIC_RULES,
)

CFP_URL = "https://citizenfreepress.com/"
CFP_FEED = "https://citizenfreepress.com/feed/"
CFP_WP_POSTS = "https://citizenfreepress.com/wp-json/wp/v2/posts"
LIVE_SITE = "https://asp360.github.io/daily-news/"
STATE_PATH = ROOT / "data" / "state.json"
FIRST_RUN_HOURS = 24
SEEN_KEEP_DAYS = 60
EDITION_KEEP_DAYS = 30
MIN_STORY_LINKS = 100
NY = ZoneInfo("America/New_York")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "utm_name",
    "utm_cid",
    "utm_reader",
    "fbclid",
    "gclid",
    "gclsrc",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "igsh",
    "si",
    "feature",
    "ref",
    "ref_src",
    "ref_url",
    "s",
    "ncid",
    "ocid",
    "cmpid",
    "campaign_id",
    "sr_share",
    "taid",
    "yptr",
    "ncid",
    "srnd",
    "output",
    "amp",
    "usqp",
    "dicbo",
    "__twitter_impression",
    "shem",
    "smid",
    "partner",
    "soc_src",
    "soc_trk",
    "ncid",
    "mod",
    "reflink",
    "gift",
    "unlocked_article_code",
}
KEEP_QUERY_KEYS = {"v", "id", "story", "p", "page_id", "article_id", "tid", "t"}
SPORTS_KEYWORD_RES = [re.compile(p, re.I) for p in SPORTS_KEYWORDS]
SKIP_HEADLINE_RES = [re.compile(p, re.I) for p in SKIP_HEADLINE_PATTERNS]
QUOTE_HEADLINE_RES = [re.compile(p, re.I) for p in QUOTE_HEADLINE_PATTERNS]
TOPIC_KEYWORD_RES = {
    topic: [re.compile(p, re.I) for p in rules.get("keywords", ())]
    for topic, rules in TOPIC_RULES.items()
}
TITLE_SUFFIX_RE = re.compile(
    r"\s*[\|\-–—:]\s*(?:"
    r"cnn|fox news|nbc news|cbs news|abc news|bbc(?: news)?|reuters|"
    r"associated press|ap news|the new york times|new york times|nyt|"
    r"washington post|wall street journal|wsj|cnbc|bloomberg|yahoo(?: news)?|"
    r"nypost|new york post|daily mail|dailymail|the guardian|politico|"
    r"axios|the hill|breitbart|daily wire|npr|pbs|usa today|forbes|"
    r"business insider|techcrunch|the verge|wired|ars technica|"
    r"scientific american|people|mediaite|zerohedge|youtube|x"
    r")\s*$",
    re.I,
)


@dataclass
class Story:
    cfp_headline: str
    url: str
    normalized: str
    domain: str
    article_headline: str | None = None
    topic: str = "U.S. News"
    cfp_index: int = 0
    is_quote: bool = False
    published_at: str | None = None


@dataclass
class FetchResult:
    url: str
    headline: str | None
    error: str | None = None


class CfpHomepageParser(HTMLParser):
    """Collect headline links from CFP's main stack (`ul.wpd-top-links`)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._in_top = False
        self._in_a = False
        self._href = ""
        self._text: list[str] = []
        self._stack: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad = {k: (v or "") for k, v in attrs}
        cls = ad.get("class", "")
        self._stack.append((tag, cls))
        if tag == "ul" and "wpd-top-links" in cls.split():
            self._in_top = True
        if tag == "a" and self._in_top:
            self._in_a = True
            self._href = ad.get("href", "").strip()
            self._text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_a:
            text = re.sub(r"\s+", " ", "".join(self._text)).strip()
            if self._href:
                self.links.append((text, self._href))
            self._in_a = False
            self._href = ""
            self._text = []
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                closed_tag, closed_cls = self._stack[i]
                self._stack = self._stack[:i]
                if closed_tag == "ul" and "wpd-top-links" in closed_cls.split():
                    self._in_top = False
                break

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._text.append(data)


class ArticleMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.og_title = ""
        self.twitter_title = ""
        self.title = ""
        self.h1 = ""
        self._in_title = False
        self._in_h1 = False
        self._title_parts: list[str] = []
        self._h1_parts: list[str] = []
        self._got_h1 = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            prop = (ad.get("property") or ad.get("name") or "").lower()
            content = ad.get("content", "").strip()
            if not content:
                return
            if prop in {"og:title", "og:title:alt"} and not self.og_title:
                self.og_title = content
            elif prop in {"twitter:title"} and not self.twitter_title:
                self.twitter_title = content
        elif tag == "title" and not self.title:
            self._in_title = True
            self._title_parts = []
        elif tag == "h1" and not self._got_h1:
            self._in_h1 = True
            self._h1_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._in_title:
            self.title = re.sub(r"\s+", " ", "".join(self._title_parts)).strip()
            self._in_title = False
        elif tag == "h1" and self._in_h1:
            self.h1 = re.sub(r"\s+", " ", "".join(self._h1_parts)).strip()
            self._in_h1 = False
            if self.h1:
                self._got_h1 = True

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        elif self._in_h1:
            self._h1_parts.append(data)

    def best(self) -> str | None:
        for candidate in (self.og_title, self.twitter_title, self.title, self.h1):
            cleaned = clean_article_title(candidate)
            if cleaned:
                return cleaned
        return None


def host_of(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if ":" in host:
        host = host.split(":", 1)[0]
    return host


def registrable_domain(host: str) -> str:
    host = host.lower().removeprefix("www.")
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "gov"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def strip_amp(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path or "/"
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    if host.startswith("amp."):
        host = host[4:]
    if host.startswith("www.amp."):
        host = "www." + host[8:]

    path = re.sub(r"/amp(/|$)", r"\1", path)
    path = re.sub(r"\.amp(?=\.html?$)", "", path, flags=re.I)
    if path.endswith("/amp"):
        path = path[: -len("/amp")] or "/"

    for key in list(query):
        if key.lower() in {"amp", "output"}:
            vals = [v.lower() for v in query[key]]
            if key.lower() == "amp" or any(v in {"amp", "1", "true"} for v in vals):
                query.pop(key, None)

    new_query = urllib.parse.urlencode(
        [(k, v) for k, vs in query.items() for v in vs], doseq=True
    )
    return urllib.parse.urlunparse(
        (parsed.scheme, host, path, parsed.params, new_query, "")
    )


def canonicalize_special(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path or "/"
    query = urllib.parse.parse_qs(parsed.query)

    if host in {"youtu.be"}:
        vid = path.strip("/")
        if vid:
            return f"https://youtube.com/watch?v={vid}"
    if host in {"youtube.com", "m.youtube.com", "youtube-nocookie.com"}:
        if path.startswith("/shorts/"):
            vid = path.split("/")[2] if len(path.split("/")) > 2 else ""
            if vid:
                return f"https://youtube.com/watch?v={vid}"
        if path.startswith("/embed/"):
            vid = path.split("/")[2] if len(path.split("/")) > 2 else ""
            if vid:
                return f"https://youtube.com/watch?v={vid}"
        vid = (query.get("v") or [""])[0]
        if vid:
            return f"https://youtube.com/watch?v={vid}"
    if host in {"twitter.com", "mobile.twitter.com", "x.com", "mobile.x.com"}:
        host = "x.com"
        path = path.rstrip("/") or "/"
        return urllib.parse.urlunparse(("https", host, path, "", "", ""))
    if host in {"truthsocial.com"}:
        path = path.rstrip("/") or "/"
        return urllib.parse.urlunparse(("https", host, path, "", "", ""))
    return url


def normalize_url(url: str) -> str:
    url = htmlmod.unescape(url.strip())
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return ""
    url = strip_amp(url)
    url = canonicalize_special(url)
    parsed = urllib.parse.urlparse(url)
    scheme = "https"
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or "/"
    path = re.sub(r"/{2,}", "/", path)
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    # Drop AMP leftovers and index files.
    if path.endswith("/index.html") or path.endswith("/index.htm"):
        path = path.rsplit("/", 1)[0] or "/"

    kept: list[tuple[str, str]] = []
    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        lk = key.lower()
        if lk in TRACKING_PARAMS or lk.startswith("utm_"):
            continue
        kept.append((key, value))
    # Stable order so equivalent URLs dedupe even if param order differs.
    kept.sort(key=lambda kv: (kv[0].lower(), kv[1]))
    query = urllib.parse.urlencode(kept, doseq=True)
    return urllib.parse.urlunparse((scheme, host, path, "", query, ""))


def clean_article_title(title: str | None) -> str | None:
    if not title:
        return None
    text = htmlmod.unescape(title)
    text = re.sub(r"\s+", " ", text).strip()
    text = TITLE_SUFFIX_RE.sub("", text).strip(" -|–—:")
    if not text:
        return None
    lowered = text.lower()
    junk = {
        "just a moment...",
        "attention required! | cloudflare",
        "access denied",
        "403 forbidden",
        "404 not found",
        "page not found",
        "robot check",
        "are you a robot?",
        "twitter",
        "x",
        "youtube",
        "truth social",
        "log in",
        "sign in",
        "javascript is not available.",
        "javascript is not available",
        "too many requests",
        "error 429",
        "429 too many requests",
        "enable javascript",
        "please enable javascript",
        "checking your browser",
        "security check",
        "blocked",
        "forbidden",
        "not acceptable",
        "service unavailable",
        "error",
        "client challenge",
        "javascript is disabled",
        "instagram",
        "facebook",
        "what just happened?",
        "the reading room",
    }
    if lowered in junk or lowered.startswith("just a moment"):
        return None
    if "javascript is not available" in lowered:
        return None
    if lowered.startswith("too many requests"):
        return None
    if "enable javascript" in lowered and len(text) < 80:
        return None
    if "javascript is disabled" in lowered:
        return None
    if lowered == "client challenge":
        return None
    if len(text) < 8:
        return None
    return text[:240]


def headline_quality(text: str) -> tuple:
    t = text.strip()
    is_quote = bool(t) and t[0] in "\"'“‘" and t.rstrip(".")[-1:] in "\"'”’"
    vague = bool(
        re.match(
            r"^(this story|here's the|check this|watch |summary of|full story|no paywall)",
            t,
            re.I,
        )
    )
    words = len(re.findall(r"[A-Za-z0-9']+", t))
    return (0 if is_quote else 1, 0 if vague else 1, words, len(t))


def is_skippable(headline: str, url: str) -> bool:
    host = host_of(url)
    domain = registrable_domain(host)
    if not url or not headline:
        return True
    if host in SKIP_HOSTS or domain in SKIP_HOSTS:
        return True
    if any(rx.search(headline) for rx in SKIP_HEADLINE_RES):
        return True
    lowered = url.lower()
    if lowered.startswith(("javascript:", "mailto:", "#")):
        return True
    return False


def is_quote_link(headline: str, url: str) -> bool:
    path = urllib.parse.urlparse(url).path.lower()
    host = host_of(url)
    if any(marker in path for marker in QUOTE_PATH_MARKERS):
        return True
    if host in {"usdebtclock.org"} and "live" in headline.lower():
        return True
    return any(rx.search(headline) for rx in QUOTE_HEADLINE_RES)


def is_sports(headline: str, url: str) -> bool:
    host = host_of(url)
    domain = registrable_domain(host)
    path = urllib.parse.urlparse(url).path.lower()
    if host in SPORTS_DOMAINS or domain in SPORTS_DOMAINS:
        return True
    if any(host == s or host.endswith("." + s) for s in SPORTS_HOST_SUFFIXES):
        return True
    if any(marker in path for marker in SPORTS_PATH_MARKERS):
        return True
    # Keywords apply to the CFP headline only so URL slugs like
    # "hockey-schtick" do not trip the sports filter.
    return any(rx.search(headline) for rx in SPORTS_KEYWORD_RES)


def _domain_hit(host: str, domain: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or domain == d or host.endswith("." + d) for d in domains)


def _rule_score(text: str, rules: tuple[tuple[str, int], ...]) -> int:
    if not text:
        return 0
    return sum(weight for pattern, weight in rules if re.search(pattern, text, re.I))


def _headline_score(story: Story, rules: tuple[tuple[str, int], ...]) -> int:
    """CFP headline counts double so a fetched title cannot relocate the story."""
    article = story.article_headline or ""
    if article.lower() in {"archive.ph", "archive.is", "archive.today"}:
        article = ""
    return 2 * _rule_score(story.cfp_headline or "", rules) + _rule_score(article, rules)


def classify_topic(story: Story) -> str:
    host = host_of(story.url)
    domain = registrable_domain(host)
    money = _headline_score(story, MONEY_RULES)
    tech = _headline_score(story, TECH_RULES)
    if _domain_hit(host, domain, TECH_DOMAINS):
        tech += 2
    culture = _headline_score(story, CULTURE_RULES)
    hard = _headline_score(story, HARD_NEWS_RULES)
    us = _headline_score(story, US_RULES)
    world = _headline_score(story, WORLD_RULES)
    text = f"{story.cfp_headline or ''} {story.article_headline or ''}"

    finance_lead = bool(
        re.search(
            r"\b(revenue|profits?|earnings|lending|loan|bankrupt|financ(?:e|ing)|stocks?|fed|inflation|tariff|crypto|bitcoin|econom(?:y|ic)|futures)\b",
            text,
            re.I,
        )
    )
    cyber_lead = bool(re.search(r"\b(cyber|hack(?:ed|ers|ing|s)?|spyware)\b", text, re.I))
    policy_lead = bool(
        re.search(r"\b(law|laws|ban|court|congress|senate|white house|settlement|fine)\b", text, re.I)
    )

    # Company finance and deals beat a tech label. Cyber defense stays in Tech.
    if money >= 4 and (finance_lead or money >= tech) and not (cyber_lead and not finance_lead):
        return "Money & Markets"
    culture_lead = bool(
        re.search(r"\b(wedding|powerball|lottery|celebrity|parachut|brawl|harry potter)\b", text, re.I)
    )
    # A wedding or similar oddity can mention AI and still be culture.
    if culture_lead and culture >= 6 and hard < 4 and money < 4:
        return "Culture & Offbeat"
    # Laws, bans, and court fights stay with the place, even when the topic is social media.
    if tech >= 4 and not (policy_lead and not cyber_lead and money < 4 and (us >= 3 or world >= 3)):
        return "Tech & Science"

    # Human-interest, viral, entertainment, and oddities, unless this is hard news.
    if culture >= 4 and hard < 4 and culture >= us and culture >= world:
        return "Culture & Offbeat"
    if culture >= 6 and hard < culture and money < 4 and tech < 6:
        return "Culture & Offbeat"

    if world > us and world >= 3:
        return "World News"
    if us > world and us >= 3:
        return "U.S. News"
    if us and world:
        # A U.S. city or state where the event happened beats a foreign owner.
        if re.search(
            r"\b(tucson|florida|california|texas|nyc|new york|hawaii|minnesota|arizona|airport|mar[- ]?lago)\b",
            story.cfp_headline or "",
            re.I,
        ) and us >= 3:
            return "U.S. News"
        # A named foreign country in the CFP headline is World, unless a U.S. place is the scene.
        if world >= us and re.search(
            r"\b(china|chinese|russia|ukraine|iran|israel|taiwan|cuba|cuban|london|dubai|pisa|irgc|greece|italy|france)\b",
            story.cfp_headline or "",
            re.I,
        ):
            return "World News"
        if us >= world:
            return "U.S. News"
        return "World News"
    if culture >= 4 and hard < 4:
        return "Culture & Offbeat"
    if world >= 3:
        return "World News"
    return "U.S. News"


BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
    "Referer": "https://citizenfreepress.com/",
}


def _decode_body(data: bytes, encoding: str | None) -> bytes:
    enc = (encoding or "").lower()
    if enc == "gzip" or data[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(data)
        except Exception:
            return data
    return data


def http_get_full(url: str, timeout: float, max_bytes: int = 400_000) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, headers=BROWSER_HEADERS, method="GET")
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        status = getattr(resp, "status", 200) or 200
        final_url = resp.geturl()
        raw = resp.read(max_bytes + 1)
        data = _decode_body(raw[:max_bytes], resp.headers.get("Content-Encoding"))
        return status, data, final_url


def http_get(url: str, timeout: float, max_bytes: int = 400_000) -> tuple[bytes, str]:
    _status, data, final_url = http_get_full(url, timeout=timeout, max_bytes=max_bytes)
    return data, final_url


def curl_get(url: str, timeout: float, max_bytes: int = 2_000_000) -> tuple[int, bytes]:
    cmd = [
        "curl",
        "-sL",
        "--compressed",
        "--max-time",
        str(int(timeout)),
        "-A",
        USER_AGENT,
        "-H",
        "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "-H",
        "Accept-Language: en-US,en;q=0.9",
        "-w",
        "\n%{http_code}",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"curl exit {proc.returncode}")
    body, _, code = proc.stdout.rpartition(b"\n")
    try:
        status = int(code.decode().strip() or "0")
    except ValueError:
        status = 0
    return status, body[:max_bytes]


def looks_like_challenge(text: str) -> bool:
    low = text.lower()
    markers = (
        "just a moment",
        "cf-browser-verification",
        "challenge-platform",
        "attention required",
        "enable javascript and cookies",
        "checking your browser",
    )
    return any(m in low for m in markers)


def log_fetch_problem(label: str, status: int | None, body: str) -> None:
    snippet = re.sub(r"\s+", " ", body[:240]).strip()
    print(f"{label}: status={status} bytes={len(body)} snippet={snippet!r}")


def fetch_text_with_retries(url: str, timeout: float, max_bytes: int, label: str) -> str:
    last_text = ""
    last_status: int | None = None
    for attempt in range(1, 4):
        try:
            status, data, _final = http_get_full(url, timeout=timeout, max_bytes=max_bytes)
            text = data.decode("utf-8", errors="replace")
            last_text, last_status = text, status
            print(f"{label} urllib attempt {attempt}: status={status} bytes={len(text)}")
            if status == 200 and text and not looks_like_challenge(text):
                return text
            log_fetch_problem(f"{label} urllib attempt {attempt} unusable", status, text)
        except Exception as exc:  # noqa: BLE001
            print(f"{label} urllib attempt {attempt} failed: {type(exc).__name__}: {exc}")
        time.sleep(min(2 ** attempt, 8))
    try:
        status, data = curl_get(url, timeout=timeout, max_bytes=max_bytes)
        text = data.decode("utf-8", errors="replace")
        print(f"{label} curl fallback: status={status} bytes={len(text)}")
        if status == 200 and text and not looks_like_challenge(text):
            return text
        log_fetch_problem(f"{label} curl unusable", status, text)
        last_text, last_status = text, status
    except Exception as exc:  # noqa: BLE001
        print(f"{label} curl fallback failed: {type(exc).__name__}: {exc}")
    if last_text:
        log_fetch_problem(f"{label} giving up", last_status, last_text)
    return last_text


def cache_bust(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query.append(("nocache", str(int(time.time()))))
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(query)))


def fetch_cfp_homepage(timeout: float = 30.0) -> str:
    return fetch_text_with_retries(
        cache_bust(CFP_URL), timeout=timeout, max_bytes=2_000_000, label="homepage"
    )


def extract_external_from_post(html: str) -> str | None:
    hrefs = re.findall(r'href=["\'](https?://[^"\']+)', html, flags=re.I)
    for href in hrefs:
        host = host_of(href)
        if host and "citizenfreepress.com" not in host:
            return href
    return None


def fetch_rss_items(timeout: float = 30.0) -> list[dict]:
    feed = fetch_text_with_retries(cache_bust(CFP_FEED), timeout=timeout, max_bytes=3_000_000, label="rss-items")
    try:
        root = ET.fromstring(feed.encode("utf-8"))
    except Exception:
        log_fetch_problem("rss-items parse failed", None, feed)
        return []
    items = []
    for item in root.findall("./channel/item"):
        title = normalize_title(item.findtext("title") or "")
        link = (item.findtext("link") or "").strip()
        pub = parse_when(item.findtext("pubDate"))
        if title and link and pub:
            items.append({"title": title, "link": link, "published_at": pub})
    return items


def resolve_cfp_post_url(post_url: str, timeout: float = 12.0) -> str | None:
    html = fetch_text_with_retries(cache_bust(post_url), timeout=timeout, max_bytes=200_000, label="cfp-post")
    return extract_external_from_post(html) if html else None


def merge_rss_gap_stories(
    stories: list[Story],
    rss_items: list[dict],
    since: datetime | None,
    seen: dict,
    resolver=None,
) -> list[Story]:
    """Add recent RSS stories missing from a stale homepage, without reviving old links."""
    if since is None:
        return stories
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    home_titles = {normalize_title(s.cfp_headline) for s in stories}
    home_urls = {s.normalized for s in stories}
    resolver = resolver or resolve_cfp_post_url
    added = 0
    next_index = (max((s.cfp_index for s in stories), default=-1) + 1)
    for item in rss_items:
        when = item.get("published_at")
        if not isinstance(when, datetime):
            when = parse_when(when)
        if when is None or when <= since:
            continue
        title = normalize_title(item.get("title") or "")
        if not title or title in home_titles:
            continue
        external = item.get("url") or resolver(item.get("link") or "")
        if not external:
            continue
        if is_skippable(title, external) or is_sports(title, external):
            continue
        normalized = normalize_url(external)
        if not normalized or normalized in home_urls or normalized in seen:
            continue
        stories.append(
            Story(
                cfp_headline=title,
                url=external,
                normalized=normalized,
                domain=registrable_domain(host_of(normalized)),
                cfp_index=next_index,
                is_quote=is_quote_link(title, external) or is_quote_link(title, normalized),
                published_at=when.astimezone(timezone.utc).isoformat(),
            )
        )
        home_titles.add(title)
        home_urls.add(normalized)
        next_index += 1
        added += 1
    if added:
        print(f"RSS gap fill added {added} stories missing from the homepage")
    return stories


def homepage_from_rss_posts(timeout: float = 20.0, limit: int = 180) -> str:
    """Rebuild a homepage-like stack from RSS items and each post's outbound link."""
    feed = fetch_text_with_retries(cache_bust(CFP_FEED), timeout=timeout, max_bytes=3_000_000, label="rss-fallback")
    try:
        root = ET.fromstring(feed.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        log_fetch_problem("rss-fallback parse failed", None, feed)
        print(f"rss-fallback parse error: {type(exc).__name__}")
        return ""
    items = root.findall("./channel/item")[:limit]
    rows: list[str] = []
    for item in items:
        title = normalize_title(item.findtext("title") or "")
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue
        try:
            post_html = fetch_text_with_retries(link, timeout=min(timeout, 12.0), max_bytes=200_000, label="cfp-post")
        except Exception:
            continue
        external = extract_external_from_post(post_html)
        if not external:
            continue
        rows.append(
            f'<li><a href="{htmlmod.escape(external, quote=True)}" class="headline-link">'
            f"{htmlmod.escape(title)}</a></li>"
        )
    if not rows:
        return ""
    print(f"RSS fallback rebuilt {len(rows)} story links")
    return '<ul class="wpd-top-links">' + "".join(rows) + "</ul>"


def extract_stories(homepage_html: str) -> list[Story]:
    parser = CfpHomepageParser()
    parser.feed(homepage_html)
    stories: list[Story] = []
    for idx, (headline, href) in enumerate(parser.links):
        href = urllib.parse.urljoin(CFP_URL, href)
        if is_skippable(headline, href):
            continue
        normalized = normalize_url(href)
        if not normalized:
            continue
        stories.append(
            Story(
                cfp_headline=headline,
                url=href,
                normalized=normalized,
                domain=registrable_domain(host_of(normalized)),
                cfp_index=idx,
                is_quote=is_quote_link(headline, href) or is_quote_link(headline, normalized),
            )
        )
    return stories


def dedupe_stories(stories: Iterable[Story]) -> list[Story]:
    best: dict[str, Story] = {}
    order: list[str] = []
    for story in stories:
        key = story.normalized
        if key not in best:
            best[key] = story
            order.append(key)
            continue
        current = best[key]
        if headline_quality(story.cfp_headline) > headline_quality(current.cfp_headline):
            # Keep earliest CFP position so Top Stories still reflects the stack.
            story.cfp_index = min(story.cfp_index, current.cfp_index)
            story.is_quote = story.is_quote or current.is_quote
            best[key] = story
        else:
            current.cfp_index = min(story.cfp_index, current.cfp_index)
            current.is_quote = current.is_quote or story.is_quote
    return [best[k] for k in order]


def fetch_article_headline(url: str, timeout: float) -> FetchResult:
    try:
        data, final_url = http_get(url, timeout=timeout, max_bytes=350_000)
    except Exception as exc:  # noqa: BLE001 - network failures are expected
        return FetchResult(url=url, headline=None, error=type(exc).__name__)
    # Skip obvious non-HTML payloads.
    head = data[:200].lstrip().lower()
    if head.startswith(b"%pdf") or head.startswith(b"\x89png") or head.startswith(b"\xff\xd8"):
        return FetchResult(url=url, headline=None, error="non-html")
    text = data.decode("utf-8", errors="replace")
    parser = ArticleMetaParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001
        return FetchResult(url=url, headline=None, error="parse")
    headline = parser.best()
    # If the page redirected to a login wall with a generic title, drop it.
    if headline and registrable_domain(host_of(final_url)) in {"x.com", "twitter.com"}:
        if headline.lower() in {"x", "twitter"}:
            headline = None
    return FetchResult(url=url, headline=headline)
def fetch_headlines(
    stories: list[Story],
    timeout: float = 8.0,
    workers: int = 8,
) -> dict[str, str | None]:
    cache: dict[str, str | None] = {}
    urls = []
    seen = set()
    for story in stories:
        if story.is_quote:
            cache[story.normalized] = None
            continue
        if story.normalized in seen:
            continue
        seen.add(story.normalized)
        urls.append(story.url)

    def work(u: str) -> FetchResult:
        return fetch_article_headline(u, timeout=timeout)

    done = 0
    total = len(urls)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {pool.submit(work, u): u for u in urls}
        for fut in concurrent.futures.as_completed(future_map):
            original = future_map[fut]
            result = fut.result()
            key = normalize_url(original)
            cache[key] = result.headline
            done += 1
            if done % 25 == 0 or done == total:
                print(f"  fetched headlines {done}/{total}", flush=True)
    return cache


def similar_headline(a: str, b: str) -> bool:
    def norm(s: str) -> str:
        s = s.lower()
        s = re.sub(r"[^a-z0-9]+", " ", s)
        return re.sub(r"\s+", " ", s).strip()

    return norm(a) == norm(b)


def slugify(name: str) -> str:
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "section"


def format_et(dt: datetime) -> str:
    return dt.strftime("%A, %B %-d, %Y")


def format_et_time(dt: datetime) -> str:
    return dt.strftime("%-I:%M %p ET")


def normalize_title(title: str) -> str:
    text = htmlmod.unescape(title or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        if value.endswith("Z"):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        try:
            return parsedate_to_datetime(value)
        except Exception:
            return None


def fetch_cfp_timestamps(timeout: float = 30.0) -> dict[str, datetime]:
    """Map normalized CFP headline -> publish time from RSS, then WP REST."""
    stamps: dict[str, datetime] = {}
    try:
        feed = fetch_text_with_retries(cache_bust(CFP_FEED), timeout=timeout, max_bytes=3_000_000, label="rss")
        root = ET.fromstring(feed.encode("utf-8"))
        for item in root.findall("./channel/item"):
            title = normalize_title(item.findtext("title") or "")
            pub = item.findtext("pubDate")
            when = parse_when(pub) if pub else None
            if title and when:
                stamps[title] = when
        if stamps:
            print(f"RSS timestamps: {len(stamps)}")
            return stamps
        log_fetch_problem("RSS parsed but had no timestamps", None, feed)
    except Exception as exc:  # noqa: BLE001
        print(f"RSS timestamp fetch failed: {type(exc).__name__}")

    # Fallback: WordPress REST API, newest pages first.
    try:
        page = 1
        while page <= 12:
            url = (
                f"{CFP_WP_POSTS}?per_page=100&page={page}"
                "&_fields=date_gmt,title"
            )
            data, _ = http_get(url, timeout=timeout, max_bytes=1_500_000)
            posts = json.loads(data.decode("utf-8", errors="replace"))
            if not isinstance(posts, list) or not posts:
                break
            for post in posts:
                title = normalize_title((post.get("title") or {}).get("rendered") or "")
                when = parse_when(post.get("date_gmt"))
                if title and when:
                    stamps[title] = when
            if len(posts) < 100:
                break
            page += 1
        print(f"WP REST timestamps: {len(stamps)}")
    except Exception as exc:  # noqa: BLE001
        print(f"WP REST timestamp fetch failed: {type(exc).__name__}")
    return stamps


def lookup_published_at(headline: str, stamps: dict[str, datetime]) -> datetime | None:
    key = normalize_title(headline)
    if key in stamps:
        return stamps[key]
    # RSS titles are occasionally truncated; allow a prefix match.
    if len(key) >= 40:
        for title, when in stamps.items():
            if title.startswith(key[:40]) or key.startswith(title[:40]):
                return when
    return None


def attach_timestamps(stories: list[Story], stamps: dict[str, datetime]) -> None:
    for story in stories:
        when = lookup_published_at(story.cfp_headline, stamps)
        if when:
            story.published_at = when.astimezone(timezone.utc).isoformat()


def empty_state() -> dict:
    return {
        "last_published_date": None,
        "last_published_at": None,
        "seen": {},
        "editions": [],
    }


def load_state(path: Path = STATE_PATH) -> dict:
    if not path.exists():
        return empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return empty_state()
    data.setdefault("seen", {})
    data.setdefault("editions", [])
    return data


def save_state(state: dict, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def seen_last_seen(value) -> str | None:
    if isinstance(value, dict):
        return value.get("last_seen") or value.get("published_at") or value.get("first_seen")
    if isinstance(value, str):
        return value
    return None


def migrate_seen_entry(value, now_iso: str) -> dict:
    if isinstance(value, dict):
        last_seen = value.get("last_seen") or value.get("published_at") or value.get("first_seen") or now_iso
        return {
            "last_seen": last_seen,
            "published_at": value.get("published_at"),
            "first_seen": value.get("first_seen") or last_seen,
        }
    stamp = value if isinstance(value, str) and value else now_iso
    return {"last_seen": stamp, "published_at": stamp, "first_seen": stamp}


def prune_state(state: dict, now: datetime) -> None:
    cutoff_seen = (now - timedelta(days=SEEN_KEEP_DAYS)).astimezone(timezone.utc)
    now_iso = now.astimezone(timezone.utc).isoformat()
    kept_seen = {}
    for url, raw in (state.get("seen") or {}).items():
        entry = migrate_seen_entry(raw, now_iso)
        when = parse_when(entry.get("last_seen"))
        # Keep links still being observed; drop only those absent for 60 days.
        if when is None or when >= cutoff_seen:
            kept_seen[url] = entry
    state["seen"] = kept_seen

    cutoff_ed = (now.astimezone(NY) - timedelta(days=EDITION_KEEP_DAYS)).strftime("%Y-%m-%d")
    editions = [ed for ed in state.get("editions") or [] if ed.get("date", "") >= cutoff_ed]
    editions.sort(key=lambda ed: ed.get("date", ""), reverse=True)
    state["editions"] = editions[:EDITION_KEEP_DAYS]


def story_from_dict(raw: dict) -> Story:
    return Story(
        cfp_headline=raw.get("cfp_headline") or "",
        url=raw.get("url") or "",
        normalized=raw.get("normalized") or "",
        domain=raw.get("domain") or "",
        article_headline=raw.get("article_headline"),
        topic=raw.get("topic") or "U.S. News",
        cfp_index=int(raw.get("cfp_index") or 0),
        is_quote=bool(raw.get("is_quote")),
        published_at=raw.get("published_at"),
    )


def story_to_dict(story: Story) -> dict:
    return {
        "cfp_headline": story.cfp_headline,
        "url": story.url,
        "normalized": story.normalized,
        "domain": story.domain,
        "article_headline": story.article_headline,
        "topic": story.topic,
        "cfp_index": story.cfp_index,
        "is_quote": story.is_quote,
        "published_at": story.published_at,
    }


def select_new_stories(
    stories: list[Story],
    state: dict,
    now: datetime,
    stamps_available: bool,
) -> tuple[list[Story], str]:
    """Return today's new stories and a short reason string."""
    seen = state.get("seen") or {}
    editions = state.get("editions") or []
    nonempty_editions = [
        ed
        for ed in editions
        if (ed.get("stories") or ed.get("quotes"))
    ]
    # Empty seen-store or editions with 0 stories are treated as a first run
    # so a failed scrape cannot flood the next edition with the backlog.
    if not nonempty_editions or not seen:
        if stamps_available:
            cutoff = now.astimezone(timezone.utc) - timedelta(hours=FIRST_RUN_HOURS)
            picked = []
            for story in stories:
                when = parse_when(story.published_at)
                if when and when >= cutoff:
                    picked.append(story)
            return picked, f"first run: CFP timestamps within last {FIRST_RUN_HOURS}h"
        # No timestamps: take the top of the stack as a sensible first edition.
        picked = stories[:80]
        return picked, "first run: no timestamps, used top of CFP stack"

    picked = [s for s in stories if s.normalized not in seen]
    return picked, "later run: homepage links not seen before"


class ScrapeError(RuntimeError):
    pass


CSS = r"""
:root {
  color-scheme: light dark;
  --bg: #f6f3ee;
  --fg: #1b1b1b;
  --muted: #5c5c5c;
  --card: #fffdf9;
  --line: #ddd6cc;
  --link: #0b3d91;
  --link-visited: #5a3d8a;
  --accent: #8a1c1c;
  --chip: #efe8de;
  --ok: #1f7a3a;
  --ok-bg: #e5f6ea;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #121212;
    --fg: #f1f1f1;
    --muted: #b0b0b0;
    --card: #1c1c1c;
    --line: #333;
    --link: #8ab4f8;
    --link-visited: #c4a7e7;
    --accent: #f0a0a0;
    --chip: #2a2a2a;
    --ok: #7ddea0;
    --ok-bg: #1b3324;
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  font-size: 1.05rem;
  line-height: 1.5;
  background: var(--bg);
  color: var(--fg);
}
a { color: var(--link); }
a:visited { color: var(--link-visited); }
.wrap { max-width: 54rem; margin: 0 auto; padding: 1.6rem 1.75rem 3.2rem; }
header.site { padding: 0.2rem 0 1rem; border-bottom: 1px solid var(--line); margin-bottom: 1.15rem; }
h1 { font-size: 2rem; line-height: 1.15; margin: 0 0 0.4rem; letter-spacing: -0.02em; }
.meta { color: var(--muted); font-size: 0.95rem; margin: 0; }
.toolbar { display: flex; flex-wrap: wrap; gap: 0.6rem; align-items: center; margin-top: 0.7rem; }
.toolbar label { font-size: 0.9rem; color: var(--muted); }
section.day, details.archive-bin, details.cat {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 12px;
  margin: 0 0 0.85rem;
  padding: 0.15rem 0.85rem 0.55rem;
}
details.day-body > summary, details.archive-bin > summary, details.cat > summary {
  cursor: pointer;
  font-weight: 700;
  padding: 0.7rem 0;
  list-style: none;
}
details.day-body > summary { font-size: 1.15rem; display: flex; justify-content: flex-start; gap: 0.45rem; align-items: baseline; }
details.day-body > summary::after { float: none; margin-left: auto; }
details.cat { margin: 0.45rem 0; background: transparent; }
details.cat > summary { font-size: 1.02rem; }
details > summary::-webkit-details-marker { display: none; }
details > summary::after { content: "▾"; float: right; color: var(--muted); font-weight: 400; }
details:not([open]) > summary::after { content: "▸"; }
.story { padding: 0.85rem 0; border-top: 1px solid var(--line); }
.story:first-of-type { border-top: 0; }
.story h2 { font-size: 1.22rem; line-height: 1.32; margin: 0 0 0.28rem; font-weight: 700; }
.story h2 a { text-decoration: none; }
.story h2 a:hover { text-decoration: underline; }
.article-hed { margin: 0.1rem 0 0.15rem; font-size: 0.98rem; font-weight: 500; }
.source { margin: 0; color: var(--muted); font-size: 0.82rem; }
.quotes { margin: 0.35rem 0 0.15rem; font-size: 0.92rem; color: var(--muted); }
.quotes a { margin-right: 0.55rem; }
.day-actions {
  display: flex; flex-wrap: wrap; gap: 0.6rem; align-items: center;
  margin: 0.15rem 0 0.35rem; padding-top: 0.15rem;
}
.archive-btn, .unarchive-btn {
  appearance: none; border: 1px solid var(--line); background: var(--chip);
  color: var(--fg); border-radius: 999px; padding: 0.45rem 0.85rem;
  font: inherit; font-size: 0.95rem; cursor: pointer;
}
.archive-btn[aria-pressed="true"] {
  background: var(--ok-bg); color: var(--ok); border-color: var(--ok);
}
.archive-btn .check {
  display: inline-block; width: 0; overflow: hidden; opacity: 0;
  transform: scale(0.6); transition: width .25s ease, opacity .25s ease, transform .25s ease;
}
.archive-btn[aria-pressed="true"] .check {
  width: 1.1em; opacity: 1; transform: scale(1);
}
.count { color: var(--muted); font-weight: 500; font-size: 0.95rem; }
.toast {
  position: fixed; left: 50%; bottom: 1.2rem; transform: translateX(-50%) translateY(160%);
  background: var(--ok-bg); color: var(--ok); border: 1px solid var(--ok);
  border-radius: 999px; padding: 0.65rem 1.1rem; font-weight: 700;
  box-shadow: 0 8px 24px rgba(0,0,0,.12); z-index: 20;
  transition: transform .35s ease; white-space: nowrap; max-width: calc(100vw - 1.5rem);
  opacity: 0; pointer-events: none;
}
.toast.show { transform: translateX(-50%) translateY(0); opacity: 1; }
section.day { background: var(--card); border: 1px solid var(--line); border-radius: 14px; margin: 0 0 1rem; padding: 0.2rem 1.05rem 0.85rem; }
section.day details.day-body { background: transparent; border: 0; margin: 0; padding: 0; }
.day.archived-flight, section.day.archived-flight { transition: transform .6s ease, opacity .6s ease, max-height .6s ease; }
footer.site { margin-top: 1.4rem; color: var(--muted); font-size: 0.88rem; }
footer.site a { color: inherit; }
@media (max-width: 700px) {
  body { font-size: 1.125rem; }
  .wrap { padding: 1rem 1rem 3rem; }
  h1 { font-size: 1.7rem; }
  .story h2 { font-size: 1.18rem; }
}
@media (prefers-reduced-motion: reduce) {
  .toast, .day.archived-flight, .archive-btn .check { transition: none; }
}
""".strip()

JS = r"""
(function () {
  const KEY = "aaron-daily-news-archive-v1";
  const SOUND_KEY = "aaron-daily-news-sound-v1";
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const toast = document.getElementById("toast");
  const archiveBin = document.getElementById("archive-bin");
  const archiveList = document.getElementById("archive-list");
  const activeList = document.getElementById("day-list");
  const soundToggle = document.getElementById("sound-toggle");

  function load() {
    try { return JSON.parse(localStorage.getItem(KEY) || "{}"); }
    catch (e) { return {}; }
  }
  function save(state) { localStorage.setItem(KEY, JSON.stringify(state)); }
  function soundOn() { return localStorage.getItem(SOUND_KEY) === "1"; }

  function showToast(msg) {
    toast.textContent = msg;
    toast.classList.add("show");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => toast.classList.remove("show"), 2200);
  }

  function refreshArchiveVisibility() {
    const any = archiveList.querySelector(".day");
    archiveBin.hidden = !any;
    const n = archiveList.querySelectorAll(".day").length;
    const label = archiveBin.querySelector("summary .count");
    if (label) label.textContent = "(" + n + ")";
  }

  function placeDay(day, archived) {
    const btn = day.querySelector(".archive-btn");
    const unbtn = day.querySelector(".unarchive-btn");
    const body = day.querySelector(".day-body");
    if (archived) {
      if (body) body.open = false;
      archiveList.appendChild(day);
      if (btn) btn.hidden = true;
      if (unbtn) unbtn.hidden = false;
    } else {
      const days = Array.from(activeList.querySelectorAll(".day"));
      const date = day.dataset.date;
      const before = days.find(d => d.dataset.date < date);
      if (before) activeList.insertBefore(day, before);
      else activeList.appendChild(day);
      if (btn) { btn.hidden = false; btn.setAttribute("aria-pressed", "false"); btn.innerHTML = "Done reading, archive this day"; }
      if (unbtn) unbtn.hidden = true;
    }
    refreshArchiveVisibility();
  }

  function archiveDay(day) {
    const state = load();
    state.archived = state.archived || {};
    state.archived[day.dataset.date] = Date.now();
    save(state);
    const btn = day.querySelector(".archive-btn");
    if (btn) {
      btn.setAttribute("aria-pressed", "true");
      btn.innerHTML = 'Archived <span class="check">✓</span>';
    }
    showToast("Day cleared");
    const body = day.querySelector(".day-body");
    const finish = () => placeDay(day, true);
    if (reduce) { finish(); return; }
    setTimeout(() => {
      if (body) body.open = false;
      day.classList.add("archived-flight");
      day.style.transform = "translateY(18px)";
      day.style.opacity = "0";
      setTimeout(() => {
        day.style.transform = "";
        day.style.opacity = "";
        day.classList.remove("archived-flight");
        finish();
      }, 560);
    }, 420);
  }

  function unarchiveDay(day) {
    const state = load();
    state.archived = state.archived || {};
    delete state.archived[day.dataset.date];
    save(state);
    placeDay(day, false);
    const body = day.querySelector(".day-body");
    if (body) body.open = true;
    showToast("Day restored");
  }

  const state = load();
  state.archived = state.archived || {};
  document.querySelectorAll(".day").forEach(day => {
    if (state.archived[day.dataset.date]) placeDay(day, true);
    const btn = day.querySelector(".archive-btn");
    const unbtn = day.querySelector(".unarchive-btn");
    if (btn) btn.addEventListener("click", (ev) => { ev.preventDefault(); archiveDay(day); });
    if (unbtn) unbtn.addEventListener("click", (ev) => { ev.preventDefault(); unarchiveDay(day); });
  });
  refreshArchiveVisibility();

  if (soundToggle) {
    soundToggle.checked = soundOn();
    soundToggle.addEventListener("change", () => {
      localStorage.setItem(SOUND_KEY, soundToggle.checked ? "1" : "0");
    });
  }
})();
""".strip()


def render_story(story: Story) -> str:
    href = htmlmod.escape(story.url, quote=True)
    primary = htmlmod.escape(story.cfp_headline)
    domain = htmlmod.escape(story.domain)
    secondary = ""
    if story.article_headline and not similar_headline(story.article_headline, story.cfp_headline):
        secondary = f'<p class="article-hed">{htmlmod.escape(story.article_headline)}</p>'
    return (
        f'<article class="story">'
        f'<h2><a href="{href}" target="_blank" rel="noopener noreferrer">{primary}</a></h2>'
        f"{secondary}"
        f'<p class="source">{domain}</p>'
        f"</article>"
    )


def render_quotes(quotes: list[Story]) -> str:
    if not quotes:
        return ""
    links = []
    seen = set()
    labels = set()
    for q in quotes:
        label = re.sub(r"\W+", " ", q.cfp_headline.lower()).strip()
        if q.normalized in seen or label in labels:
            continue
        seen.add(q.normalized)
        labels.add(label)
        links.append(
            f'<a href="{htmlmod.escape(q.url, quote=True)}" target="_blank" '
            f'rel="noopener noreferrer">{htmlmod.escape(q.cfp_headline.rstrip("."))}</a>'
        )
    if not links:
        return ""
    return '<p class="quotes"><strong>Markets:</strong> ' + " ".join(links) + "</p>"


def render_day(edition: dict, *, open_day: bool) -> str:
    date = edition["date"]
    stories = [story_from_dict(s) for s in edition.get("stories") or []]
    quotes = [story_from_dict(s) for s in edition.get("quotes") or []]
    news = [s for s in stories if not s.is_quote]
    grouped: dict[str, list[Story]] = {cat: [] for cat in DISPLAY_CATEGORIES}
    for story in news:
        grouped.setdefault(story.topic if story.topic in grouped else "U.S. News", []).append(story)
    cats = []
    for cat in DISPLAY_CATEGORIES:
        items = grouped.get(cat) or []
        extra = render_quotes(quotes) if cat == "Money & Markets" else ""
        if not items and not extra:
            continue
        cats.append(
            f'<details class="cat" open>'
            f'<summary>{htmlmod.escape(cat)} <span class="count">({len(items)})</span></summary>'
            + "\n".join(render_story(s) for s in items)
            + extra
            + "</details>"
        )
    try:
        label = datetime.strptime(date, "%Y-%m-%d").strftime("%A, %B %-d, %Y")
    except ValueError:
        label = date
    opened = " open" if open_day else ""
    count = len(news)
    return (
        f'<section class="day" data-date="{htmlmod.escape(date)}" id="day-{htmlmod.escape(date)}">'
        f'<details class="day-body"{opened}>'
        f'<summary><span>{htmlmod.escape(label)}</span> <span class="count">({count})</span></summary>'
        f'<div class="day-actions">'
        f'<button type="button" class="archive-btn" aria-pressed="false">Done reading, archive this day</button>'
        f"</div>"
        + "".join(cats)
        + "</details>"
        f'<div class="day-actions archive-only">'
        f'<button type="button" class="unarchive-btn" hidden>Unarchive this day</button>'
        f"</div>"
        "</section>"
    )


def render_page(editions: list[dict], now: datetime) -> str:
    editions = sorted(editions, key=lambda ed: ed.get("date", ""), reverse=True)
    today = now.astimezone(NY).strftime("%Y-%m-%d")
    days_html = []
    for i, edition in enumerate(editions):
        days_html.append(render_day(edition, open_day=(edition.get("date") == today or i == 0)))
    source_note = (
        'New Citizen Free Press stories for each day. '
        'Headlines collected from <a href="https://citizenfreepress.com/" '
        'target="_blank" rel="noopener noreferrer">Citizen Free Press</a>. '
        "Archive checkmarks are stored on this device only."
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="news-date" content="{htmlmod.escape(today)}">
  <title>Aaron’s Daily News · {htmlmod.escape(today)}</title>
  <style>
{CSS}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="site">
      <h1>Aaron’s Daily News</h1>
      <p class="meta">{htmlmod.escape(format_et(now))}</p>
      <p class="meta">Last updated {htmlmod.escape(format_et_time(now))}</p>
      <div class="toolbar">
        <label><input type="checkbox" id="sound-toggle"> Gentle sound</label>
      </div>
    </header>
    <div id="day-list">
      {"".join(days_html) if days_html else "<p>No new stories in this edition yet.</p>"}
    </div>
    <details class="archive-bin" id="archive-bin" hidden>
      <summary>Archive <span class="count">(0)</span></summary>
      <div id="archive-list"></div>
    </details>
    <footer class="site">
      <p>{source_note}</p>
    </footer>
  </div>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>
  <script>
{JS}
  </script>
</body>
</html>
"""


def build_site(
    out_dir: Path,
    *,
    homepage_html: str | None = None,
    stamps: dict[str, datetime] | None = None,
    skip_fetch: bool = False,
    fetch_timeout: float = 8.0,
    workers: int = 8,
    state_path: Path = STATE_PATH,
    replace_today: bool = True,
    now: datetime | None = None,
    min_story_links: int = MIN_STORY_LINKS,
    allow_rss_fallback: bool = True,
) -> dict:
    now = now or datetime.now(NY)
    if now.tzinfo is None:
        now = now.replace(tzinfo=NY)
    page_date = now.astimezone(NY).strftime("%Y-%m-%d")
    print(f"Building for {page_date} ({format_et_time(now.astimezone(NY))})")

    state = load_state(state_path)
    previous_state = json.loads(json.dumps(state))

    if homepage_html is None:
        print(f"Fetching {CFP_URL}")
        homepage_html = fetch_cfp_homepage()
    print(f"Homepage bytes: {len(homepage_html)}")

    extracted = extract_stories(homepage_html)
    print(f"Extracted story links: {len(extracted)}")
    if len(extracted) < min_story_links and homepage_html is not None:
        log_fetch_problem("homepage extraction below threshold", None, homepage_html)
        if allow_rss_fallback:
            print("Trying RSS/post fallback to recover story links")
            fallback_html = homepage_from_rss_posts()
            fallback_stories = extract_stories(fallback_html) if fallback_html else []
            print(f"RSS fallback extracted story links: {len(fallback_stories)}")
            if len(fallback_stories) > len(extracted):
                homepage_html = fallback_html
                extracted = fallback_stories

    if len(extracted) < min_story_links:
        log_fetch_problem("sanity guard: too few story links", None, homepage_html or "")
        # Keep previously published state untouched.
        save_state(previous_state, state_path)
        raise ScrapeError(
            f"Extraction yielded {len(extracted)} story links; "
            f"need at least {min_story_links}. State and editions were left unchanged."
        )

    if stamps is None:
        stamps = fetch_cfp_timestamps()
    stamps_available = bool(stamps)
    attach_timestamps(extracted, stamps)

    last_published = parse_when(state.get("last_published_at"))
    if allow_rss_fallback and last_published is not None:
        rss_items = fetch_rss_items()
        extracted = merge_rss_gap_stories(
            extracted, rss_items, last_published, state.get("seen") or {}
        )

    sports_dropped = [s for s in extracted if is_sports(s.cfp_headline, s.url)]
    kept = [s for s in extracted if not is_sports(s.cfp_headline, s.url)]
    print(f"Removed sports: {len(sports_dropped)}")

    deduped = dedupe_stories(kept)
    print(f"After dedupe: {len(deduped)} (removed {len(kept) - len(deduped)})")

    existing_today = next((ed for ed in state["editions"] if ed.get("date") == page_date), None)
    state_for_select = {
        "seen": dict(state.get("seen") or {}),
        "editions": [ed for ed in state.get("editions") or [] if ed.get("date") != page_date],
    }
    if existing_today and replace_today:
        # Rebuilding today should keep today's stories eligible.
        for raw in (existing_today.get("stories") or []) + (existing_today.get("quotes") or []):
            state_for_select["seen"].pop(raw.get("normalized") or "", None)
    new_stories, reason = select_new_stories(deduped, state_for_select, now, stamps_available)
    print(f"New stories: {len(new_stories)} ({reason})")

    if existing_today and not replace_today:
        print("Today's edition already exists; leaving it unchanged.")
        new_stories = [story_from_dict(s) for s in existing_today.get("stories") or []]
        quotes = [story_from_dict(s) for s in existing_today.get("quotes") or []]
        news = [s for s in new_stories if not s.is_quote]
    else:
        if skip_fetch:
            cache: dict[str, str | None] = {}
        else:
            print("Fetching article headlines…")
            cache = fetch_headlines(new_stories, timeout=fetch_timeout, workers=workers)
        for story in new_stories:
            story.article_headline = cache.get(story.normalized)
            story.topic = classify_topic(story)
        quotes = [s for s in new_stories if s.is_quote]
        news = [s for s in new_stories if not s.is_quote]
        news.sort(key=lambda s: s.cfp_index)

        edition = {
            "date": page_date,
            "generated_at": now.isoformat(),
            "stories": [story_to_dict(s) for s in news],
            "quotes": [story_to_dict(s) for s in quotes],
        }
        state["editions"] = [ed for ed in state["editions"] if ed.get("date") != page_date]
        state["editions"].append(edition)
        state["last_published_date"] = page_date
        state["last_published_at"] = now.isoformat()

    # Refresh last_seen for every homepage URL so old links still on the
    # stack are not pruned and later treated as new.
    seen_at = now.astimezone(timezone.utc).isoformat()
    for story in deduped:
        entry = migrate_seen_entry(state["seen"].get(story.normalized), seen_at)
        entry["last_seen"] = seen_at
        if story.published_at:
            entry["published_at"] = story.published_at
        if not entry.get("first_seen"):
            entry["first_seen"] = seen_at
        state["seen"][story.normalized] = entry

    prune_state(state, now)
    save_state(state, state_path)

    out_dir.mkdir(parents=True, exist_ok=True)
    html = render_page(state["editions"], now)
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    (out_dir / "state.json").write_text(
        json.dumps(
            {
                "last_published_date": state.get("last_published_date"),
                "edition_dates": [ed.get("date") for ed in state.get("editions") or []],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    today_ed = next(ed for ed in state["editions"] if ed.get("date") == page_date)
    cats = defaultdict(int)
    for raw in today_ed.get("stories") or []:
        cats[raw.get("topic") or "U.S. News"] += 1
    stats = {
        "extracted": len(extracted),
        "sports_removed": len(sports_dropped),
        "after_dedupe": len(deduped),
        "new_stories": len(today_ed.get("stories") or []),
        "quotes": len(today_ed.get("quotes") or []),
        "headlines_found": sum(1 for s in today_ed.get("stories") or [] if s.get("article_headline")),
        "categories": dict(cats),
        "selection": reason,
        "page_date": page_date,
        "editions": [ed.get("date") for ed in state["editions"]],
        "sports_examples": [s.cfp_headline for s in sports_dropped[:8]],
    }
    (out_dir / "build-stats.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(stats, indent=2))
    return stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Build the daily news static site")
    p.add_argument("--out", default="public", help="Output directory")
    p.add_argument("--homepage-file", help="Use a saved CFP homepage instead of fetching")
    p.add_argument("--skip-fetch", action="store_true", help="Skip article headline fetches")
    p.add_argument("--timeout", type=float, default=8.0)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--state", default=str(STATE_PATH))
    p.add_argument("--no-replace-today", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    homepage = None
    if args.homepage_file:
        homepage = Path(args.homepage_file).read_text(encoding="utf-8", errors="replace")
    try:
        build_site(
            Path(args.out),
            homepage_html=homepage,
            skip_fetch=args.skip_fetch,
            fetch_timeout=args.timeout,
            workers=args.workers,
            state_path=Path(args.state),
            replace_today=not args.no_replace_today,
        )
    except ScrapeError as exc:
        print(f"ERROR: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
