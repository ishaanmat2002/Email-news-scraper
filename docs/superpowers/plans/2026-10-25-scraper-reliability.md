# Scraper reliability implementation plan

## Objective

Implement the approved reliability changes for Email Scout and Web Scraper.

## Tasks

1. Add Email Scout UID/UIDVALIDITY checkpointing, a no-action status email, and workflow persistence.
2. Make Web Scraper RSS checkpoint writes transactional with successful processing and delivery; propagate delivery/feed errors.
3. Add the Gemini fallback chain to Web Scraper and align its cron with 9:35 PM IST.
4. Review diffs and run syntax and whitespace validation. Do not run live inbox, RSS, Gemini, or SMTP operations.

## Completion criteria

- A successful run persists its checkpoint; a failed send or analysis does not.
- Email Scout sends a status message when nothing actionable is found.
- Both workflows preserve their state across scheduled runs.
- The web cron is 16:05 UTC and Python files parse successfully.
