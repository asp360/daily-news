#!/usr/bin/env python3
"""Build Aaron's daily news site from the Citizen Free Press homepage.

Stdlib only. Safe to run locally or in GitHub Actions.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import html as htmlmod
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from filters import (  # noqa: E402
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
LIVE_SITE = "https://asp360.github.io/daily-news/"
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
    topic: str = "Other"
    cfp_index: int = 0
    is_quote: bool = False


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


def classify_topic(story: Story) -> str:
    host = host_of(story.url)
    domain = registrable_domain(host)
    path = urllib.parse.urlparse(story.url).path.lower()
    text = " ".join(
        part for part in (story.cfp_headline, story.article_headline or "", story.url) if part
    )
    scores: dict[str, int] = {topic: 0 for topic in TOPIC_ORDER if topic != "Other"}
    for topic, rules in TOPIC_RULES.items():
        score = 0
        for d in rules.get("domains", ()):
            if host == d or domain == d or host.endswith("." + d):
                score += 2
        for marker in rules.get("paths", ()):
            if marker in path:
                score += 2
        for rx in TOPIC_KEYWORD_RES.get(topic, ()):
            if rx.search(text):
                score += 3
        scores[topic] = score
    best = max(scores.values()) if scores else 0
    if best <= 0:
        return "Other"
    for topic in TOPIC_ORDER:
        if topic != "Other" and scores.get(topic, 0) == best:
            return topic
    return "Other"


def http_get(url: str, timeout: float, max_bytes: int = 400_000) -> tuple[bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
        },
        method="GET",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        final_url = resp.geturl()
        chunks: list[bytes] = []
        total = 0
        while total < max_bytes:
            block = resp.read(min(65536, max_bytes - total))
            if not block:
                break
            chunks.append(block)
            total += len(block)
        return b"".join(chunks), final_url


def fetch_cfp_homepage(timeout: float = 30.0) -> str:
    data, _ = http_get(CFP_URL, timeout=timeout, max_bytes=2_000_000)
    return data.decode("utf-8", errors="replace")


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
            if done % 50 == 0 or done == total:
                print(f"  fetched headlines {done}/{total}", flush=True)
    return cache


def similar_headline(a: str, b: str) -> bool:
    def norm(s: str) -> str:
        s = s.lower()
        s = re.sub(r"[^a-z0-9]+", " ", s)
        return re.sub(r"\s+", " ", s).strip()

    return norm(a) == norm(b)


def slugify(name: str) -> str:
    s = name.lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "section"


def format_et(dt: datetime) -> str:
    return dt.strftime("%A, %B %-d, %Y")


def format_et_time(dt: datetime) -> str:
    stamp = dt.strftime("%-I:%M %p ET")
    return stamp


CSS = """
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
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  font-size: 1.125rem;
  line-height: 1.45;
  background: var(--bg);
  color: var(--fg);
}
a { color: var(--link); }
a:visited { color: var(--link-visited); }
.wrap {
  max-width: 42rem;
  margin: 0 auto;
  padding: 1rem 1rem 3rem;
}
header.site {
  padding: 0.4rem 0 0.8rem;
  border-bottom: 1px solid var(--line);
  margin-bottom: 1rem;
}
h1 {
  font-size: 1.7rem;
  line-height: 1.2;
  margin: 0 0 0.35rem;
}
.meta { color: var(--muted); font-size: 0.95rem; margin: 0; }
nav.toc {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
  margin: 0.9rem 0 1.2rem;
}
nav.toc a {
  display: inline-block;
  background: var(--chip);
  color: var(--fg);
  text-decoration: none;
  border-radius: 999px;
  padding: 0.35rem 0.7rem;
  font-size: 0.92rem;
}
details.section {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 12px;
  margin: 0 0 0.85rem;
  padding: 0.2rem 0.85rem 0.55rem;
}
details.section > summary {
  cursor: pointer;
  font-weight: 700;
  font-size: 1.15rem;
  padding: 0.7rem 0;
  list-style: none;
}
details.section > summary::-webkit-details-marker { display: none; }
details.section > summary::after {
  content: "▾";
  float: right;
  color: var(--muted);
  font-weight: 400;
}
details.section:not([open]) > summary::after { content: "▸"; }
.story {
  padding: 0.75rem 0;
  border-top: 1px solid var(--line);
}
.story:first-of-type { border-top: 0; }
.story h2 {
  font-size: 1.18rem;
  line-height: 1.3;
  margin: 0 0 0.25rem;
  font-weight: 700;
}
.story h2 a { text-decoration: none; }
.story h2 a:hover { text-decoration: underline; }
.article-hed {
  margin: 0.1rem 0 0.15rem;
  color: var(--fg);
  font-size: 0.98rem;
  font-weight: 500;
}
.source {
  margin: 0;
  color: var(--muted);
  font-size: 0.82rem;
}
.quotes {
  margin: 0.4rem 0 0.2rem;
  font-size: 0.95rem;
}
.quotes a { margin-right: 0.65rem; white-space: nowrap; }
footer.site {
  margin-top: 1.4rem;
  color: var(--muted);
  font-size: 0.88rem;
}
footer.site a { color: inherit; }
.count { color: var(--muted); font-weight: 500; font-size: 0.95rem; }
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


def render_page(
    *,
    title: str,
    date_label: str,
    updated_label: str,
    sections: list[tuple[str, list[Story]]],
    quotes: list[Story],
    archive_dates: list[str],
    page_date: str,
    is_archive: bool = False,
) -> str:
    toc = []
    body_sections = []
    for name, stories in sections:
        if not stories and not (name == "Business, Markets & Economy" and quotes):
            continue
        sid = slugify(name)
        count = len(stories)
        toc.append(f'<a href="#{sid}">{htmlmod.escape(name)}</a>')
        items = "\n".join(render_story(s) for s in stories)
        quote_html = ""
        if name == "Business, Markets & Economy" and quotes:
            links = []
            seen = set()
            for q in quotes:
                if q.normalized in seen:
                    continue
                seen.add(q.normalized)
                label = q.cfp_headline.rstrip(".")
                links.append(
                    f'<a href="{htmlmod.escape(q.url, quote=True)}" target="_blank" '
                    f'rel="noopener noreferrer">{htmlmod.escape(label)}</a>'
                )
            quote_html = (
                '<p class="quotes"><strong>Markets quick links:</strong> '
                + " ".join(links)
                + "</p>"
            )
        opened = " open"
        body_sections.append(
            f'<details class="section" id="{sid}"{opened}>'
            f"<summary>{htmlmod.escape(name)} "
            f'<span class="count">({count})</span></summary>'
            f"{items}{quote_html}</details>"
        )

    archive_html = ""
    if archive_dates:
        links = " · ".join(
            f'<a href="{"../" if is_archive else ""}archive/{d}.html">{d}</a>'
            if d != page_date
            else d
            for d in archive_dates
        )
        home = '<a href="../index.html">Today</a> · ' if is_archive else ""
        archive_html = f"<p>Archive: {home}{links}</p>"
    elif is_archive:
        archive_html = '<p><a href="../index.html">Today</a></p>'

    source_note = (
        'Headlines collected from <a href="https://citizenfreepress.com/" '
        'target="_blank" rel="noopener noreferrer">Citizen Free Press</a>. '
        "Sports, duplicates, and ticker links are filtered for this personal reader."
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="news-date" content="{htmlmod.escape(page_date)}">
  <title>{htmlmod.escape(title)}</title>
  <style>
{CSS}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="site">
      <h1>Aaron’s Daily News</h1>
      <p class="meta">{htmlmod.escape(date_label)}</p>
      <p class="meta">Last updated {htmlmod.escape(updated_label)}</p>
    </header>
    <nav class="toc">{"".join(toc)}</nav>
    {"".join(body_sections)}
    <footer class="site">
      {archive_html}
      <p>{source_note}</p>
    </footer>
  </div>
</body>
</html>
"""


def write_archive_index(archive_dir: Path, dates: list[str]) -> None:
    items = "\n".join(
        f'<li><a href="{d}.html">{d}</a></li>' for d in dates
    )
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Archive · Aaron’s Daily News</title>
  <style>{CSS}</style>
</head>
<body>
  <div class="wrap">
    <header class="site">
      <h1>Archive</h1>
      <p class="meta"><a href="../index.html">Back to today</a></p>
    </header>
    <ul>
      {items or "<li>No archived days yet.</li>"}
    </ul>
  </div>
</body>
</html>
"""
    (archive_dir / "index.html").write_text(html, encoding="utf-8")
    (archive_dir / "manifest.json").write_text(
        json.dumps({"dates": dates}, indent=2) + "\n", encoding="utf-8"
    )


def try_download(url: str, dest: Path, timeout: float = 15.0) -> bool:
    try:
        data, _ = http_get(url, timeout=timeout, max_bytes=3_000_000)
    except Exception:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return True


def restore_previous_site(prev_dir: Path, live_base: str) -> None:
    prev_dir.mkdir(parents=True, exist_ok=True)
    try_download(live_base.rstrip("/") + "/", prev_dir / "index.html")
    manifest_path = prev_dir / "archive" / "manifest.json"
    if try_download(live_base.rstrip("/") + "/archive/manifest.json", manifest_path):
        try:
            dates = json.loads(manifest_path.read_text(encoding="utf-8")).get("dates", [])
        except Exception:
            dates = []
        for d in dates:
            try_download(
                live_base.rstrip("/") + f"/archive/{d}.html",
                prev_dir / "archive" / f"{d}.html",
            )


def extract_news_date(index_html: str) -> str | None:
    m = re.search(r'<meta name="news-date" content="(\d{4}-\d{2}-\d{2})"', index_html)
    return m.group(1) if m else None


def organize(
    stories: list[Story], top_n: int = 15
) -> tuple[list[tuple[str, list[Story]]], list[Story]]:
    quotes = []
    seen_quote_labels = set()
    for s in stories:
        if not s.is_quote:
            continue
        label = re.sub(r"\W+", " ", s.cfp_headline.lower()).strip()
        if label in seen_quote_labels:
            continue
        seen_quote_labels.add(label)
        quotes.append(s)
    news = [s for s in stories if not s.is_quote]
    news.sort(key=lambda s: s.cfp_index)
    top = news[:top_n]
    top_keys = {s.normalized for s in top}
    rest = [s for s in news if s.normalized not in top_keys]
    grouped: dict[str, list[Story]] = {topic: [] for topic in TOPIC_ORDER}
    for story in rest:
        grouped.setdefault(story.topic, []).append(story)
    sections: list[tuple[str, list[Story]]] = [("Top Stories", top)]
    for topic in TOPIC_ORDER:
        sections.append((topic, grouped.get(topic, [])))
    return sections, quotes


def build_site(
    out_dir: Path,
    *,
    homepage_html: str | None = None,
    skip_fetch: bool = False,
    fetch_timeout: float = 8.0,
    workers: int = 8,
    prev_dir: Path | None = None,
    live_base: str = LIVE_SITE,
    restore_live: bool = False,
    archive_keep: int = 14,
    top_n: int = 15,
) -> dict:
    now = datetime.now(NY)
    page_date = now.strftime("%Y-%m-%d")
    print(f"Building for {page_date} ({format_et_time(now)})")

    if homepage_html is None:
        print(f"Fetching {CFP_URL}")
        homepage_html = fetch_cfp_homepage()
    print(f"Homepage bytes: {len(homepage_html)}")

    extracted = extract_stories(homepage_html)
    print(f"Extracted story links: {len(extracted)}")

    sports_dropped = [s for s in extracted if is_sports(s.cfp_headline, s.url)]
    kept = [s for s in extracted if not is_sports(s.cfp_headline, s.url)]
    print(f"Removed sports: {len(sports_dropped)}")

    deduped = dedupe_stories(kept)
    print(f"After dedupe: {len(deduped)} (removed {len(kept) - len(deduped)})")

    if skip_fetch:
        cache: dict[str, str | None] = {}
    else:
        print("Fetching article headlines…")
        cache = fetch_headlines(deduped, timeout=fetch_timeout, workers=workers)

    for story in deduped:
        story.article_headline = cache.get(story.normalized)
        story.topic = classify_topic(story)

    sections, quotes = organize(deduped, top_n=top_n)

    if restore_live and prev_dir is not None:
        print(f"Restoring previous site from {live_base}")
        restore_previous_site(prev_dir, live_base)

    archive_dates: list[str] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir = out_dir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)

    if prev_dir and (prev_dir / "index.html").exists():
        prev_html = (prev_dir / "index.html").read_text(encoding="utf-8", errors="replace")
        prev_date = extract_news_date(prev_html)
        prev_archive = prev_dir / "archive"
        if prev_archive.exists():
            for p in prev_archive.glob("????-??-??.html"):
                target = archive_dir / p.name
                if not target.exists():
                    target.write_text(p.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                archive_dates.append(p.stem)
        if prev_date and prev_date != page_date:
            (archive_dir / f"{prev_date}.html").write_text(prev_html, encoding="utf-8")
            archive_dates.append(prev_date)

    archive_dates = sorted(set(archive_dates), reverse=True)
    # Keep a short rolling archive so the repo/site stays small.
    for old in archive_dates[archive_keep:]:
        old_path = archive_dir / f"{old}.html"
        if old_path.exists():
            old_path.unlink()
    archive_dates = archive_dates[:archive_keep]
    # Include today in the archive nav list for convenience.
    nav_dates = [page_date] + [d for d in archive_dates if d != page_date]

    html = render_page(
        title=f"Aaron’s Daily News · {page_date}",
        date_label=format_et(now),
        updated_label=format_et_time(now),
        sections=sections,
        quotes=quotes,
        archive_dates=nav_dates if archive_dates else [],
        page_date=page_date,
    )
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    write_archive_index(archive_dir, archive_dates)

    stats = {
        "extracted": len(extracted),
        "sports_removed": len(sports_dropped),
        "after_dedupe": len(deduped),
        "quotes": len(quotes),
        "headlines_found": sum(1 for s in deduped if s.article_headline),
        "sections": {name: len(items) for name, items in sections if items},
        "sports_examples": [s.cfp_headline for s in sports_dropped[:12]],
        "page_date": page_date,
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
    p.add_argument("--prev-site", help="Directory with a previous generated site")
    p.add_argument("--restore-live", action="store_true", help="Download previous GitHub Pages site")
    p.add_argument("--live-base", default=LIVE_SITE)
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--archive-keep", type=int, default=14)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    homepage = None
    if args.homepage_file:
        homepage = Path(args.homepage_file).read_text(encoding="utf-8", errors="replace")
    prev = Path(args.prev_site) if args.prev_site else None
    if args.restore_live and prev is None:
        prev = Path("/tmp/prev-daily-news")
    build_site(
        Path(args.out),
        homepage_html=homepage,
        skip_fetch=args.skip_fetch,
        fetch_timeout=args.timeout,
        workers=args.workers,
        prev_dir=prev,
        live_base=args.live_base,
        restore_live=args.restore_live,
        archive_keep=args.archive_keep,
        top_n=args.top,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
