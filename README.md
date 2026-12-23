# Email News Scraper

Daily startup and funding digests built from email newsletters and public web/news sources.

## What it does
- `email_scout.py` — reads subscribed newsletters over IMAP, scores them for relevance, enriches stories, and sends a curated deep-dive digest.
- `web_scraper.py` — scrapes public funding/startup news and sends a daily funding digest, tracking last-seen headlines so repeats are not resent.
- `gemini_utils.py` / `story_enricher.py` — summarisation and story-link enrichment helpers.
- Runs on GitHub Actions schedules in `.github/workflows/`.

## Setup
All credentials come from environment variables / GitHub Actions secrets (mailbox, SMTP and model API keys). No keys are stored in this repo. Extra digest recipients can be set with `EXTRA_DIGEST_RECIPIENTS` (comma-separated).

Related: [sourcing-scrapers](https://github.com/ishaanmat2002/sourcing-scrapers), [sourcing-funnel-dashboard](https://github.com/ishaanmat2002/sourcing-funnel-dashboard)
