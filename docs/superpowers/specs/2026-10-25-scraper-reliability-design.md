# Scraper reliability design

## Goal

Make Email Scout avoid reprocessing the same inbox messages, make quiet runs visible, and keep the web scraper's RSS checkpoint consistent with successful processing and delivery.

## Behavior

- Email Scout tracks Gmail IMAP UIDs and UIDVALIDITY in a committed JSON state file. It advances the checkpoint only after a report or no-actionable status email is delivered.
- If the mailbox UID namespace changes or the checkpoint is missing, Email Scout performs one bounded 24-hour recovery scan.
- The web scraper stages new RSS headlines in memory and writes them only after analysis and any required email delivery succeeds. Feed, Gemini, SMTP, or state-write failures fail the run.
- Both scrapers try Gemini 3.8 Flash, then 3.6 Flash, then 3.5 Flash Lite when a retryable availability or quota error persists.
- The web schedule is corrected to 16:05 UTC (21:35 IST). GitHub Actions scheduling remains best-effort.

## Operational note

State files are committed by their respective workflows so scheduled runners retain checkpoints. Exact-time starts need a separate scheduler service and credentials.
