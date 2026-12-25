"""Follow the stories inside newsletters and pull in the full articles.

For each story link a newsletter contains:
  1. open the link (tracking redirects included) and extract the article text;
  2. if that is paywalled, broken or too thin, search Google News for the headline
     and read another outlet's coverage;
  3. whatever is still unresolved goes to one Gemini call with Google Search.
Every step degrades gracefully: a story that cannot be enriched keeps the
newsletter's own text.
"""
import re
import time
from urllib.parse import quote_plus, unquote, urlparse

import requests
from bs4 import BeautifulSoup

try:
    import trafilatura
except ImportError:  # extraction falls back to visible page text
    trafilatura = None

MAX_LINKS_PER_NEWSLETTER = 6
MAX_STORIES_PER_RUN = 40
ENRICH_TIME_BUDGET_S = 420      # leave room for Gemini inside the job timeout
PAGE_TIMEOUT_MS = 15_000
MIN_ARTICLE_CHARS = 600
ARTICLE_CHARS_KEPT = 3500

# Never follow these: clicking an unsubscribe or account link has side effects.
UNSAFE_LINK_TEXT = re.compile(
    r"unsubscri|\bopt[ -]?out\b|manage (your )?(email |newsletter )?(preferences|subscriptions?)|"
    r"update (your )?preferences|email preferences|view (this )?(email )?in (your )?browser|"
    r"\bread online\b|\bview online\b|privacy policy|terms of (use|service)|advertise (with|here)|"
    r"\bsponsored\b|refer a friend|referral (link|program)|share this|forward (this|to a friend)|"
    r"download (the|our) app|\bsign ?in\b|\blog ?in\b|my account|upgrade (to|your)|"
    r"\bsubscribe (now|here|for free|today)\b|^subscribe\b|\bsubscribe[.!]?$|"
    r"become a (paid )?(member|subscriber)|follow us|delivered (straight )?to your inbox",
    re.I,
)
UNSAFE_URL = re.compile(
    r"unsub|optout|opt-out|/preferences|email-preferences|/manage(?:[/?]|$|[-_](?:subscription|preferences))|"
    r"/account(?:[/?]|$)|/login|/signin|/sign-in|/subscribe(?:[/?]|$)|mailto:|tel:|"
    r"list-manage\.com/(unsubscribe|profile)|/share(?:[/?]|$)|/referral|"
    r"facebook\.com|twitter\.com|//x\.com/|linkedin\.com/(share|in/|company/)|"
    r"instagram\.com|youtube\.com|whatsapp|//t\.me/|apps\.apple\.com|play\.google\.com",
    re.I,
)
PAYWALL_MARKERS = re.compile(
    r"subscribe to (continue|read)|to continue reading|this (article|story) is for (subscribers|members)|"
    r"already a (subscriber|member)\? (sign|log) in|unlock (this|the full) (story|article)|"
    r"become a (member|subscriber) to read",
    re.I,
)
OVERLAY_SELECTORS = ["button:has-text('Skip')", "div.skip-ad", ".ad-close", "#dismiss-button",
                     "button:has-text('Accept')", "button:has-text('Close')"]
READ_MORE_SELECTORS = ["text=Read More", "text=READ MORE", ".read-more-btn", "a:has-text('Full Story')"]
FEED_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"}


def _clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


def _headline_of(anchor):
    """A link's headline: its text, or for a whole story 'card' (title + blurb), the title part."""
    text = _clean(anchor.get_text(" "))
    if len(text) <= 120:
        return text
    for child in anchor.find_all(["h1", "h2", "h3", "h4", "strong", "b", "div", "span", "p"]):
        candidate = _clean(child.get_text(" "))
        if 25 <= len(candidate) <= 160 and candidate != text:
            return candidate
    image = anchor.find("img", alt=True)
    if image and 25 <= len(_clean(image["alt"])) <= 220:
        return _clean(image["alt"])
    return text[:160].rsplit(" ", 1)[0]


STOPWORDS = set("the a an and or of to in on for with from by at as is are was be its it this that "
                "how why what who will can into over after amid new says said".split())


def _keywords(text):
    return {w for w in re.findall(r"[a-z0-9$₹€£.]+", text.lower()) if len(w) > 2 and w not in STOPWORDS}


def titles_match(headline, candidate_title, threshold=0.34, min_shared=3):
    """True when a search result's title shares enough of the headline's key words.

    Outlets reword headlines, so this asks for ~a third of the key words (and at least 3),
    which keeps 'GIC backs Monzo in $500M round at $9.4B valuation' and drops unrelated pages.
    """
    wanted = _keywords(headline)
    shared = wanted & _keywords(candidate_title)
    return bool(wanted) and len(shared) >= min(min_shared, len(wanted)) and len(shared) / len(wanted) >= threshold


def _is_sentence_fragment(anchor, text):
    """A link inside running prose ('...teams up with former Z47 MD...') is not a story headline."""
    if text[:1].islower() or len(text.split()) < 4:
        return True
    block = anchor.find_parent(["p", "li", "td", "div"])
    if block is not None:
        block_text = _clean(block.get_text(" "))
        if len(block_text) > 200 and len(text) < 0.5 * len(block_text):
            return True
    return False


def extract_story_links(soup, unsubscribe_urls=()):
    """Return [(headline, url)] for the links in a newsletter that look like stories."""
    blocked = {u.strip("<> ") for u in unsubscribe_urls}
    stories, seen = [], set()
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        full_text = _clean(anchor.get_text(" "))
        text = _headline_of(anchor)
        if not href.startswith("http") or href in blocked:
            continue
        if len(text) < 25:     # headlines, not "Read more" or "click here"
            continue
        if len(full_text) <= 120 and _is_sentence_fragment(anchor, text):
            continue
        if (UNSAFE_LINK_TEXT.search(full_text) or UNSAFE_URL.search(href)
                or UNSAFE_URL.search(requests.utils.unquote(href))):
            continue
        real_url = unwrap_tracking_url(href)
        if UNSAFE_URL.search(real_url):
            continue
        key = text.lower()
        if key in seen or real_url in seen:
            continue
        seen.update({key, real_url})
        stories.append((text, real_url))
        if len(stories) >= MAX_LINKS_PER_NEWSLETTER:
            break
    return stories


def _good_article(text):
    return bool(text) and len(text) >= MIN_ARTICLE_CHARS and not PAYWALL_MARKERS.search(text[:4000])


def _is_homepage(url):
    """True for a bare domain / homepage URL with no article path or query."""
    parsed = urlparse(url or "")
    return not parsed.path.strip("/") and not parsed.query


def preserve_specific_url(original_url, final_url):
    """Keep the specific article URL; never downgrade it to a homepage.

    Publishers often redirect a headless/paywalled request from the article
    to their homepage. The browser's final URL is then just the domain, and
    using it as the story's source made digest links open the website
    instead of the article. Only accept the final URL when it is itself a
    specific page (e.g. a tracking link resolving to the article), or when
    the original was already only a homepage.
    """
    if not final_url:
        return original_url
    if _is_homepage(final_url) and not _is_homepage(original_url):
        return original_url
    return final_url


class ArticleFetcher:
    """One headless browser reused for every link in the run."""

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._context = self._browser.new_context(user_agent=FEED_HEADERS["User-Agent"])
        self._context.route("**/*", lambda route: route.abort()
                            if route.request.resource_type in ("image", "font", "media", "stylesheet")
                            else route.continue_())
        return self

    def __exit__(self, *exc):
        for closer in (self._context.close, self._browser.close, self._pw.stop):
            try:
                closer()
            except Exception:
                pass

    def fetch(self, url):
        """Return (final_url, article_text); text is '' when nothing usable was found."""
        page = self._context.new_page()
        try:
            page.goto(url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
            if "news.google.com" in page.url:  # Google News hands off to the publisher via JS
                try:
                    page.wait_for_url(lambda u: "news.google.com" not in u, timeout=10_000)
                    page.wait_for_load_state("domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                except Exception:
                    return page.url, ""
            final_url = page.url
            if UNSAFE_URL.search(final_url):
                return final_url, ""
            for selectors in (OVERLAY_SELECTORS, READ_MORE_SELECTORS):
                for selector in selectors:
                    try:
                        loc = page.locator(selector).first
                        if loc.is_visible(timeout=500):
                            loc.click(timeout=1500)
                            page.wait_for_timeout(400)
                            break
                    except Exception:
                        continue
            html = page.content()
            text = trafilatura.extract(html, include_comments=False, include_tables=True) if trafilatura else None
            if not text:
                for selector in ("article", "main", "body"):
                    try:
                        text = page.locator(selector).first.inner_text(timeout=2000)
                        if text and len(text) > MIN_ARTICLE_CHARS:
                            break
                    except Exception:
                        continue
            return final_url, _clean(text)
        except Exception as error:
            print(f"      ⚠️ Could not open {url[:90]}: {error.__class__.__name__}", flush=True)
            return url, ""
        finally:
            page.close()


_search_state = {"failures": 0}


def unwrap_tracking_url(url):
    """Pull the real destination out of click-tracking links like awstrack's /L0/https:%2F%2F..."""
    match = re.search(r"/(https?:(?:%2F%2F|//)[^/]+(?:%2F[^/]*)*)", url, re.I)
    if match and "%2F" in match.group(1):
        return unquote(match.group(1))
    for key in ("url", "u", "redirect", "target"):
        found = re.search(rf"[?&]{key}=(https?%3A%2F%2F[^&]+)", url, re.I)
        if found:
            return unquote(found.group(1))
    return url


def google_news_search(headline, limit=3):
    """Search Google News's public RSS for a headline; return [(title, link, outlet)]."""
    if _search_state["failures"] >= 3:   # rate-limited: stop asking for the rest of the run
        return []
    words = re.sub(r"[^\w\s$₹€£%.-]", " ", headline).split()[:14]
    url = ("https://news.google.com/rss/search?q=" + quote_plus(" ".join(words) + " when:30d")
           + "&hl=en-IN&gl=IN&ceid=IN:en")
    response = None
    for attempt in range(2):
        try:
            time.sleep(1.5)  # stay polite between searches
            response = requests.get(url, headers=FEED_HEADERS, timeout=15)
            if response.status_code == 429 and attempt == 0:
                time.sleep(20)
                continue
            response.raise_for_status()
            _search_state["failures"] = 0
            break
        except Exception as error:
            response = None
            print(f"      ⚠️ Google News search failed: {error}", flush=True)
            break
    if response is None:
        _search_state["failures"] += 1
        if _search_state["failures"] == 3:
            print("      ⚠️ Google News keeps refusing; skipping search for the rest of this run.", flush=True)
        return []
    results = []
    for item in BeautifulSoup(response.content, "xml").find_all("item")[:limit]:
        source = item.find("source")
        results.append((_clean(item.title.get_text()) if item.title else "",
                        item.link.get_text(strip=True) if item.link else "",
                        source.get_text(strip=True) if source else ""))
    return [r for r in results if r[1]]


def gemini_web_search(api_key, stories):
    """One grounded Gemini call that fills in the stories nothing else could resolve."""
    if not stories:
        return ""
    from gemini_utils import generate_report
    from google.genai import types
    listing = "\n".join(f"{i}. {s['headline']} (from the {s['newsletter']} newsletter)"
                        for i, s in enumerate(stories, 1))
    prompt = f"""Search the web for each news story below. For each, report in 2-4 factual lines:
what happened, the companies and people involved, amounts/valuations, investors or acquirers,
and the date. Name the outlet you relied on. If you cannot verify a story, say "not found".

{listing}"""
    try:
        # Search grounding has its own, smaller quota: one quick try, no long retry chain.
        return generate_report(api_key, prompt, max_output_tokens=8192,
                               tools=[types.Tool(google_search=types.GoogleSearch())],
                               attempts_per_model=1, fallback_on_rate_limit=False)
    except Exception as error:
        print(f"   ⚠️ Gemini web search unavailable ({error.__class__.__name__}); "
              "keeping newsletter text for those stories.", flush=True)
        return ""


def enrich_newsletters(newsletters, gemini_api_key=None):
    """Fill each newsletter's stories with article text. Mutates and returns the list.

    newsletters: [{"name", "subject", "body", "stories": [{"headline", "url"}]}]
    Each story gains "source_url", "outlet", "article" and "method" (link / search / unresolved).
    """
    all_stories = [s for n in newsletters for s in n["stories"]]
    for story in all_stories:
        story.update(source_url=story["url"], outlet="", article="", method="unresolved")
    if not all_stories:
        return newsletters

    started = time.monotonic()
    budget_hit = False
    try:
        fetcher_cm = ArticleFetcher()
        fetcher = fetcher_cm.__enter__()
    except Exception as error:
        print(f"   ⚠️ Browser unavailable ({error}); skipping link following.", flush=True)
        fetcher_cm = fetcher = None

    try:
        for index, story in enumerate(all_stories[:MAX_STORIES_PER_RUN], 1):
            if time.monotonic() - started > ENRICH_TIME_BUDGET_S:
                budget_hit = True
                break
            print(f"   🔗 [{index}/{min(len(all_stories), MAX_STORIES_PER_RUN)}] {story['headline'][:80]}", flush=True)
            if fetcher:
                final_url, text = fetcher.fetch(story["url"])
                # A homepage redirect must not replace the article URL.
                final_url = preserve_specific_url(story["url"], final_url)
                if _good_article(text):
                    story.update(source_url=final_url, outlet=urlparse(final_url).netloc,
                                 article=text[:ARTICLE_CHARS_KEPT], method="link")
                    continue
                story["source_url"] = final_url
            for title, link, outlet in google_news_search(story["headline"]):
                if not fetcher:
                    break
                if not titles_match(story["headline"], title) or "linkedin" in outlet.lower():
                    continue  # unrelated result: better unresolved than wrong
                final_url, text = fetcher.fetch(link)
                if _good_article(text):
                    # Keep the specific article, not a homepage redirect;
                    # fall back to the newsletter's own article URL.
                    final_url = preserve_specific_url(story["url"], final_url)
                    print(f"      🔎 Found via search: {outlet}", flush=True)
                    story.update(source_url=final_url, outlet=outlet,
                                 article=text[:ARTICLE_CHARS_KEPT], method="search")
                    break
    finally:
        if fetcher_cm:
            fetcher_cm.__exit__(None, None, None)

    if budget_hit:
        print("   ⏱️ Enrichment time budget reached; remaining stories keep newsletter text.", flush=True)

    unresolved = [s for n in newsletters for s in n["stories"] if s["method"] == "unresolved"]
    for n in newsletters:
        for s in n["stories"]:
            s.setdefault("newsletter", n["name"])
    if unresolved and gemini_api_key:
        print(f"   🌍 Asking Gemini + Google Search about {len(unresolved)} unresolved stor(ies)...", flush=True)
        findings = gemini_web_search(gemini_api_key, unresolved[:25])
        if findings:
            newsletters.append({"name": "Web search findings", "subject": "Gemini + Google Search",
                                "body": findings, "stories": []})

    counts = {m: sum(1 for s in all_stories if s["method"] == m) for m in ("link", "search", "unresolved")}
    print(f"   📊 Stories: {counts['link']} read from link, {counts['search']} via search, "
          f"{counts['unresolved']} unresolved.", flush=True)
    return newsletters


def render_payload(newsletters):
    """Turn enriched newsletters into the text block handed to the report prompt."""
    parts = []
    for n in newsletters:
        parts.append(f"\n\n=== NEWSLETTER: {n['name']} — {n['subject']} ===\n{n['body'][:4000]}\n")
        for s in n["stories"]:
            parts.append(f"\n[STORY] {s['headline']}\nSOURCE: {s.get('source_url') or s['url']}\n")
            if s.get("article"):
                via = "linked article" if s["method"] == "link" else f"other coverage ({s['outlet']})"
                parts.append(f"FULL TEXT ({via}):\n{s['article']}\n")
    return "".join(parts)
