import imaplib
import email
from email.header import decode_header
from bs4 import BeautifulSoup
import os
import re
import markdown
import smtplib
import json
import tempfile
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import argparse
from datetime import datetime, timedelta
from email.utils import parseaddr
from urllib.parse import urlparse
from gemini_utils import generate_report
from email_html import render_digest_html
from story_enricher import enrich_newsletters, extract_story_links, render_payload

# Newsletters that are always relevant, whatever their keyword score.
KNOWN_NEWSLETTERS = {
    "marketing monk": "Marketing Monk",
    "nalin mehta": "Moneycontrol",
    "mailer.moneycontrol.com": "Moneycontrol",
    "entrackr": "Entrackr",
    "et ai": "ET AI",
    "economic times": "Economic Times",
    "dealroom": "Dealroom",
    "thevccorner": "The VC Corner",
    "thearcweb.com": "The Arc",
    "the-ken.com": "The Ken",
    "ettech.com": "ETtech",
    "vccircle.co": "VCCircle",
    "mctechnewsletter@moneycontrol.com": "MC Tech 3",
    "z47.com": "Z47",
    "thedailybriefing": "The Daily Brief by Zerodha",
    "subtextbyzerodha": "Subtext by Zerodha",
    "inc42": "Inc42",
    "yourstory": "YourStory",
}

# Transactional senders to skip, matched on the sender's address (not the display name),
# so e.g. "The Daily Brief by Zerodha" on Substack is not mistaken for a broker statement.
IGNORED_SENDER_DOMAINS = (
    "linkedin.com", "deloitte.com", "accenture.com", "oliverwyman.com", "meraki",
    "hdfcbank", "icicibank", "sbi.co.in", "onlinesbi", "axisbank", "zerodha.com", "zerodha.net",
    "cred.club", "github.com", "googlealerts-noreply@google.com",
)

EMAIL_ADDRESS = os.environ.get("EMAIL_ADDRESS")
EXTRA_DIGEST_RECIPIENTS = [
    e.strip() for e in os.environ.get(
        "EXTRA_DIGEST_RECIPIENTS", "rghvbhatia7@gmail.com,yashbharadwaj16@gmail.com"
    ).split(",") if e.strip()
]
def digest_recipients():
    seen, out = set(), []
    for e in [EMAIL_ADDRESS] + EXTRA_DIGEST_RECIPIENTS:
        if e and e.lower() not in seen:
            seen.add(e.lower()); out.append(e)
    return out
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
STATE_FILE = ".email_scout_state.json"

def safe_decode_header(header_value):
    if not header_value:
        return ""
    decoded_parts = decode_header(header_value)
    final_str = ""
    for text, encoding in decoded_parts:
        if isinstance(text, bytes):
            if encoding and '8bit' in encoding.lower():
                encoding = 'utf-8'
            try:
                enc = encoding if encoding else "utf-8"
                final_str += text.decode(enc, errors="ignore")
            except LookupError:
                final_str += text.decode("utf-8", errors="ignore")
        else:
            final_str += str(text)
    return final_str

def is_dynamic_newsletter(msg, subject, body_text):
    """
    Pure local heuristic filter: zero API calls, zero rate-limit consumption.
    Validates structural headers and computes a composite relevance score.
    """
    sender = msg.get("From", "").lower()
    subject_lower = subject.lower()

    # 1. Structural check: Must possess bulk newsletter markers
    has_list_header = bool(msg.get("List-Unsubscribe") or msg.get("List-Id"))
    has_footer_markers = "unsubscribe" in body_text.lower() and ("view in browser" in body_text.lower() or "read online" in body_text.lower())
    
    if not (has_list_header or has_footer_markers):
        return False

    # 2. Strict Negative Blacklist: Filter travel, consumer finance, rewards, and HR spam
    blacklist_senders = [
        "scapia", "redrail", "redbus", "airindia", "flyai", "maharajaclub",
        "glassdoor", "naukri", "indeed", "miraeasset", "camsonline", "kfintech",
        "icims", "talent", "jobs", "swiggy", "zomato", "makemytrip", "easemytrip"
    ]
    if any(b in sender for b in blacklist_senders):
        return False

    blacklist_keywords = [
        "dividend", "webinar", "hackathon", "upcoming holidays", "referral rewards",
        "travel hack", "savings of up to", "jobs in", "apply now", "complimentary wi-fi",
        "flat % off", "promo code", "cashback", "flight", "ticket booking", "order confirmed"
    ]
    if any(k in subject_lower for k in blacklist_keywords):
        return False

    # 3. Multi-Signal Scoring Engine
    score = 0
    text_sample = f"{subject_lower} {body_text[:1500].lower()}"

    # High-confidence VC / startup signals (+2 each)
    primary_signals = [
        r"\bfunding\b", r"\bseed round\b", r"\bseries [a-e]\b", r"\bventure capital\b",
        r"\braises? \$", r"\braises? ₹", r"\bvaluation\b", r"\bterm sheet\b", r"\bpitch deck\b",
        r"\bacquisition\b", r"\bacquires\b", r"\bmerger\b", r"\bipo\b", r"\bdealroom\b",
        r"\bcap table\b", r"\blps\b", r"\blimited partners\b", r"\bprivate equity\b"
    ]
    for pattern in primary_signals:
        if re.search(pattern, text_sample):
            score += 2

    # Broader industry & macro signals (+1 each)
    secondary_signals = [
        r"\bstartup\b", r"\bdeeptech\b", r"\bsemiconductor\b", r"\bgenerative ai\b",
        r"\bllm\b", r"\bmacroeconomic\b", r"\bcentral bank\b", r"\btreasury yields\b",
        r"\bbuyout\b", r"\bantitrust\b", r"\bchip playbook\b"
    ]
    for pattern in secondary_signals:
        if re.search(pattern, text_sample):
            score += 1

    return score >= 2

def parse_email_content(msg):
    subject = safe_decode_header(msg["Subject"])
    sender = msg.get("From", "").lower()
    sender_address = parseaddr(msg.get("From", ""))[1].lower()
    known_name = next((label for key, label in KNOWN_NEWSLETTERS.items() if key in sender), None)

    ignored_keywords = [
        "upi txn", "statement", "job search", "is hiring", "resignation",
        "registration approved", "invitation", "your posts got"
    ]
    if not known_name and (any(d in sender_address for d in IGNORED_SENDER_DOMAINS)
                           or any(k in subject.lower() for k in ignored_keywords)):
        return None

    html_content = ""
    raw_text = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if payload:
                try:
                    decoded = payload.decode('utf-8', errors='ignore')
                except Exception:
                    decoded = payload.decode('latin-1', errors='ignore')
                if ctype == "text/html":
                    html_content += decoded
                elif ctype == "text/plain":
                    raw_text += decoded
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            try:
                decoded = payload.decode('utf-8', errors='ignore')
            except Exception:
                decoded = payload.decode('latin-1', errors='ignore')
            html_content = decoded
            raw_text = decoded

    soup = BeautifulSoup(html_content if html_content else raw_text, 'html.parser')
    for tag in soup(["script", "style", "nav", "footer", "aside"]):
        tag.decompose()

    full_body_text = soup.get_text(separator=' ', strip=True)

    name = known_name
    if name:
        print(f"🎯 Matched {name}: {subject}", flush=True)
    elif is_dynamic_newsletter(msg, subject, full_body_text):
        display_name, address = parseaddr(msg.get("From", ""))
        name = safe_decode_header(display_name) or address
        print(f"🌐 Detected newsletter: {name} — {subject}", flush=True)
    else:
        return None

    # Story links to follow; the List-Unsubscribe URLs are excluded explicitly.
    unsubscribe_urls = re.findall(r"<(https?://[^>]+)>", msg.get("List-Unsubscribe", "") or "")
    stories = [{"headline": text, "url": href}
               for text, href in extract_story_links(soup, unsubscribe_urls)]
    print(f"   ↳ {len(stories)} story link(s) to follow", flush=True)
    return {"name": name, "subject": subject, "body": full_body_text, "stories": stories}

def read_inbox_checkpoint():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as state_file:
            return json.load(state_file)
    except FileNotFoundError:
        return None


def save_inbox_checkpoint(checkpoint):
    directory = os.path.dirname(os.path.abspath(STATE_FILE))
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as state_file:
        json.dump(checkpoint, state_file)
        state_file.write("\n")
        temporary_path = state_file.name
    os.replace(temporary_path, STATE_FILE)


def fetch_and_parse_inbox(since_hours=None):
    print("📬 Connecting to IMAP and checking for new inbox messages...", flush=True)
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        mail.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        status, _ = mail.select("inbox")
        if status != "OK":
            raise RuntimeError("Could not select the Gmail inbox.")

        validity_response = mail.response("UIDVALIDITY")
        validity_parts = validity_response[1] if validity_response else None
        if not validity_parts:
            raise RuntimeError("IMAP server did not provide UIDVALIDITY.")
        uid_validity = validity_parts[0].decode("ascii") if isinstance(validity_parts[0], bytes) else str(validity_parts[0])

        status, all_uids = mail.uid("search", None, "ALL")
        if status != "OK":
            raise RuntimeError("Could not list inbox message UIDs.")
        existing_uids = [int(uid) for uid in all_uids[0].split()]
        highest_uid = max(existing_uids, default=0)
        checkpoint = read_inbox_checkpoint()

        if since_hours:
            checkpoint = None  # test mode: scan a fixed window instead of the checkpoint
        if checkpoint and checkpoint.get("uid_validity") == uid_validity:
            previous_uid = int(checkpoint.get("last_uid", 0))
            checkpoint_uid = max(previous_uid, highest_uid)
            if highest_uid <= previous_uid:
                new_uids = []
            else:
                status, results = mail.uid("search", None, f"UID {previous_uid + 1}:{highest_uid}")
                if status != "OK":
                    raise RuntimeError("Could not search for new inbox messages.")
                new_uids = [int(uid) for uid in results[0].split()]
        else:
            checkpoint_uid = highest_uid
            # A missing/reset checkpoint gets one bounded recovery scan.
            since_date = (datetime.now() - timedelta(hours=since_hours or 24)).strftime("%d-%b-%Y")
            status, results = mail.uid("search", None, f'SINCE "{since_date}"')
            if status != "OK":
                raise RuntimeError("Could not perform the initial inbox scan.")
            new_uids = [int(uid) for uid in results[0].split()]
            print("No matching inbox checkpoint; using a one-time 24-hour recovery scan.", flush=True)

        print(f"Found {len(new_uids)} new inbox message(s). Processing...", flush=True)
        newsletters = []
        for uid in new_uids:
            res, msg_data = mail.uid("fetch", str(uid), "(RFC822)")
            if res != "OK":
                raise RuntimeError(f"Could not fetch inbox message UID {uid}.")

            for response_part in msg_data:
                if isinstance(response_part, tuple):
                    msg = email.message_from_bytes(response_part[1])
                    if EMAIL_ADDRESS.lower() in msg.get("From", "").lower():
                        continue
                    newsletter = parse_email_content(msg)
                    if newsletter:
                        newsletters.append(newsletter)

        return newsletters, {"uid_validity": uid_validity, "last_uid": checkpoint_uid}, len(new_uids)
    finally:
        try:
            mail.logout()
        except Exception:
            pass


def send_status_email(message, scanned_count):
    msg = MIMEMultipart("alternative")
    msg["From"] = EMAIL_ADDRESS
    msg["To"] = EMAIL_ADDRESS
    msg["Subject"] = "📬 Email Scout: no actionable newsletter insights today"
    body = f"Email Scout completed its inbox scan.\n\n{message}\nMessages checked: {scanned_count}."
    msg.attach(MIMEText(body, "plain"))
    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.starttls()
        server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        server.sendmail(EMAIL_ADDRESS, EMAIL_ADDRESS, msg.as_string())
    print("📬 Email Scout status email dispatched.", flush=True)

def _host(url):
    return urlparse(url or "").netloc.lower().removeprefix("www.")


OUTLET_HOSTS = {
    "moneycontrol": {"moneycontrol.com"},
    "economic times": {"economictimes.indiatimes.com", "epaper.indiatimes.com"},
    "the economic times": {"economictimes.indiatimes.com", "epaper.indiatimes.com"},
    "et ai": {"economictimes.indiatimes.com"},
    "ettech": {"ettech.com", "economictimes.indiatimes.com", "epaper.indiatimes.com"},
    "dealroom": {"dealroom.co"},
    "inc42": {"inc42.com"},
    "entrackr": {"entrackr.com"},
    "yourstory": {"yourstory.com"},
    "vccircle": {"vccircle.com"},
    "the ken": {"the-ken.com"},
    "the arc": {"thearcweb.com"},
}

_LINK_STOPWORDS = {
    "with", "from", "that", "this", "will", "have", "after", "over", "into",
    "says", "said", "india", "indian", "startup", "startups", "funding",
    "round", "crore", "million", "billion", "raises", "raised", "news",
    "company", "market", "shares", "share", "stock", "growth", "revenue",
    "profit", "loss", "year", "quarter", "results", "report", "update",
    "moneycontrol", "economic", "times", "ettech", "dealroom", "inc42",
    "entrackr", "yourstory", "vccircle", "source", "article", "articles",
    "story", "stories", "latest", "today", "https", "http", "www", "com",
    "html", "business", "markets", "technology", "tech", "economy",
}


def _slug_words(url):
    """Distinctive words in a URL path slug (not host/query)."""
    path = urlparse(url or "").path.lower()
    return {w for w in re.findall(r"[a-z][a-z0-9]+", path)
            if len(w) > 2 and w not in _LINK_STOPWORDS
            and not w.isdigit()}


def _slug_matches_row(url, line_words, context_words):
    """Stricter validation (30 Dec 2026): a link only stays if a
    distinctive company/topic word from its row appears in the article
    URL slug. PC Jeweller -> Cyient DLM and GCC -> Tata market-cap
    links passed the outlet/reuse checks but fail this one. Rows whose
    own line carries the company are checked on that line; split-cell
    rows fall back to neighbouring lines."""
    slug = _slug_words(url)
    if not slug:
        return False
    row = {w for w in line_words if len(w) > 2 and w not in _LINK_STOPWORDS}
    if slug & row:
        return True
    # Only use context when the line itself is a bare source cell.
    if len(row) <= 2:
        ctx = {w for w in context_words
               if len(w) > 2 and w not in _LINK_STOPWORDS}
        return bool(slug & ctx)
    return False


def fix_source_links(markdown_report, newsletters):
    """Repair broken source links in the generated report.

    Gemini breaks source links three ways: shortening a URL to the outlet's
    bare domain, attaching one article's URL to every row (26 Dec 2026:
    all 12 deal rows pointed at the same ET AI article, labelled
    Moneycontrol), and labelling a link with a different outlet than the
    URL's host. A link is treated as broken when it is bare-domain, when
    its label names a known outlet whose host does not match the URL, or
    when the same URL is reused for three or more rows. Broken links are
    replaced with the collected article URL whose headline words match
    the row; when no candidate matches confidently, the link is dropped
    to plain text rather than pointing at the wrong article.
    """
    by_host = {}
    for newsletter in newsletters:
        for story in newsletter.get("stories", []):
            url = story.get("source_url") or story.get("url") or ""
            parsed = urlparse(url)
            if parsed.netloc and (parsed.path.strip("/") or parsed.query):
                by_host.setdefault(_host(url), []).append((story.get("headline", ""), url))

    link_re = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
    url_counts = {}
    for _, url in link_re.findall(markdown_report):
        url_counts[url] = url_counts.get(url, 0) + 1
    # Cap how often any URL can appear in the sent mail. Without this the
    # repair itself can swap many broken links to the same matching
    # article (28 Dec 2026: one Dealroom roundup page on 15 rows).
    final_counts = {}

    def host_matches(host, allowed):
        return any(host == a or host.endswith("." + a) for a in allowed)

    lines = markdown_report.splitlines()
    out_lines = []
    for i, line in enumerate(lines):
        # The row itself outweighs neighbouring rows: table rows carry the
        # company name on the link's own line, split-cell rows just above it.
        context = "\n".join(lines[max(0, i - 3):i])
        # Strip link URLs before word matching, otherwise a wrong
        # article's slug words are present in the row via the URL
        # itself and every link appears to match its row.
        clean_line = link_re.sub(r"\1", line)
        clean_context = link_re.sub(r"\1", context)
        line_words = set(re.findall(r"[a-z0-9]+", clean_line.lower()))
        context_words = set(re.findall(r"[a-z0-9]+", clean_context.lower()))

        def repl(match, line_words=line_words, context_words=context_words):
            label, url = match.group(1), match.group(2).strip()
            parsed = urlparse(url)
            host = _host(url)
            label_key = label.strip().strip("[] ").lower()
            allowed = OUTLET_HOSTS.get(label_key)
            bare = not (parsed.path.strip("/") or parsed.query)
            # A roundup/resource page is not a specific article.
            roundup = "/resources/" in parsed.path
            wrong_outlet = allowed is not None and not host_matches(host, allowed)
            repeated = url_counts.get(url, 0) >= 3
            slug_mismatch = not bare and not _slug_matches_row(
                url, line_words, context_words)
            if not (bare or roundup or wrong_outlet or repeated
                    or slug_mismatch):
                final_counts[url] = final_counts.get(url, 0) + 1
                return match.group(0)  # specific article, right outlet, not reused

            if allowed:
                candidates = [c for h in allowed for c in by_host.get(h, [])]
                # Collected URLs may sit on a subdomain of the outlet host.
                candidates += [c for h, cs in by_host.items()
                               if host_matches(h, allowed) for c in cs
                               if c not in candidates]
            elif bare:
                candidates = by_host.get(host, [])
            else:
                candidates = [c for cs in by_host.values() for c in cs]
            candidates = [(h, u) for h, u in candidates
                          if u != url and "/resources/" not in urlparse(u).path
                          and final_counts.get(u, 0) < 2
                          and _slug_matches_row(u, line_words, context_words)]

            # Score on the row's own line first; neighbouring lines are
            # only a fallback for split-cell rows, since they also carry
            # the previous rows' company names.
            scored = []
            for headline, candidate_url in candidates:
                words = {w for w in re.findall(r"[a-z0-9]+", headline.lower())
                         if len(w) > 3 and w not in _LINK_STOPWORDS}
                scored.append((len(words & line_words), candidate_url))
            if not scored or max(s for s, _ in scored) == 0:
                scored = []
                for headline, candidate_url in candidates:
                    words = {w for w in re.findall(r"[a-z0-9]+", headline.lower())
                             if len(w) > 3 and w not in _LINK_STOPWORDS}
                    scored.append((len(words & context_words), candidate_url))
            scored.sort(reverse=True)
            if scored and scored[0][0] >= 1 and (
                    len(scored) == 1 or scored[0][0] > scored[1][0]):
                final_counts[scored[0][1]] = final_counts.get(scored[0][1], 0) + 1
                return f"[{label}]({scored[0][1]})"
            if len(candidates) == 1 and bare and not repeated:
                final_counts[candidates[0][1]] = final_counts.get(candidates[0][1], 0) + 1
                return f"[{label}]({candidates[0][1]})"
            return label  # no confident article: plain text beats a wrong link

        out_lines.append(link_re.sub(repl, line))

    return "\n".join(out_lines)


def build_prompt(raw_content):
    return f"""
    You are an elite venture capital research analyst running an automated daily curation desk.

    Source material: each NEWSLETTER block is the newsletter's own text. Each [STORY] under it is
    a story the newsletter linked to, with the SOURCE URL and, where it could be retrieved, the FULL
    TEXT of the article (from the link itself or from other outlets' coverage). A "Web search
    findings" block, if present, holds web-verified details for stories whose articles could not be
    opened. Prefer the full article text and web findings over the newsletter's short blurbs.

    {raw_content}

    Execution Protocol:
    1. EXHAUSTIVE EXTRACTION: Extract EVERY startup funding round, venture capital deal, acquisition, and significant tech/macro shift mentioned in the source material. Do not truncate, omit, or limit to a "top" list.
    2. COMPLETE PICTURE: For each item, fill in the specifics the full articles give: exact amount and round, valuation, lead and participating investors, what the company does, revenue or traction figures, and why it matters. Never invent a figure; leave a cell as "—" if no source states it.
    3. MASTER DEALS TABLE: Place all funding rounds and deals into a comprehensive Markdown table:
       | Company | Sector / Focus | Amount / Valuation | Lead Investors / Backers | Strategic Highlight | Source |
       The Source cell is a Markdown link [outlet](SOURCE URL) to the story.
       Copy each SOURCE URL exactly, in full, character for character. Never shorten
       it to the outlet's domain or homepage (e.g. never link to https://inc42.com/
       when the SOURCE is https://inc42.com/buzz/some-article/): the link must open
       the specific article, not the website.
    4. THEMATIC SECTIONS: For macro trends, regulatory changes, or AI developments that do not fit the table, write dense bullet points under clear headers (e.g., ## AI & Deep Tech, ## Policy & Macro), each ending with a [source](URL) link where one exists, using the full SOURCE URL exactly as given, never just the domain.
    5. STYLE: Dense, factual, and strictly executive-ready. Avoid conversational preamble or meta-commentary.
    """


def analyze_and_dispatch(newsletters, scanned_count, dry_run=False):
    if not newsletters:
        message = "No new newsletter content matched the scout's filters." if scanned_count else "No new inbox messages were found."
        print(message, flush=True)
        if not dry_run:
            send_status_email(message, scanned_count)
        return

    print(f"🔍 Following the stories in {len(newsletters)} newsletter(s)...", flush=True)
    enrich_newsletters(newsletters, GEMINI_API_KEY)
    raw_content = render_payload(newsletters)
    prompt = build_prompt(raw_content)
    if dry_run:
        with open("dry_run_payload.txt", "w", encoding="utf-8") as out:
            out.write(prompt)
        print(f"🧪 Dry run: wrote the {len(prompt):,}-char prompt to dry_run_payload.txt; no Gemini call, no email.", flush=True)
        return

    print("🧠 Piping intelligent payload to Gemini...", flush=True)
    markdown_report = generate_report(GEMINI_API_KEY, prompt)
    markdown_report = fix_source_links(markdown_report, newsletters)

    styled_html = render_digest_html(markdown_report, "🚀 Executive VC Intelligence", "Automated Virtual VC Pipeline • Powered by Gemini", accent="#1a73e8")
    
    msg = MIMEMultipart('alternative')
    msg['From'] = EMAIL_ADDRESS
    recipients = digest_recipients()
    msg['To'] = ", ".join(recipients)
    msg['Subject'] = "🚀 Curated Deep-Dive VC & Market Intelligence"
    msg.attach(MIMEText(markdown_report, 'plain'))
    msg.attach(MIMEText(styled_html, 'html'))
    
    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.starttls()
        server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        server.sendmail(EMAIL_ADDRESS, recipients, msg.as_string())
    print("Success! Mobile-responsive HTML brief dispatched.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Email Scout")
    parser.add_argument("--dry-run", action="store_true",
                        help="Build the enriched prompt only: no Gemini report, no email, no checkpoint update.")
    parser.add_argument("--since-hours", type=int,
                        help="Scan this many hours of inbox instead of resuming from the checkpoint.")
    parser.add_argument("--eml", nargs="+",
                        help="Test on saved .eml files instead of the inbox (implies --dry-run).")
    args = parser.parse_args()

    if args.eml:
        letters = []
        for path in args.eml:
            with open(path, "rb") as handle:
                parsed = parse_email_content(email.message_from_bytes(handle.read()))
            if parsed:
                letters.append(parsed)
        analyze_and_dispatch(letters, len(args.eml), dry_run=True)
        raise SystemExit(0)

    if not EMAIL_ADDRESS or not EMAIL_PASSWORD or not GEMINI_API_KEY:
        raise SystemExit("Missing EMAIL_ADDRESS, EMAIL_PASSWORD, or GEMINI_API_KEY.")

    newsletters, checkpoint, scanned_count = fetch_and_parse_inbox(args.since_hours)
    analyze_and_dispatch(newsletters, scanned_count, dry_run=args.dry_run)
    if not args.dry_run and not args.since_hours:
        save_inbox_checkpoint(checkpoint)
