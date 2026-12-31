# Aaron’s Daily News

A free, self-updating personal news page. Once a day it reads [Citizen Free Press](https://citizenfreepress.com), keeps only stories that are new, drops sports and duplicates, fetches each article’s own headline, and publishes a static day-by-day edition with GitHub Pages.

No paid APIs, no servers, and no ongoing AI involvement. GitHub Actions builds the page; GitHub Pages hosts it.

Expected URL: [https://asp360.github.io/daily-news/](https://asp360.github.io/daily-news/)

## What it does

Each run:

1. Fetches the CFP homepage and the WordPress RSS feed (`/feed/`). The homepage HTML has no per-link timestamps; the RSS feed does, and its titles match the homepage headlines.
2. Extracts story links from the main headline stack (`ul.wpd-top-links`). Nav, column widgets, privacy/footer links, fund-drive and ad-blocker reminders, and other CFP boilerplate are skipped.
3. Removes sports stories using domain, URL path, and headline keywords.
4. Deduplicates by normalized URL and keeps the more descriptive CFP headline.
5. **First run:** keeps stories whose CFP publish time is within the last 24 hours, so the backlog of older homepage links is not dumped into the first edition. An empty seen-store, or editions with 0 stories, is also treated as a first run.
6. **Later runs:** keeps homepage links that are not already in `data/state.json`’s seen-store. After every successful run, every current homepage URL gets a fresh `last_seen` time. Links are pruned only after they have been absent from the homepage for 60 days.
6a. If the homepage fetch returns a challenge page or fewer than 100 story links, the builder retries, then tries RSS/post fallback. If extraction is still too small, it leaves `data/state.json` and the previous edition unchanged and exits with an error.
7. Fetches each kept article’s headline (`og:title`, Twitter title, `<title>`, then first `<h1>`), with a short timeout and graceful fallback.
8. Groups each day’s stories into five categories: U.S. News; World News; Money & Markets; Tech & Science; Culture & Offbeat. Classification is a scored keyword and name match in `scripts/filters.py`. Company finance beats a tech label, human-interest and oddities go to Culture & Offbeat, and publisher domains are not treated as U.S. or World signals. Live-quote tickers sit in a compact Markets line under Money & Markets. If the homepage is missing stories that RSS shows were posted since the last publish, those recent RSS items are added.
9. Writes one `index.html` with a collapsible section per day (newest first, today expanded). The last 30 days of editions stay in `data/state.json` and on the page.

Primary headlines are the CFP titles and open in a new tab. The article’s own headline sits underneath, with the source domain in muted text.

Each day has a **Done reading, archive this day** button. The button shows a quiet check, the message **Day cleared** appears, and the day gently collapses into a collapsed Archive section at the bottom. Archive state lives in `localStorage`, so it is per browser/device. A gentle sound is off by default. Animations respect `prefers-reduced-motion`.

The layout is tuned for a laptop first (about 1280–1440px wide) and still works on a phone.

## Schedule and delayed runs

The workflow targets **5:00 AM America/New_York**. GitHub cron is UTC and can start late, so the schedule is:

- 09:00 and 10:00 UTC (5 AM during daylight time and standard time)
- fallback runs at 13:00, 17:00, 21:00, and 23:00 UTC

A scheduled run publishes when the New York time is 5:00 AM or later **and** today’s Eastern date does not already have an edition. A delayed morning run still publishes. Later fallbacks do nothing if the day is already done. `workflow_dispatch` rebuilds today’s edition.

## 60-day inactivity

GitHub disables scheduled workflows in public repositories after 60 days without repository activity. Scheduled runs themselves do not count as activity.

This workflow commits `data/state.json` after each successful edition, using `GITHUB_TOKEN`. Those are real commits on `main`. GitHub does not formally document whether bot commits reset the 60-day clock; they are the strongest unattended mitigation available without a personal access token.

**If the site stops updating:** open [Actions → Daily news](https://github.com/asp360/daily-news/actions/workflows/daily-news.yml). If GitHub says the workflow was disabled for inactivity, click **Enable workflow**, then **Run workflow**. A normal commit from Aaron also reactivates it.

## Hosting

Pages is deployed with `actions/upload-pages-artifact` and `actions/deploy-pages`. Edition history lives in `data/state.json` so unread days stay available even if Pages is rebuilt from scratch.

### One-time GitHub Pages setup

1. Merge the site onto `main`.
2. Open [https://github.com/asp360/daily-news/settings/pages](https://github.com/asp360/daily-news/settings/pages)
3. Under **Build and deployment**, set **Source** to **GitHub Actions**
4. Open the [Actions tab](https://github.com/asp360/daily-news/actions), select **Daily news**, click **Run workflow**, then **Run workflow**

Also confirm **Settings → Actions → General → Allow all actions**, and that workflows have read/write permission if GitHub asks: **Settings → Actions → General → Workflow permissions → Read and write**.

## Run locally

```bash
python3 scripts/build_news.py --out public
python3 -m http.server 8000 --directory public
python3 -m unittest tests.test_pipeline
```

## Tweak filters

Edit `scripts/filters.py`:

- sports: `SPORTS_DOMAINS`, `SPORTS_HOST_SUFFIXES`, `SPORTS_PATH_MARKERS`, `SPORTS_KEYWORDS`
- categories: `MONEY_RULES`, `TECH_RULES`, `CULTURE_RULES`, `HARD_NEWS_RULES`, `US_RULES`, `WORLD_RULES`

## Repo layout

```
scripts/build_news.py
scripts/should_publish.py
scripts/filters.py
data/state.json          created/updated by each run
tests/test_pipeline.py
.github/workflows/daily-news.yml
```
