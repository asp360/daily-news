# Aaron’s Daily News

A free, self-updating personal news page. Once a day it reads the [Citizen Free Press](https://citizenfreepress.com) homepage, keeps the real story links, drops sports and duplicates, fetches each article’s own headline, sorts everything into topic sections, and publishes a static page with GitHub Pages.

No paid APIs, no servers, and no ongoing AI involvement. GitHub Actions builds the page; GitHub Pages hosts it.

Expected URL: [https://asp360.github.io/daily-news/](https://asp360.github.io/daily-news/)

## What it does

Each run:

1. Fetches `https://citizenfreepress.com` with a normal browser User-Agent.
2. Extracts story links from the main headline stack (`ul.wpd-top-links`). Nav, column widgets, privacy/footer links, fund-drive and ad-blocker reminders, and other Citizen Free Press boilerplate are skipped.
3. Removes sports stories using the article domain (`espn.com`, `sports.yahoo.com`, …), URL paths (`/sports/`, `/nfl/`, `/nba/`, `/college-football/`, …), and headline keywords (league names, QB, playoff, bowl game, distinctive team names, and so on).
4. Deduplicates by normalized URL: tracking parameters, trailing slashes, and AMP variants are stripped. When the same article appears twice, the more descriptive Citizen Free Press headline is kept.
5. Fetches each kept article’s headline (`og:title`, then Twitter title, then `<title>`, then the first `<h1>`), with a short timeout and modest concurrency. Paywalls, X/Truth Social posts, and videos fall back to the source domain only.
6. Sorts stories into Top Stories plus topic sections. Pure live-quote ticker links go in a compact **Markets quick links** line at the bottom of Business.
7. Writes `index.html` (inline CSS, mobile-first, light/dark via `prefers-color-scheme`) and a short rolling archive of recent days.

The page shows the date and last-updated time in Eastern Time, jump links to sections, and collapsible sections. Primary headlines are the Citizen Free Press titles and open in a new tab. The article’s own headline sits underneath in smaller type, with the source domain in muted text.

## Schedule

The workflow runs at **09:00 and 10:00 UTC** every day, plus **workflow_dispatch** for a manual refresh.

GitHub cron is UTC, and 5:00 AM America/New_York is 09:00 UTC in daylight time and 10:00 UTC in standard time. The job checks the New York local hour and publishes only when that hour is `05`. The other cron exits without deploying. Manual runs always publish.

GitHub’s scheduler can start a few minutes late; that still falls inside the 5 AM hour.

## Hosting

Pages is deployed with the official Actions flow (`actions/upload-pages-artifact` and `actions/deploy-pages`). Generated HTML is **not** committed back to the repo, which keeps history small. The archive keeps the last 14 days by reading the previously published Pages site.

### One-time GitHub Pages setup

The workflow token usually cannot flip the repository Pages setting. If the first deploy fails with a Pages environment / “Get Pages site failed” error, do this once:

1. Open [https://github.com/asp360/daily-news/settings/pages](https://github.com/asp360/daily-news/settings/pages)
2. Under **Build and deployment**, set **Source** to **GitHub Actions**
3. Open the [Actions tab](https://github.com/asp360/daily-news/actions), select **Daily news**, click **Run workflow**, then **Run workflow**

After that, the 5 AM New York schedule keeps the site updated.

Also confirm Actions are allowed: **Settings → Actions → General → Allow all actions**.

## Run locally

Python 3.10+ is enough; there are no third-party packages.

```bash
python3 scripts/build_news.py --out public
```

Faster dry run without fetching article pages:

```bash
python3 scripts/build_news.py --out public --skip-fetch
python3 -m http.server 8000 --directory public
```

Then open `http://localhost:8000`.

Unit tests:

```bash
python3 -m unittest tests.test_pipeline
```

## Tweak the sports filter

Edit `scripts/filters.py`:

- `SPORTS_DOMAINS` — hosts that are always sports
- `SPORTS_HOST_SUFFIXES` — hosts such as `sports.yahoo.com`
- `SPORTS_PATH_MARKERS` — path fragments such as `/nfl/` or `/college-football/`
- `SPORTS_KEYWORDS` — regular expressions matched against the Citizen Free Press headline and URL

The filter is meant to drop obvious sports. If a non-sports story disappears, remove or narrow the matching keyword. If a sports story slips through, add its domain, path, team name, or league.

## Tweak topic keywords

Also in `scripts/filters.py`:

- `TOPIC_ORDER` — section order on the page
- `TOPIC_RULES` — for each topic, lists of `domains`, `paths`, and `keywords`

Scoring is deterministic: domain match +3, path match +3, each keyword hit +2. Highest score wins; ties follow `TOPIC_ORDER`. Stories with no hits go to **Other**. Empty sections are omitted.

Top Stories are the first 15 remaining items in Citizen Free Press order after sports removal and dedupe. Change that with `--top`.

## Repo layout

```
scripts/build_news.py      scraper, headline fetch, classifier, HTML renderer
scripts/filters.py         sports filter and topic keywords
tests/test_pipeline.py     unit tests
.github/workflows/daily-news.yml
```
