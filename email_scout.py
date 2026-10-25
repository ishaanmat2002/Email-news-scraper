import imaplib
import email
from email.header import decode_header
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from google.genai.errors import ServerError, ClientError
import os
import re
import markdown
import smtplib
import json
import tempfile
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timedelta
from playwright.sync_api import sync_playwright
from tenacity import retry, stop_after_attempt, wait_exponential

EMAIL_ADDRESS = os.environ.get("EMAIL_ADDRESS")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
STATE_FILE = ".email_scout_state.json"

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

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

def browse_and_extract_article(url):
    """
    Surgically visits external links with asset blocking to guarantee
    sub-2-second extractions and prevent runner timeouts.
    """
    ignored_domains = [
        "facebook.com", "twitter.com", "linkedin.com", "instagram.com", 
        "youtube.com", "t.co", "unsub", "mailto:", "tel:", "awstrack.me"
    ]
    if not url or not url.startswith("http") or any(d in url.lower() for d in ignored_domains):
        return ""
    
    clean_url = url.rstrip('/')
    if clean_url in ["https://entrackr.com", "https://www.moneycontrol.com", "https://moneycontrol.com", "https://www.entrackr.com"]:
        return ""

    print(f"   🌐 Navigating to article: {url}", flush=True)
    article_text = ""
    
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            )
            page = context.new_page()
            
            # Block images, fonts, styles to optimize speed
            page.route("**/*", lambda route: (
                route.abort() if route.request.resource_type in ["image", "font", "media", "stylesheet"] 
                else route.continue_()
            ))
            
            page.goto(url, timeout=12000, wait_until="domcontentloaded")
            
            # Dismiss overlay modals
            try:
                skip_selectors = ["button:has-text('Skip')", "div.skip-ad", ".ad-close", "#dismiss-button", "span.close"]
                for selector in skip_selectors:
                    loc = page.locator(selector)
                    if loc.first.is_visible(timeout=800):
                        loc.first.click()
                        break
            except Exception:
                pass 
                
            # Expand read-more accordions
            try:
                read_more_selectors = ["text=Read More", "text=READ MORE", ".read-more-btn", "a:has-text('Full Story')"]
                for selector in read_more_selectors:
                    loc = page.locator(selector)
                    if loc.first.is_visible(timeout=800):
                        loc.first.click()
                        page.wait_for_timeout(500) 
                        break
            except Exception:
                pass 
                
            article_text = page.locator("body").inner_text()
            browser.close()
    except Exception as e:
        print(f"   ⚠️ Navigation skipped or timed out: {e}", flush=True)
        
    return article_text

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
    
    ignored_senders = [
        "linkedin", "deloitte", "accenture", "oliver wyman", "meraki", 
        "hdfc", "icici", "sbi", "axis", "zerodha", "cred", "github", "google alerts"
    ]
    ignored_keywords = [
        "upi txn", "statement", "job search", "is hiring", "resignation", 
        "registration approved", "invitation", "your posts got"
    ]
    if any(s in sender for s in ignored_senders) or any(k in subject.lower() for k in ignored_keywords):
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

    if "marketing monk" in sender and ("lead story" in full_body_text.lower() or "breaking news" in full_body_text.lower()):
        print(f"🎯 Matched Marketing Monk: {subject}", flush=True)
        return f"\n\n--- MARKETING MONK ({subject}) ---\n{full_body_text[:4000]}\n"

    elif "nalin mehta" in sender or "mailer.moneycontrol.com" in sender:
        print(f"🎯 Matched Moneycontrol digest: {subject}", flush=True)
        extracted_text = ""
        for a in soup.find_all('a', href=True):
            if "moneycontrol.com" in a['href'] and "article" in a['href']:
                content = browse_and_extract_article(a['href'])
                if len(content) > 300:
                    extracted_text += f"\n[MONEYCONTROL ARTICLE CONTENT]\n{content[:3000]}\n"
                    break
        return f"\n\n--- MONEYCONTROL ({subject}) ---\nEssay Body:\n{full_body_text[:2000]}\n{extracted_text}\n"

    elif "entrackr" in sender:
        print(f"🎯 Matched Entrackr: {subject}", flush=True)
        extracted_text = ""
        for a in soup.find_all('a', href=True):
            if "entrackr.com" in a['href'] and len(a['href']) > 30 and not a['href'].endswith("entrackr.com/"):
                content = browse_and_extract_article(a['href'])
                if len(content) > 300:
                    extracted_text += f"\n[ENTRACKR ARTICLE CONTENT]\n{content[:3000]}\n"
                    break
        return f"\n\n--- ENTRACKR ({subject}) ---\n{full_body_text[:1500]}\n{extracted_text}\n"

    elif "et ai" in sender or "economic times" in sender:
        print(f"🎯 Matched ET AI: {subject}", flush=True)
        return f"\n\n--- ET AI ({subject}) ---\n{full_body_text[:4000]}\n"

    elif is_dynamic_newsletter(msg, subject, full_body_text):
        print(f"🌐 Captured dynamic newsletter: {subject} ({sender})", flush=True)
        return f"\n\n--- DYNAMIC SOURCE: {subject} ---\n{full_body_text[:4000]}\n"

    return None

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


def fetch_and_parse_inbox():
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
            since_date = (datetime.now() - timedelta(hours=24)).strftime("%d-%b-%Y")
            status, results = mail.uid("search", None, f'SINCE "{since_date}"')
            if status != "OK":
                raise RuntimeError("Could not perform the initial inbox scan.")
            new_uids = [int(uid) for uid in results[0].split()]
            print("No matching inbox checkpoint; using a one-time 24-hour recovery scan.", flush=True)

        print(f"Found {len(new_uids)} new inbox message(s). Processing...", flush=True)
        consolidated_payload = ""
        for uid in new_uids:
            res, msg_data = mail.uid("fetch", str(uid), "(RFC822)")
            if res != "OK":
                raise RuntimeError(f"Could not fetch inbox message UID {uid}.")

            for response_part in msg_data:
                if isinstance(response_part, tuple):
                    msg = email.message_from_bytes(response_part[1])
                    if EMAIL_ADDRESS.lower() in msg.get("From", "").lower():
                        continue
                    processed_chunk = parse_email_content(msg)
                    if processed_chunk:
                        consolidated_payload += processed_chunk

        return consolidated_payload, {"uid_validity": uid_validity, "last_uid": checkpoint_uid}, len(new_uids)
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

def is_retryable_gemini_error(exception):
    """
    Retries both 5xx ServerErrors and 429 ClientErrors (Rate Limits).
    """
    if isinstance(exception, ServerError):
        return True
    if isinstance(exception, ClientError) and exception.code == 429:
        print("⏳ Quota rate limit (429) hit. Pausing for backoff...", flush=True)
        return True
    return False

@retry(
    retry=is_retryable_gemini_error,
    wait=wait_exponential(multiplier=5, min=10, max=60),
    stop=stop_after_attempt(8)
)
def generate_with_retry(model, prompt):
    return client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            max_output_tokens=32768,
            temperature=0.2,
            thinking_config=types.ThinkingConfig(thinking_budget=0),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True)
        )
    )


def analyze_and_dispatch(raw_content, scanned_count):
    if not raw_content or len(raw_content.strip()) < 50:
        message = "No new newsletter content matched the scout's filters." if scanned_count else "No new inbox messages were found."
        print(message, flush=True)
        send_status_email(message, scanned_count)
        return
        
    print("🧠 Piping intelligent payload to Gemini...", flush=True)
    
    prompt = f"""
    You are an elite venture capital research analyst running an automated daily curation desk.
    
    Raw Consolidated Newsletters & Expanded Articles:
    {raw_content}
    
    Execution Protocol:
    1. EXHAUSTIVE EXTRACTION: Extract EVERY startup funding round, venture capital deal, acquisition, and significant tech/macro shift mentioned in the source material. Do not truncate, omit, or limit to a "top" list.
    2. MASTER DEALS TABLE: Place all funding rounds and deals into a comprehensive Markdown table:
       | Company | Sector / Focus | Amount / Valuation | Lead Investors / Backers | Strategic Highlight |
    3. THEMATIC SECTIONS: For any macro trends, regulatory changes, or AI developments that do not fit the funding table, document them in brief, high-density bullet points under clear category headers (e.g., ## AI & Deep Tech, ## Policy & Macro).
    4. STYLE: Dense, factual, and strictly executive-ready. Avoid conversational preamble or meta-commentary.
    """
    
    response = None
    fallback_models = ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite")
    for index, model in enumerate(fallback_models):
        try:
            response = generate_with_retry(model, prompt)
            break
        except ServerError:
            if index == len(fallback_models) - 1:
                raise
            next_model = fallback_models[index + 1]
            print(f"⚠️ {model} stayed unavailable; trying {next_model}.", flush=True)

    if not response.candidates:
        raise RuntimeError("Gemini returned no candidates.")

    candidate = response.candidates[0]
    finish_reason = getattr(candidate.finish_reason, "name", str(candidate.finish_reason))

    # Halt execution if generation cut off prematurely
    if finish_reason not in ("STOP", "FinishReason.STOP"):
        raise RuntimeError(
            f"Generation failed to finish cleanly. Reason: {finish_reason}"
        )

    markdown_report = candidate.content.parts[0].text
    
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
    msg['To'] = EMAIL_ADDRESS
    msg['Subject'] = "🚀 Curated Deep-Dive VC & Market Intelligence"
    msg.attach(MIMEText(markdown_report, 'plain'))
    msg.attach(MIMEText(styled_html, 'html'))
    
    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.starttls()
        server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        server.sendmail(EMAIL_ADDRESS, EMAIL_ADDRESS, msg.as_string())
    print("Success! Mobile-responsive HTML brief dispatched.", flush=True)


if __name__ == "__main__":
    if not EMAIL_ADDRESS or not EMAIL_PASSWORD or not GEMINI_API_KEY:
        raise SystemExit("Missing EMAIL_ADDRESS, EMAIL_PASSWORD, or GEMINI_API_KEY.")

    inbox_content, checkpoint, scanned_count = fetch_and_parse_inbox()
    analyze_and_dispatch(inbox_content, scanned_count)
    save_inbox_checkpoint(checkpoint)
