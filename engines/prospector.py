import re
import json
import requests
from urllib.parse import urlparse, urljoin
from concurrent.futures import ThreadPoolExecutor, as_completed
from bs4 import BeautifulSoup
from models import db, Prospect, Settings, Campaign
from events import log_event
from engines.api_pool import execute_with_gemini_fallback, execute_serper_fallback, execute_serper_maps_fallback

# Known directory / aggregator / listicle domains — skip before wasting Playwright time
DIRECTORY_BLOCKLIST = {
    'yelp.com', 'yellowpages.com', 'bbb.org', 'manta.com', 'angi.com',
    'angieslist.com', 'thumbtack.com', 'homeadvisor.com', 'bark.com',
    'expertise.com', 'trustanalytica.com', 'clutch.co', 'g2.com',
    'capterra.com', 'trustpilot.com', 'glassdoor.com', 'indeed.com',
    'facebook.com', 'instagram.com', 'twitter.com', 'x.com',
    'tiktok.com', 'pinterest.com', 'reddit.com', 'quora.com',
    'wikipedia.org', 'youtube.com', 'linkedin.com',
    'localexpertfinder.com', 'expertise.com', 'find-ede.com',
    'mapquest.com', 'superpages.com', 'hotfrog.com', 'chamberofcommerce.com',
    'nextdoor.com', 'foursquare.com', 'tripadvisor.com',
    'buildzoom.com', 'porch.com', 'houzz.com', 'networx.com',
    'toptenreviews.com', 'consumersadvocate.org', 'consumeraffairs.com',
}

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

EMAIL_REGEX = r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'

# Emails from these domains are almost always useless (noreply, support tickets etc.)
JUNK_EMAIL_DOMAINS = {'sentry.io', 'example.com', 'yourdomain.com', 'domain.com', 'email.com'}



def _log(msg, status="INFO"):
    log_event(msg, module="PROSPECTOR", status=status)

def extract_emails_from_html(html):
    """Extract valid-looking emails from raw HTML."""
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup(["script", "style"]):
        tag.extract()
    text = soup.get_text(separator=' ')
    raw_emails = set(re.findall(EMAIL_REGEX, text))
    valid = []
    for email in raw_emails:
        lower = email.lower()
        if lower.endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg')):
            continue
        if len(email) > 50:
            continue
        domain = lower.split('@')[-1]
        if domain in JUNK_EMAIL_DOMAINS:
            continue
        valid.append(email)
    return valid


def find_contact_links(html, base_url):
    """Find /contact, /about, /team sub-page URLs on a site."""
    soup = BeautifulSoup(html, 'html.parser')
    contact_keywords = ['contact', 'about', 'team', 'reach', 'connect', 'get-in-touch', 'career', 'careers']
    found = []
    for a in soup.find_all('a', href=True):
        href = a['href'].lower()
        text = a.get_text(strip=True).lower()
        if any(kw in href or kw in text for kw in contact_keywords):
            full_url = urljoin(base_url, a['href'])
            # Only follow same-domain links
            if urlparse(full_url).netloc == urlparse(base_url).netloc:
                if full_url not in found:
                    found.append(full_url)
    return found[:3]  # Limit to 3 sub-pages per site


def scrape_site_for_email(website_url):
    """
    Smart email scraper using requests (thread-safe):
    1. Scrape homepage for content + emails.
    2. Follow /contact, /about, /team links for better emails.
    3. Prioritize non-generic emails found on sub-pages.
    Returns (contact_email, scraped_content)
    """
    contact_email = None
    scraped_content = None
    homepage_emails = []
    subpage_emails = []

    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

    try:
        response = requests.get(website_url, headers=headers, timeout=10)
        if response.status_code == 200:
            html_content = response.text
            soup = BeautifulSoup(html_content, 'html.parser')
            for element in soup(["script", "style"]):
                element.extract()
            scraped_content = soup.get_text(separator=' ', strip=True)[:5000]
            homepage_emails = extract_emails_from_html(html_content)

            # --- Contact Page Crawler ---
            contact_links = find_contact_links(html_content, website_url)
            for link in contact_links:
                try:
                    sub_response = requests.get(link, headers=headers, timeout=10)
                    if sub_response.status_code == 200:
                        sub_html = sub_response.text
                        sub_emails = extract_emails_from_html(sub_html)
                        for e in sub_emails:
                            prefix = e.split('@')[0].lower()
                            if not any(w in prefix for w in ['noreply', 'no-reply', 'support']):
                                subpage_emails.append(e)
                        if subpage_emails:
                            _log(f"  Contact Crawler: Found {len(subpage_emails)} email(s) on {link}")
                            break
                except Exception:
                    continue
    except Exception as e:
        _log(f"  Requests navigation error for {website_url}: {e}")

    # Prefer sub-page emails (more likely founder/direct contact) over homepage
    if subpage_emails:
        contact_email = subpage_emails[0]
    elif homepage_emails:
        contact_email = homepage_emails[0]

    return contact_email, scraped_content


# Title signals that indicate a directory / listicle — skip before scraping
DIRECTORY_TITLE_SIGNALS = [
    'top 10', 'top 5', 'top 15', 'top 20', 'best companies',
    'compare quotes', 'compare prices', 'directory', 'reviews for',
    'ratings for', 'find a ', 'find the best', 'contractors near',
    'companies near me', 'services near me',
]


def generate_keyword_variations(base_keyword):
    """Generate 5 variations of a search query using Gemini to find more prospects."""
    settings = Settings.query.first()
    product_context = ""
    if settings:
        product_context = f"\nContext: We sell '{settings.product_name}' - {settings.product_description}\nMake sure variations target prospects who would buy this."
    db.session.commit() # Release read lock

    prompt = f"""
You are an expert SEO and Lead Generation strategist.
Expand this search query into 5 slightly different variations: "{base_keyword}"
{product_context}

Rules:
- Each variation should target the SAME type of business in the SAME location.
- Vary the phrasing naturally (e.g., "installer" vs "contractor" vs "company" vs "service").
- Keep location specifics intact.
- Return ONLY a JSON array of 5 strings, nothing else.

Example for "solar panel installation companies in San Diego CA":
["solar installer near San Diego CA", "residential solar company San Diego", "solar energy contractor San Diego CA", "commercial solar panel San Diego", "solar installation service San Diego California"]
"""
    try:
        response = execute_with_gemini_fallback(prompt)
        cleaned_json = response
        if '```json' in cleaned_json:
            cleaned_json = cleaned_json.split('```json')[1].split('```')[0].strip()
        elif '```' in cleaned_json:
            cleaned_json = cleaned_json.split('```')[1].strip()
        variations = json.loads(cleaned_json)
        if isinstance(variations, list) and len(variations) > 0:
            _log(f"Generated {len(variations)} keyword variations")
            return variations
    except Exception as e:
        _log(f"Failed to generate keyword variations: {e}")

    # Fallback: just return the base keyword
    return [base_keyword]


def _deduplicate_and_filter(website_url, business_name):
    """Check if a result should be skipped (blocklist, duplicate, directory title). Returns (domain, skip_reason) or (domain, None)."""
    if not website_url:
        return None, "no_url"

    domain = urlparse(website_url).netloc
    if domain.startswith('www.'):
        domain = domain[4:]

    # Directory Blocklist
    if any(domain.endswith(blocked) for blocked in DIRECTORY_BLOCKLIST):
        _log(f"Blocklist skipped: {domain} (known directory/aggregator)")
        return domain, "blocklist"

    # Title-based pre-filter
    if business_name:
        title_lower = business_name.lower()
        if any(signal in title_lower for signal in DIRECTORY_TITLE_SIGNALS):
            _log(f"Title filter skipped: '{business_name}' (directory/listicle signal)")
            return domain, "title_filter"

    # Domain deduplication (cross-campaign)
    existing = Prospect.query.filter(Prospect.website_url.contains(domain)).first()
    if existing:
        _log(f"Suppressed duplicate domain: {domain}")
        return domain, "duplicate"

    return domain, None


def run_prospector_mock():
    """Main Prospector Engine using Serper.dev + Smart Email Discovery + Google Maps."""
    settings = Settings.query.first()
    from engines.api_pool import get_serper_keys, execute_serper_fallback, execute_serper_maps_fallback
    available_keys = get_serper_keys()
    if not available_keys:
        _log("Missing Serper API key. Please configure in Settings or .env.")
        return 0

    active_campaigns = Campaign.query.filter_by(status='ACTIVE').all()
    if not active_campaigns:
        _log("No active campaigns to prospect for.")
        return 0

    total_prospects_created = 0
    priority_label = (settings.outreach_priority if (settings and settings.outreach_priority) else ('form_only' if (settings and settings.form_only_mode) else 'email_first')).upper()
    _log(f"Prospector starting. Outreach search priority: {priority_label}")

    if True: # Retained for indentation

        for campaign in active_campaigns:

            # ── Step 1: Ensure keyword variations exist ──
            if not campaign.keyword_variations:
                variations = generate_keyword_variations(campaign.target_keywords)
                # Prepend the original keyword as variation 0
                all_variations = [campaign.target_keywords] + [v for v in variations if v != campaign.target_keywords]
                campaign.keyword_variations = json.dumps(all_variations)
                campaign.current_variation_index = 0
                db.session.commit()

            variations = json.loads(campaign.keyword_variations)
            var_index = campaign.current_variation_index or 0

            if var_index >= len(variations):
                _log(f"Campaign '{campaign.name}' has exhausted all {len(variations)} keyword variations.")
                continue

            keyword = variations[var_index]
            _log(f"Campaign '{campaign.name}' — Variation {var_index + 1}/{len(variations)}: \"{keyword}\"")

            # ══════════════════════════════════════════════════
            # PART A: Google Search (Organic Results)
            # ══════════════════════════════════════════════════
            organic_results = []
            search_succeeded = False
            if campaign.data_source in ['BOTH', 'SEARCH']:
                search_payload = json.dumps({
                    "q": keyword,
                    "page": campaign.last_search_page,
                    "num": 10,
                    "gl": settings.target_country if settings and settings.target_country else "us"
                })

                try:
                    data = execute_serper_fallback(search_payload)
                    if isinstance(data, dict):
                        organic_results = data.get("organic", [])
                        search_succeeded = True
                    if not data:
                        _log("⚠ Serper Search returned no data (API keys may be out of credits).", status="WARNING")
                except Exception as e:
                    _log(f"Serper Search Error for '{campaign.name}': {e}", status="WARNING")

            # Pre-filter organic results
            valid_results = []
            for result in organic_results:
                website_url = result.get('link')
                business_name = result.get('title')
                domain, skip_reason = _deduplicate_and_filter(website_url, business_name)
                if skip_reason:
                    continue

                if not website_url.startswith('http'):
                    website_url = 'https://' + website_url

                valid_results.append({
                    'url': website_url,
                    'name': business_name,
                    'domain': domain,
                    'source': 'AI_PROSPECTED'
                })

            # ══════════════════════════════════════════════════
            # PART B: Google Maps Results
            # ══════════════════════════════════════════════════
            places = []
            if campaign.data_source in ['BOTH', 'MAPS']:
                maps_payload = json.dumps({
                    "q": keyword,
                    "gl": settings.target_country if settings and settings.target_country else "us"
                })

                try:
                    maps_data = execute_serper_maps_fallback(maps_payload)
                    if isinstance(maps_data, dict):
                        places = maps_data.get("places", [])
                        search_succeeded = True
                except Exception as e:
                    _log(f"Serper Maps Error for '{campaign.name}': {e}", status="WARNING")

            for place in places:
                website_url = place.get('website')
                business_name = place.get('title')

                if not website_url:
                    continue

                domain, skip_reason = _deduplicate_and_filter(website_url, business_name)
                if skip_reason:
                    continue

                if not website_url.startswith('http'):
                    website_url = 'https://' + website_url

                # Check it's not already in valid_results from organic
                if any(v['domain'] == domain for v in valid_results):
                    continue

                valid_results.append({
                    'url': website_url,
                    'name': business_name,
                    'domain': domain,
                    'source': 'MAPS',
                    'phone': place.get('phoneNumber'),
                    'address': place.get('address'),
                })

            _log(f"Found {len(valid_results)} valid results (organic + maps) for '{keyword}'")

            # ══════════════════════════════════════════════════
            # PART C: Parallel Scraping
            # ══════════════════════════════════════════════════
            def _scrape_one(item):
                """Scrape a single site — runs in a thread."""
                from engines.verifier import verify_email

                _log(f"Prospecting: {item['name']} ({item['url']})")
                email, content = scrape_site_for_email(item['url'])

                if email:
                    is_valid = verify_email(email)
                    if not is_valid:
                        _log(f"Discarding {item['name']} - Invalid email ({email})")
                        email = None

                return {**item, 'email': email, 'content': content}

            scraped_results = []
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = {executor.submit(_scrape_one, item): item for item in valid_results}
                for future in as_completed(futures):
                    try:
                        scraped_results.append(future.result())
                    except Exception as e:
                        item = futures[future]
                        _log(f"Scrape error for {item['name']}: {e}")

            # ══════════════════════════════════════════════════
            # PART D: Create Prospects
            # ══════════════════════════════════════════════════
            for item in scraped_results:
                contact_email = item['email']

                # Skip LinkedIn Enrichment as requested
                prospect = Prospect(
                    campaign_id=campaign.id,
                    website_url=item['url'],
                    business_name=item['name'],
                    contact_email=contact_email,
                    phone_number=item.get('phone'),
                    address=item.get('address'),
                    matched_keyword=keyword,
                    scraped_content=item['content'],
                    source=item.get('source', 'AI_PROSPECTED'),
                    status='PENDING'
                )
                db.session.add(prospect)
                total_prospects_created += 1

            # ══════════════════════════════════════════════════
            # PART E: Advance pagination
            # ══════════════════════════════════════════════════
            if search_succeeded:
                campaign.last_search_page += 1

                # After 10 pages of search for this variation, move to the next one
                if campaign.last_search_page > 10:
                    campaign.current_variation_index = var_index + 1
                    campaign.last_search_page = 1
                    _log(f"Variation '{keyword}' exhausted (10 pages). Moving to next variation.")
            else:
                _log(f"Skipping pagination advance for '{campaign.name}' due to Serper search API failure.", status="WARNING")


    db.session.commit()
    return total_prospects_created
