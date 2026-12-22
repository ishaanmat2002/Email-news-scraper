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
from gemini_utils import generate_report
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
    4. THEMATIC SECTIONS: For macro trends, regulatory changes, or AI developments that do not fit the table, write dense bullet points under clear headers (e.g., ## AI & Deep Tech, ## Policy & Macro), each ending with a [source](URL) link where one exists.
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
    
    # Convert Markdown to HTML and wrap tables in mobile-responsive containers
    html_body = markdown.markdown(markdown_report, extensions=['extra', 'nl2br', 'tables'])
    html_body = html_body.replace("<table>", '<div class="table-container"><table>').replace("</table>", "</table></div>")
    
    styled_html = f"""
    <html>
    <head>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
      body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif; line-height: 1.6; color: #333333; padding: 10px; max-width: 850px; margin: auto; background: #f4f6f8; }}
      .wrapper {{ background: #ffffff; padding: 25px; border-radius: 8px; box-shadow: 0 4px 12px rgba(0,0,0,0.05); border-top: 4px solid #1a73e8; }}
      h1 {{ color: #1a1a1a; font-size: 22px; border-bottom: 2px solid #eaeaea; padding-bottom: 10px; margin-top: 0; }}
      h2 {{ color: #202124; font-size: 16px; margin-top: 25px; border-bottom: 1px solid #eaeaea; padding-bottom: 6px; }}
      ul {{ padding-left: 18px; }}
      li {{ margin-bottom: 8px; font-size: 14px; }}
      strong {{ color: #202124; }}
      .table-container {{ width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; margin: 15px 0; border: 1px solid #e0e0e0; border-radius: 6px; }}
      table {{ width: 100%; border-collapse: collapse; font-size: 13px; text-align: left; background: #fff; }}
      th, td {{ padding: 10px 12px; border-bottom: 1px solid #eaeaea; }}
      th {{ background: #f1f3f4; color: #202124; font-weight: 600; white-space: nowrap; }}
      tr:last-child td {{ border-bottom: none; }}
      @media screen and (max-width: 600px) {{
        .wrapper {{ padding: 12px; }}
        body {{ padding: 0; background: #ffffff; }}
        table, th, td {{ font-size: 12px; padding: 8px; }}
      }}
      .footer {{ margin-top: 25px; font-size: 11px; color: #80868b; text-align: center; border-top: 1px solid #eaeaea; padding-top: 12px; }}
    </style>
    </head>
    <body>
      <div class="wrapper">
        <h1>🚀 Executive VC Intelligence</h1>
        {html_body}
        <div class="footer">Automated Virtual VC Pipeline • Powered by Gemini</div>
      </div>
    </body>
    </html>
    """
    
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
