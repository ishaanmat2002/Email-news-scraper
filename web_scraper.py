import requests
from bs4 import BeautifulSoup
import google.generativeai as genai
import os
import time
from datetime import datetime, timedelta
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

# --- CONFIGURATION ---
DAYS_LIMIT = 3
MAX_ARTICLES_PER_SITE = 25
EMAIL_ADDRESS = os.environ.get("EMAIL_ADDRESS")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")

# The modular source dictionary. You can keep adding sources here forever.
SOURCES = {
    "ipo_platform": {
        "url_base": "https://www.ipoplatform.com/Funding-news?page=",
        "memory_file": "last_headline_ipo.txt",
        "name": "IPOPlatform"
    },
    "yourstory": {
        "url_base": "https://yourstory.com/category/news?page=",
        "memory_file": "last_headline_ys.txt",
        "name": "YourStory"
    },
    "entrackr": {
        "url_base": "https://entrackr.com/news/page/",
        "memory_file": "last_headline_entrackr.txt",
        "name": "Entrackr"
    }
}
def analyze_with_pro(combined_raw_news):
    if len(combined_raw_news.strip()) < 100:
        return None
        
    print("\n🧠 Piping payload to Gemini for deduplication and live web verification...")
    genai.configure(api_key=os.environ.get("GEMINI_API_KEY"))
    
    model = genai.GenerativeModel(
        model_name='gemini-2.5-pro',
        tools='google_search_retrieval' 
    )
    
    prompt = f"""
    You are an elite venture capital analyst running an automated deal flow desk.
    
    Raw Scraped Text Data (Last 3 Days):
    {combined_raw_news}
    
    Execution Protocol:
    1. FILTER: Extract only news relevant to Indian startup funding rounds, M&A, and broader macroeconomic themes.
    2. DEDUPLICATE: Cross-reference the entries. If multiple sources report the same deal, merge the details and drop duplicates.
    3. SUBSTANTIATE: Use your live Google Search tool to look up recent press releases to fill in missing critical details (specific round amount, lead venture firms, valuation).
    4. SUMMARIZE: Provide a 2-liner on the business model for each company.
    5. FORMAT: Output a clean, beautifully formatted Markdown Investment Brief. Group into 'Deals & Funding' and 'Macro & Markets'. Use bullet points for easy reading.
    """
    
    # RATE LIMIT PACING: Wait 30 seconds before sending to Pro model
    time.sleep(30)
    
    response = model.generate_content(prompt)
    return response.text
def get_last_scraped_headline(memory_file):
    if os.path.exists(memory_file):
        with open(memory_file, "r") as file:
            return file.read().strip()
    return None

def save_last_headline(memory_file, headline):
    with open(memory_file, "w") as file:
        file.write(headline.strip())

def parse_flexible_date(date_string):
    """Parses standard dates and relative times (e.g., '2 days ago', '5 hours ago')."""
    date_string = date_string.strip().lower()
    
    if any(x in date_string for x in ['hour', 'min', 'sec', 'now']):
        return datetime.now()
    if 'day' in date_string:
        match = re.search(r'\d+', date_string)
        if match:
            return datetime.now() - timedelta(days=int(match.group()))
            
    for fmt in ("%b %d, %Y", "%d %b %Y", "%Y-%m-%d", "%B %d, %Y"):
        try:
            return datetime.strptime(date_string, fmt)
        except ValueError:
            continue
    return None

def scrape_source(source_name, config):
    last_scraped_headline = get_last_scraped_headline(config["memory_file"])
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    }
    
    current_page = 1
    articles_processed = 0
    scraped_text = f"\n--- RAW DATA FROM: {config['name'].upper()} ---\n"
    first_headline_of_run = None
    cutoff_date = datetime.now() - timedelta(days=DAYS_LIMIT)
    
    print(f"\n🚀 Scouting {config['name']}...")
    
    while articles_processed < MAX_ARTICLES_PER_SITE:
        # Dynamic pagination handling based on URL structure
        url = f"{config['url_base']}{current_page}"
        if "entrackr" in config['url_base']:
            url = f"{config['url_base']}{current_page}/"
            
        try:
            response = requests.get(url, headers=headers, timeout=15)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, 'html.parser')
            
            # Fuzzy target mapping captures generic WordPress loops and custom React wrappers
            articles = soup.find_all(['div', 'article', 'li'], class_=lambda c: c and ('news' in c.lower() or 'post' in c.lower() or 'card' in c.lower() or 'item' in c.lower()))
            if not articles:
                articles = soup.find_all(['div', 'article'])
                
            valid_page_articles = 0
            
            for article in articles:
                if articles_processed >= MAX_ARTICLES_PER_SITE:
                    break # Strict enforcement of the 25 limit
                    
                headline_elem = article.find(['h2', 'h3', 'h4', 'a'], class_=lambda c: c and ('title' in c.lower() or 'heading' in c.lower()))
                if not headline_elem and article.name == 'a':
                    headline_elem = article
                if not headline_elem:
                    headline_elem = article.find(['h2', 'h3', 'a'])
                    
                if not headline_elem:
                    continue
                    
                headline_text = headline_elem.get_text(strip=True)
                if len(headline_text) < 10:
                    continue
                
                if last_scraped_headline and headline_text == last_scraped_headline:
                    print(f"   🛑 Hit previously processed headline: '{headline_text}'. Stopping {config['name']}.")
                    if first_headline_of_run:
                        save_last_headline(config["memory_file"], first_headline_of_run)
                    return scraped_text
                
                if first_headline_of_run is None:
                    first_headline_of_run = headline_text
                
                date_elem = article.find(['span', 'div', 'p', 'time'], class_=lambda c: c and ('date' in c.lower() or 'time' in c.lower() or 'published' in c.lower()))
                if date_elem:
                    date_text = date_elem.get_text(strip=True)
                    article_date = parse_flexible_date(date_text)
                    
                    if article_date and article_date < cutoff_date:
                        continue
                
                content_text = article.get_text(separator="\n", strip=True)
                scraped_text += f"\n[ENTRY START]\n{content_text}\n[ENTRY END]\n"
                articles_processed += 1
                valid_page_articles += 1
            
            if valid_page_articles == 0:
                print(f"   End of feed reached for {config['name']}.")
                break
                
            current_page += 1
            
        except Exception as e:
            print(f"   Error navigating {config['name']} page {current_page}: {e}")
            break

    print(f"   ✅ Finished processing {articles_processed} articles from {config['name']}.")
    
    if first_headline_of_run:
        save_last_headline(config["memory_file"], first_headline_of_run)
        
    return scraped_text


        
    print("\n🧠 Piping payload to Gemini for deduplication and live web verification...")
    genai.configure(api_key=os.environ.get("GEMINI_API_KEY"))
    
    model = genai.GenerativeModel(
        model_name='gemini-2.5-pro',
        tools='google_search_retrieval' 
    )
    
    prompt = f"""
    You are an elite venture capital analyst running an automated deal flow desk.
    
    Raw Scraped Text Data (Last 3 Days):
    {combined_raw_news}
    
    Execution Protocol:
    1. FILTER: Extract only news relevant to Indian startup funding rounds, M&A, and broader macroeconomic themes.
    2. DEDUPLICATE: Cross-reference the entries. If multiple sources report the same deal, merge the details and drop duplicates.
    3. SUBSTANTIATE: Use your live Google Search tool to look up recent press releases to fill in missing critical details (specific round amount, lead venture firms, valuation).
    4. FORMAT: Output a clean, beautifully formatted Markdown Investment Brief. Group into 'Deals & Funding' and 'Macro & Markets'. Use bullet points for easy reading.
    """
    
    response = model.generate_content(prompt)
    return response.text

def send_email_report(markdown_content):
    if not markdown_content:
        print("No content to email.")
        return
        
    print("Preparing to dispatch email...")
    
    html_content = markdown_content.replace('\n', '<br>').replace('##', '<h2>').replace('#', '<h1>').replace('**', '<b>')
    
    msg = MIMEMultipart('alternative')
    msg['From'] = EMAIL_ADDRESS
    msg['To'] = EMAIL_ADDRESS
    msg['Subject'] = "🌐 Tri-Weekly Web Deal Flow Intelligence"
    
    msg.attach(MIMEText(markdown_content, 'plain', 'utf-8'))
    msg.attach(MIMEText(html_content, 'html', 'utf-8'))

    try:
        server = smtplib.SMTP("smtp.gmail.com", 587)
        server.starttls()
        server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        server.sendmail(EMAIL_ADDRESS, EMAIL_ADDRESS, msg.as_string())
        server.close()
        print("Success! Web digest sent to inbox.")
    except Exception as e:
        print(f"Failed to send email digest: {e}")

if __name__ == "__main__":
    if not EMAIL_ADDRESS or not EMAIL_PASSWORD or not os.environ.get("GEMINI_API_KEY"):
        print("Missing required environment variables (Email or Gemini).")
        exit(1)
        
    master_payload = ""
    for source, config in SOURCES.items():
        master_payload += scrape_source(source, config)
        
    report = analyze_with_pro(master_payload)
    
    if report:
        print("\n" + "="*60)
        print("🚀 DEAL BRIEFING READY")
        print("="*60 + "\n")
        send_email_report(report)
    else:
        print("No actionable web news found in the 3-day window.")
