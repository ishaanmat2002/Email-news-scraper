import imaplib
import email
from email.header import decode_header
from bs4 import BeautifulSoup
from google import genai
import os
import markdown
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timedelta
from playwright.sync_api import sync_playwright
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from google.genai.errors import ServerError

EMAIL_ADDRESS = os.environ.get("EMAIL_ADDRESS")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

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
    Surgical link processor: Ensures it only follows valid article paths 
    and handles ad-overlay dismissal plus 'Read More' expansion.
    """
    ignored_domains = ["facebook.com", "twitter.com", "linkedin.com", "instagram.com", "youtube.com", "t.co", "unsub", "mailto:", "tel:"]
    if not url or not url.startswith("http") or any(d in url.lower() for d in ignored_domains):
        return ""
    
    clean_url = url.rstrip('/')
    if clean_url in ["https://entrackr.com", "https://www.moneycontrol.com", "https://moneycontrol.com", "https://www.entrackr.com"]:
        return ""

    print(f"   🌐 Surgical browser navigation to article: {url}")
    article_text = ""
    
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
            page = context.new_page()
            
            page.goto(url, timeout=25000, wait_until="domcontentloaded")
            
            # Dismiss pop-up ad overlays
            try:
                skip_selectors = ["button:has-text('Skip')", "div.skip-ad", ".ad-close", "#dismiss-button", "span.close"]
                for selector in skip_selectors:
                    if page.locator(selector).is_visible(timeout=1500):
                        page.locator(selector).first.click()
                        break
            except Exception:
                pass 
                
            # Click 'Read More' buttons if collapsed
            try:
                read_more_selectors = ["text=Read More", "text=READ MORE", ".read-more-btn", "a:has-text('Full Story')"]
                for selector in read_more_selectors:
                    if page.locator(selector).is_visible(timeout=1500):
                        page.locator(selector).first.click()
                        page.wait_for_timeout(1000) 
                        break
            except Exception:
                pass 
                
            article_text = page.locator("body").inner_text()
            browser.close()
    except Exception as e:
        print(f"   Browser navigation error for {url}: {e}")
        
    return article_text

def parse_email_content(msg):
    subject = safe_decode_header(msg["Subject"])
    sender = msg.get("From", "").lower()
    
    html_content = ""
    raw_text = ""
    
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if payload:
                try:
                    decoded_payload = payload.decode('utf-8', errors='ignore')
                except Exception:
                    decoded_payload = payload.decode('latin-1', errors='ignore')
                    
                if ctype == "text/html":
                    html_content += decoded_payload
                elif ctype == "text/plain":
                    raw_text += decoded_payload
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            try:
                decoded_payload = payload.decode('utf-8', errors='ignore')
            except Exception:
                decoded_payload = payload.decode('latin-1', errors='ignore')
            html_content = decoded_payload
            raw_text = decoded_payload

    soup = BeautifulSoup(html_content if html_content else raw_text, 'html.parser')
    for tag in soup(["script", "style", "nav", "footer", "aside"]):
        tag.decompose()
        
    full_body_text = soup.get_text(separator=' ', strip=True)
    
    # --- PRECISION ROUTING RULES ---
    
    if "marketing monk" in sender:
        if "lead story" in full_body_text.lower() or "breaking news" in full_body_text.lower():
            print(f"🎯 Matched Marketing Monk filter: {subject}")
            return f"\n\n--- MARKETING MONK ({subject}) ---\n{full_body_text[:4000]}\n"
        return None

    elif "nalin mehta" in sender or "mailer.moneycontrol.com" in sender:
        print(f"🎯 Matched Nalin Mehta / Moneycontrol digest: {subject}")
        extracted_external_text = ""
        for a in soup.find_all('a', href=True):
            href = a['href']
            if "moneycontrol.com" in href:
                content = browse_and_extract_article(href)
                if len(content) > 300:
                    extracted_external_text += f"\n[MONEYCONTROL ARTICLE CONTENT]\n{content[:3000]}\n"
                    break
                    
        return f"\n\n--- NALIN MEHTA / MONEYCONTROL ({subject}) ---\nEssay Body:\n{full_body_text[:2000]}\n{extracted_external_text}\n"

    elif "entrackr.com" in sender or "entrackr" in sender:
        print(f"🎯 Matched Entrackr newsletter: {subject}")
        extracted_external_text = ""
        for a in soup.find_all('a', href=True):
            href = a['href']
            if "entrackr.com" in href and len(href) > 25:
                content = browse_and_extract_article(href)
                if len(content) > 300:
                    extracted_external_text += f"\n[ENTRACKR ARTICLE CONTENT]\n{content[:3000]}\n"
                    break
                    
        return f"\n\n--- ENTRACKR ({subject}) ---\n{full_body_text[:1500]}\n{extracted_external_text}\n"

    elif "et ai" in sender or "economic times" in sender:
        print(f"🎯 Matched ET AI digest (Fallback Mode): {subject}")
        return f"\n\n--- ET AI DIGEST ({subject}) ---\n{full_body_text[:4000]}\n"

    elif "a16z" in sender or "the arc" in sender or len(full_body_text) > 300:
        print(f"🎯 Captured deep content source: {subject}")
        return f"\n\n--- DEEP CONTENT SOURCE ({subject}) ---\n{full_body_text[:4000]}\n"
        
    return None

def fetch_and_parse_inbox():
    print("📬 Connecting to IMAP using a rolling 24-hour window...")
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    mail.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
    mail.select("inbox")

    since_date = (datetime.now() - timedelta(hours=24)).strftime("%d-%b-%Y")
    search_query = f'(SINCE "{since_date}" NOT FROM "{EMAIL_ADDRESS}")'
    
    status, messages = mail.search(None, search_query)
    if status != 'OK' or not messages[0]:
        print(f"No emails found in the last 24 hours (since {since_date}).")
        return None

    msg_nums = messages[0].split()
    print(f"Found {len(msg_nums)} email(s) in the last 24 hours. Processing...")

    consolidated_payload = ""
    for num in msg_nums:
        res, msg_data = mail.fetch(num, '(RFC822)')
        if res != 'OK': continue
        
        for response_part in msg_data:
            if isinstance(response_part, tuple):
                msg = email.message_from_bytes(response_part[1])
                processed_chunk = parse_email_content(msg)
                if processed_chunk:
                    consolidated_payload += processed_chunk

    mail.logout()
    return consolidated_payload

@retry(
    retry=retry_if_exception_type(ServerError),
    wait=wait_exponential(multiplier=2, min=4, max=60),
    stop=stop_after_attempt(3)
)
def analyze_and_dispatch(raw_content):
    if not raw_content or len(raw_content.strip()) < 50:
        print("No actionable newsletter insights to process.")
        return
        
    print("🧠 Piping intelligent payload to Gemini 3.5 Flash...")
    client = genai.Client(api_key=GEMINI_API_KEY)
    
    prompt = f"""
    You are an elite venture capital research analyst running an automated curation desk.
    
    Raw Consolidated Newsletters & Expanded Articles:
    {raw_content}
    
    Execution Protocol:
    1. FILTER: Isolate high-value intelligence regarding startup fundings, VC investments, market shifts, and deep-tech trends. Ignore advertisements and promotions.
    2. SYNTHESIZE: Extract core metrics, deal sizes, strategic highlights, and thesis points.
    3. FORMAT: Output a clean, structured MECE Markdown briefing using clear headings and bullet points. Whenever comparing data points or metrics across companies, include a clean Markdown table.
    """
    
    response = client.models.generate_content(
        model='gemini-3.5-flash',
        contents=prompt
    )
    
    markdown_report = response.text
    
    # Convert Markdown to HTML and wrap tables in mobile-responsive container divs
    html_body = markdown.markdown(markdown_report, extensions=['extra', 'nl2br', 'tables'])
    
    # Wrap standard <table> tags in a scrollable div for mobile phone responsiveness
    html_body = html_body.replace("<table>", "<div class=\"table-container\"><table>").replace("</table>", "</table></div>")
    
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
      
      /* MOBILE-RESPONSIVE SWIPEABLE TABLES */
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
        <div class="footer">Automated Virtual VC Pipeline • Powered by Gemini 3.5 Flash</div>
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
    
    server = smtplib.SMTP("smtp.gmail.com", 587)
    server.starttls()
    server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
    server.sendmail(EMAIL_ADDRESS, EMAIL_ADDRESS, msg.as_string())
    server.close()
    print("Success! Mobile-responsive HTML brief dispatched.")

if __name__ == "__main__":
    if not EMAIL_ADDRESS or not EMAIL_PASSWORD or not GEMINI_API_KEY:
        print("Missing environment variables.")
        exit(1)
        
    payload = fetch_and_parse_inbox()
    if payload:
        analyze_and_dispatch(payload)
    else:
        print("Inbox sweep complete. Zero new valid payloads.")
