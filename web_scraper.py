import requests
import markdown
from bs4 import BeautifulSoup
from google import genai
import os
import time
from datetime import datetime, timedelta
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from google.genai.errors import ServerError

# --- CONFIGURATION ---
DAYS_LIMIT = 3
MAX_ARTICLES_PER_SITE = 25
EMAIL_ADDRESS = os.environ.get("EMAIL_ADDRESS")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")

# Source references including new ecosystem targets
SOURCES = {
    "ipo_platform": {
        "memory_file": "last_headline_ipo.txt",
        "name": "IPOPlatform"
    },
    "yourstory": {
        "memory_file": "last_headline_ys.txt",
        "name": "YourStory"
    },
    "entrackr": {
        "memory_file": "last_headline_entrackr.txt",
        "name": "Entrackr"
    },
    "inc42": {
        "memory_file": "last_headline_inc42.txt",
        "name": "Inc42"
    },
    "indianweb2": {
        "memory_file": "last_headline_iweb2.txt",
        "name": "IndianWeb2"
    }
}


def get_last_scraped_headline(memory_file):
    if os.path.exists(memory_file):
        with open(memory_file, "r") as file:
            return file.read().strip()
    return None

def save_last_headline(memory_file, headline):
    with open(memory_file, "w") as file:
        file.write(headline.strip())

def parse_flexible_date(date_string):
    date_string = date_string.strip().lower()
    if any(x in date_string for x in ['hour', 'min', 'sec', 'now']):
        return datetime.now()
    if 'day' in date_string:
        match = re.search(r'\d+', date_string)
        if match:
            return datetime.now() - timedelta(days=int(match.group()))
    for fmt in ("%b %d, %Y", "%d %b %Y", "%Y-%m-%d", "%B %d, %Y"):
        try: return datetime.strptime(date_string, fmt)
        except ValueError: continue
    return None

def scrape_source(source_name, config):
    last_scraped_headline = get_last_scraped_headline(config["memory_file"])
    
    # Advanced Headers to bypass 403 Forbidden on heavily protected sites
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.5'
    }
    
    current_page = 1
    articles_processed = 0
    scraped_text = f"\n--- RAW DATA FROM: {config['name'].upper()} ---\n"
    first_headline_of_run = None
    
    print(f"\n🚀 Scouting {config['name']}...")
    
    while articles_processed < MAX_ARTICLES_PER_SITE:
        
        # 1. THE INFINITE SCROLL BYPASS
        if source_name in ["inc42", "indianweb2"]:
            if current_page == 1:
                if source_name == "inc42":
                    url = "https://inc42.com/buzz/"
                else:
                    url = "https://www.indianweb2.com/search/label/startups"
            else:
                break # Stop trying to paginate infinite scroll sites

        # 2. STANDARD PAGINATION RULES
        elif current_page == 1:
            if source_name == "ipo_platform":
                url = "https://www.ipoplatform.com/Funding-news"
            elif source_name == "yourstory":
                url = "https://yourstory.com/category/news"
            elif source_name == "entrackr":
                url = "https://entrackr.com/news"
        else:
            if source_name == "ipo_platform":
                url = f"https://www.ipoplatform.com/Funding-news?page={current_page}"
            elif source_name == "yourstory":
                url = f"https://yourstory.com/category/news?page={current_page}"
            elif source_name == "entrackr":
                url = f"https://entrackr.com/news/page/{current_page}/"
            
        try:
            response = requests.get(url, headers=headers, timeout=15)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, 'html.parser')
            
            articles = soup.find_all(['div', 'article', 'li'], class_=lambda c: c and any(x in c.lower() for x in ['news', 'post', 'card', 'item']))
            if not articles: break
                
            valid_page_articles = 0
            for article in articles:
                if articles_processed >= MAX_ARTICLES_PER_SITE: break
                
                headline_elem = article.find(['h2', 'h3', 'a'], class_=lambda c: c and ('title' in c.lower() or 'heading' in c.lower()))
                if not headline_elem: continue
                
                headline_text = headline_elem.get_text(strip=True)
                if last_scraped_headline and headline_text == last_scraped_headline:
                    print(f"   🛑 Hit previously processed headline: '{headline_text}'. Stopping {config['name']}.")
                    if first_headline_of_run:
                        save_last_headline(config["memory_file"], first_headline_of_run)
                    return scraped_text
                    
                if first_headline_of_run is None:
                    first_headline_of_run = headline_text
                
                scraped_text += f"\n[ENTRY START]\n{headline_text}\n{article.get_text(separator=' ', strip=True)}\n[ENTRY END]\n"
                articles_processed += 1
                valid_page_articles += 1
            
            if valid_page_articles == 0: break
            current_page += 1
            
        except Exception as e:
            print(f"   Error navigating {config['name']} page {current_page}: {e}")
            break

    if first_headline_of_run:
        save_last_headline(config["memory_file"], first_headline_of_run)
        
    return scraped_text
@retry(
    retry=retry_if_exception_type(ServerError),
    # min=4 seconds, max=60 seconds, with random variation (jitter)
    wait=wait_exponential(multiplier=2, min=4, max=60),
    stop=stop_after_attempt(7)
)
def analyze_with_pro(combined_raw_news):
    if len(combined_raw_news.strip()) < 100: return None
        
    print("\n🧠 Piping payload to Gemini (Optimized Text Engine)...")
    
    # Text-Only Client Setup (Bypasses Free Tier Quota Limits)
    client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY_WEB"))
    
    prompt = f"""
    You are an elite venture capital analyst running an automated deal flow desk.
    
    Raw Scraped Text Data:
    {combined_raw_news}
    
    Execution Protocol:
    1. FILTER: Extract only news relevant to Indian startup funding rounds, M&A, and broader macroeconomic themes.
    2. DEDUPLICATE: Cross-reference the entries. If multiple sources report the same deal, merge the details and drop duplicates.
    3. EXTRACT: Rely strictly on the provided text to identify funding amounts, lead investors, and valuations. Do not hallucinate data.
    4. SUMMARIZE: Provide a 2-liner on the business model for each company.
    5. FORMAT: Output a clean, beautifully formatted Mutually Exclusive, Collectively Exhaustive (MECE) Markdown Investment Brief. Group into 'Deals & Funding' and 'Macro & Markets'. Use bullet points for high-density reading.
    """
    
    # Standard text-only generation
    response = client.models.generate_content(
        model='gemini-3.5-flash',
        contents=prompt
    )
    
    return response.text


def send_email_report(markdown_content):
    if not markdown_content: return
    print("\n🎨 Beautifying and dispatching report...")
    
    # Convert Markdown to HTML with a clean structure
    html_body = markdown.markdown(markdown_content, extensions=['extra', 'nl2br'])
    
    # Wrap in a clean, professional CSS container
    styled_html = f"""
    <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: auto; padding: 20px;">
            <div style="background: #f4f4f4; padding: 15px; border-radius: 8px; border-left: 5px solid #0056b3;">
                <h1 style="color: #0056b3; margin-top: 0;">🌐 Daily VC Intelligence</h1>
            </div>
            <div style="margin-top: 20px;">
                {html_body}
            </div>
            <footer style="margin-top: 40px; font-size: 0.8em; color: #888; text-align: center;">
                Automated Deal Flow • Your Personal VC Desk
            </footer>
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
        print("Success! Expanded Web digest sent to your inbox.")
    except Exception as e:
        print(f"Failed to send email: {e}")

if __name__ == "__main__":
    if not EMAIL_ADDRESS or not EMAIL_PASSWORD or not os.environ.get("GEMINI_API_KEY_WEB"):
        print("Missing environment variables. Check your GitHub Secrets.")
        exit(1)
        
    master_payload = "".join([scrape_source(s, c) for s, c in SOURCES.items()])
    report = analyze_with_pro(master_payload)
    
    if report:
        send_email_report(report)
    else:
        print("No actionable web news found in this cycle.")
