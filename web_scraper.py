import requests
import markdown
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from google.genai.errors import ServerError, ClientError
import os
import time
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from tenacity import retry, stop_after_attempt, wait_exponential

EMAIL_ADDRESS = os.environ.get("EMAIL_ADDRESS")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")
GEMINI_API_KEY_WEB = os.environ.get("GEMINI_API_KEY_WEB")

# Verified RSS Feed Sources
SOURCES = {
    "tech_funding_news": {
        "url": "https://techfundingnews.com/feed/",
        "memory_file": "last_headline_tfn.txt",
        "name": "Tech Funding News"
    },
    "entrackr": {
        "url": "https://entrackr.com/rss",
        "memory_file": "last_headline_entrackr.txt",
        "name": "Entrackr"
    },
    "yourstory": {
        "url": "https://yourstory.com/feed",
        "memory_file": "last_headline_ys.txt",
        "name": "YourStory"
    },
    "inc42": {
        "url": "https://inc42.com/feed/",
        "memory_file": "last_headline_inc42.txt",
        "name": "Inc42"
    }
}

def get_last_scraped_headline(memory_file):
    try:
        if os.path.exists(memory_file):
            with open(memory_file, "r", encoding="utf-8") as file:
                return file.read().strip()
    except Exception as e:
        print(f"   Warning: Could not read memory file {memory_file}: {e}")
    return None

def save_last_headline(memory_file, headline):
    try:
        with open(memory_file, "w", encoding="utf-8") as file:
            file.write(headline.strip())
    except Exception as e:
        print(f"   Warning: Could not save memory file {memory_file}: {e}")

def scrape_rss_source(config):
    last_scraped_headline = get_last_scraped_headline(config["memory_file"])
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
        'Accept': 'application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8'
    }
    
    scraped_text = ""
    first_headline_of_run = None
    
    print(f"\n🚀 Scouting RSS feed for {config['name']}...")
    
    try:
        response = requests.get(config["url"], headers=headers, timeout=20)
        response.raise_for_status()
        
        soup = BeautifulSoup(response.content, 'xml')
        items = soup.find_all(['item', 'entry'])
        
        if not items:
            print(f"   No items found in feed for {config['name']}.")
            return ""
            
        source_content = f"\n--- RAW DATA FROM: {config['name'].upper()} ---\n"
        articles_processed = 0
        
        for item in items:
            if articles_processed >= 20: 
                break
                
            title_elem = item.find('title')
            desc_elem = item.find(['description', 'content', 'summary'])
            
            if not title_elem: 
                continue
            
            headline_text = title_elem.get_text(strip=True)
            
            if last_scraped_headline and headline_text == last_scraped_headline:
                print(f"   🛑 Hit previously processed headline: '{headline_text}'. Stopping {config['name']}.")
                break
                
            if first_headline_of_run is None:
                first_headline_of_run = headline_text
            
            body_raw = desc_elem.get_text() if desc_elem else ""
            body_text = BeautifulSoup(body_raw, 'html.parser').get_text(separator=' ', strip=True)
            
            source_content += f"\n[ENTRY START]\nTitle: {headline_text}\nSummary: {body_text}\n[ENTRY END]\n"
            articles_processed += 1
            
        if articles_processed > 0:
            scraped_text = source_content
            
        time.sleep(1)
        
    except Exception as e:
        print(f"   Error fetching RSS for {config['name']}: {e}")

    if first_headline_of_run:
        save_last_headline(config["memory_file"], first_headline_of_run)
        
    return scraped_text

def is_retryable_gemini_error(exception):
    if isinstance(exception, ServerError):
        return True
    if isinstance(exception, ClientError) and exception.code == 429:
        print("⏳ Quota rate limit (429) hit. Backing off...", flush=True)
        return True
    return False

@retry(
    retry=is_retryable_gemini_error,
    wait=wait_exponential(multiplier=3, min=5, max=30),
    stop=stop_after_attempt(3)
)
def analyze_with_pro(combined_raw_news):
    if not combined_raw_news or len(combined_raw_news.strip()) < 50: 
        return None
        
    print("\n🧠 Piping payload to Gemini 2.5 Flash...")
    client = genai.Client(api_key=GEMINI_API_KEY_WEB)
    
    prompt = f"""
    You are an elite venture capital analyst running an automated deal flow desk.
    
    Raw Scraped Text Data:
    {combined_raw_news}
    
    Execution Protocol:
    1. FILTER: Extract only news relevant to startup funding rounds, M&A, and broader macroeconomic tech trends.
    2. DEDUPLICATE: Cross-reference entries across feeds. If multiple sources report the same deal, merge details and drop duplicates.
    3. MASTER TABLE: Format all funding rounds into a clean Markdown table with these columns:
       | Company | Nature of Business (Simple description) | Sector | Amount / Valuation | Lead Investors / Backers |
    4. THEMATIC SECTIONS: Group non-funding macro and policy shifts into bullet points under clear headers.
    5. STYLE: Dense, factual, executive-ready. No chatty intros.
    """
    
    response = client.models.generate_content(
        model='gemini-2.0-flash',
        contents=prompt,
        config=types.GenerateContentConfig(
            max_output_tokens=32768,
            temperature=0.2,
            thinking_config=types.ThinkingConfig(thinking_budget=0),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True)
        )
    )
    
    if not response.candidates:
        raise RuntimeError("Gemini returned no candidates.")
        
    candidate = response.candidates[0]
    finish_reason = getattr(candidate.finish_reason, "name", str(candidate.finish_reason))
    if finish_reason not in ("STOP", "FinishReason.STOP"):
        raise RuntimeError(f"Generation cut short: {finish_reason}")
        
    return response.text

def send_email_report(markdown_content):
    if not markdown_content: 
        return
    print("\n🎨 Beautifying and dispatching report...")
    
    html_body = markdown.markdown(markdown_content, extensions=['extra', 'nl2br', 'tables'])
    html_body = html_body.replace("<table>", '<div class="table-container"><table>').replace("</table>", "</table></div>")
    
    styled_html = f"""
    <html>
    <head>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
      body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif; line-height: 1.6; color: #333333; padding: 10px; max-width: 850px; margin: auto; background: #f4f6f8; }}
      .wrapper {{ background: #ffffff; padding: 25px; border-radius: 8px; box-shadow: 0 4px 12px rgba(0,0,0,0.05); border-top: 4px solid #34a853; }}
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
        <h1>🌐 Daily VC & Startup Intelligence Brief</h1>
        {html_body}
        <div class="footer">Automated Web Scout • Powered by Gemini 2.5 Flash</div>
      </div>
    </body>
    </html>
    """
    
    msg = MIMEMultipart('alternative')
    msg['From'] = EMAIL_ADDRESS
    msg['To'] = EMAIL_ADDRESS
    msg['Subject'] = "🚀 Daily Startup Funding Digest"
    msg.attach(MIMEText(markdown_content, 'plain'))
    msg.attach(MIMEText(styled_html, 'html'))
    
    try:
        server = smtplib.SMTP("smtp.gmail.com", 587)
        server.starttls()
        server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        server.sendmail(EMAIL_ADDRESS, EMAIL_ADDRESS, msg.as_string())
        server.close()
        print("Success! Web digest sent to your inbox.")
    except Exception as e:
        print(f"Failed to send email: {e}")

if __name__ == "__main__":
    if not EMAIL_ADDRESS or not EMAIL_PASSWORD or not GEMINI_API_KEY_WEB:
        print("Missing environment variables. Check your GitHub Secrets.")
        exit(1)
        
    master_payload = "".join([scrape_rss_source(c) for s, c in SOURCES.items()])
    
    if not master_payload.strip():
        print("No new content gathered from any feed. Exiting cleanly without error.")
        exit(0)
        
    report = analyze_with_pro(master_payload)
    
    if report:
        send_email_report(report)
    else:
        print("No actionable web news generated by Gemini in this cycle.")
