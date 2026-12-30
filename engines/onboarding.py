import os
import requests
from bs4 import BeautifulSoup
import json
import re
from urllib.parse import urlparse

from engines.api_pool import execute_with_gemini_fallback
from engines.strategist import generate_campaigns
from events import log_event

def _log(msg, status="INFO"):
    log_event(msg, module="ONBOARDING", status=status)

def scrape_website_content(url):
    """Fetch and extract visible text from the given URL using Firecrawl."""
    if not url.startswith('http'):
        url = 'https://' + url

    api_key = os.getenv("FIRECRAWL_API_KEY", "").strip()
    if api_key:
        try:
            api_url = "https://api.firecrawl.dev/v1/scrape"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json"
            }
            payload = {
                "url": url,
                "formats": ["markdown"],
                "onlyMainContent": True
            }

            response = requests.post(api_url, headers=headers, json=payload, timeout=30)
            response.raise_for_status()
            data = response.json()

            if data.get("success") and "data" in data and "markdown" in data["data"]:
                text = data["data"]["markdown"]
                _log(f"Successfully scraped {url} with Firecrawl.")
                return text[:15000] # Limit characters to avoid blowing up tokens
            else:
                _log(f"Firecrawl failed to scrape {url}: {data}", status="ERROR")

        except Exception as e:
            _log(f"Failed to scrape {url} with Firecrawl: {e}", status="ERROR")

    # Fallback to BeautifulSoup if Firecrawl fails
    _log(f"Falling back to basic scraping for {url}...")
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }

    try:
        response = requests.get(url, headers=headers, timeout=15)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, 'html.parser')

        # Remove script, style, nav, and footer elements
        for element in soup(["script", "style", "nav", "footer"]):
            element.extract()

        # Extract text and compress whitespace
        text = soup.get_text(separator=' ', strip=True)
        return text[:10000]
    except Exception as e:
        _log(f"Fallback scrape also failed for {url}: {e}", status="ERROR")
        return None

def analyze_and_setup(app_context, url):
    from models import db, Settings
    """
    Core Onboarding Flow:
    1. Scrape the URL.
    2. Analyze with Gemini to find Product Name, Pitch, and Target Audience.
    3. Save to Settings.
    4. Generate 3 initial campaigns.
    """
    _log(f"Starting onboarding analysis for: {url}")

    scraped_text = scrape_website_content(url)
    if not scraped_text:
        return {"success": False, "error": "Could not scrape the provided URL. Make sure it is accessible."}

    prompt = f"""
    You are an expert B2B Go-To-Market Strategist and Copywriter.
    We have scraped the following content from a user's website ({url}):

    --- WEBSITE CONTENT ---
    {scraped_text}
    --- END CONTENT ---

    YOUR TASK:
    Based on the content above, deduce the core business profile.
    1. Determine the "product_name" (the name of the company or software).
    2. Write a short, punchy "product_description" (1-2 sentences summarizing exactly what value they provide).
    3. Identify the "target_audience" (Who is their ideal customer? Be specific. e.g. "Local plumbing companies", "B2B SaaS Founders", "Ecommerce Store Owners").

    Return STRICTLY as a JSON object with these keys:
    - "product_name" (string)
    - "product_description" (string)
    - "target_audience" (string)
    """

    try:
        response_text = execute_with_gemini_fallback(prompt)
        if not response_text:
            return {"success": False, "error": "AI analysis failed (Quota exhausted or API error)."}

        cleaned_json = re.sub(r',(\s*[}\]])', r'\1', response_text)
        if '```json' in cleaned_json:
            cleaned_json = cleaned_json.split('```json')[1].split('```')[0].strip()
        elif '```' in cleaned_json:
            cleaned_json = cleaned_json.split('```')[1].strip()
        analysis = json.loads(cleaned_json)

        product_name = analysis.get('product_name', 'Our Company')
        product_description = analysis.get('product_description', 'We help businesses grow.')
        target_audience = analysis.get('target_audience', 'Business Owners')

        _log(f"Analysis complete. Product: {product_name}, Audience: {target_audience}")

        with app_context:
            settings = Settings.query.first()
            if not settings:
                settings = Settings()
                db.session.add(settings)

            # Update settings with AI generated info
            settings.website_domain = urlparse(url if url.startswith('http') else 'https://'+url).netloc
            settings.product_name = product_name
            settings.product_description = product_description
            settings.target_audience = target_audience

            # Save settings before generating campaigns
            db.session.commit()

            # Kick off campaign generation
            _log("Triggering AI Strategist to brainstorm initial campaigns...")
            campaigns_created = generate_campaigns(app_context)

            _log(f"Successfully created {campaigns_created} campaigns.")

            return {
                "success": True,
                "profile": {
                    "product_name": product_name,
                    "product_description": product_description,
                    "target_audience": target_audience
                },
                "campaigns_created": campaigns_created
            }

    except json.JSONDecodeError:
        _log("Failed to parse JSON from AI response.", status="ERROR")
        return {"success": False, "error": "Failed to parse AI response. Try again."}
    except Exception as e:
        _log(f"Error during onboarding analysis: {e}", status="ERROR")
        return {"success": False, "error": str(e)}

def analyze_domain_public(url):
    """
    Public API to scrape a URL and generate a dynamic pipeline profile
    for the landing page widget in real-time.
    """
    _log(f"Starting public domain analysis for: {url}")

    clean_domain = url.replace('https://', '').replace('http://', '').replace('www.', '').split('/')[0]
    parts = clean_domain.split('.')[0].replace(r'[^a-zA-Z0-9]', '')
    pretty_name = parts.capitalize() if parts else 'Target'

    scraped_text = scrape_website_content(url)
    if not scraped_text:
        return {"success": False, "error": "Could not scrape the provided URL."}

    prompt = f"""
    You are an expert B2B Go-To-Market Strategist.
    We have scraped the following content from a user's website ({url}):

    --- WEBSITE CONTENT ---
    {scraped_text[:4000]}
    --- END CONTENT ---

    YOUR TASK:
    Analyze the company's website and generate a highly realistic sales pipeline profile.
    First, determine if the company is B2B or B2C. If they are B2C, generate segments, prospects, and contacts that represent individual consumers or groups (e.g., 'Freelancers', 'Couples', 'Homeowners') instead of traditional B2B businesses.
    CRITICAL: The generated "prospects" MUST perfectly match the generated "segments", and the generated "contacts" MUST perfectly match the generated "prospects".

    Return STRICTLY as a JSON object with EXACTLY these keys:
    {{
        "name": "{pretty_name}",
        "url": "https://{clean_domain}",
        "avatar": "{pretty_name[0] if pretty_name else 'Y'}",
        "pitch": "Write a punchy, expert-level 1-2 sentence value proposition explaining exactly what they do, who they do it for, and the core benefit (e.g. 'AI chatbot builder for YouTube creators, trained on content libraries. Supports WhatsApp, Discord, and monetization.')",
        "tags": ["Highly specific feature 1", "Specific use-case 2", "Core technology 3", "Niche persona 4", "Integration 5"],
        "catTitle": "Industry Solutions & Direct Competitors",
        "catDesc": "1 sentence describing their target market.",
        "queries": ["search query 1", "search query 2", "search query 3"],
        "competitors": [
            {{"domain": "competitor1.com", "match": "94% MATCH"}},
            {{"domain": "competitor2.io", "match": "89% MATCH"}},
            {{"domain": "competitor3.co", "match": "85% MATCH"}}
        ],
        "segments": [
            {{"title": "Segment 1 Name", "count": "8.4K TARGETS", "pain": "Describe their pain point.", "criteria": ["Criteria 1", "Criteria 2"]}},
            {{"title": "Segment 2 Name", "count": "5.2K TARGETS", "pain": "Describe their pain point.", "criteria": ["Criteria 1", "Criteria 2"]}},
            {{"title": "Segment 3 Name", "count": "3.6K TARGETS", "pain": "Describe their pain point.", "criteria": ["Criteria 1", "Criteria 2"]}}
        ],
        "prospects": [
            {{"name": "Prospect Co 1", "domain": "prospect1.com", "desc": "Short description.", "loc": "United States", "size": "10-25", "traffic": "14k ▲ 92%"}},
            {{"name": "Prospect Co 2", "domain": "prospect2.co", "desc": "Short description.", "loc": "United Kingdom", "size": "5-15", "traffic": "8k ▲ 45%"}},
            {{"name": "Prospect Co 3", "domain": "prospect3.net", "desc": "Short description.", "loc": "Canada", "size": "25-50", "traffic": "22k ▲ 110%"}}
        ],
        "contacts": [
            {{"name": "John Doe", "title": "CEO", "domain": "prospect1.com", "email": "john@prospect1.com", "company": "Prospect Co 1"}},
            {{"name": "Jane Smith", "title": "VP of Growth", "domain": "prospect2.co", "email": "jane@prospect2.co", "company": "Prospect Co 2"}},
            {{"name": "Bob Vance", "title": "Head of Ops", "domain": "prospect3.net", "email": "bob@prospect3.net", "company": "Prospect Co 3"}}
        ],
        "emailTemplate": "Hi {{name}},\\n\\nI've been following {{comp}}... [Pitch the value of {pretty_name} based on their actual Pitch provided above]... \\n\\nBest,\\n[Sender Name]"
    }}

    Make the data realistic based on the scraped content. Ensure valid JSON without trailing commas.
    """

    try:
        response_text = execute_with_gemini_fallback(prompt)
        if not response_text:
            return {"success": False, "error": "AI analysis failed."}

        cleaned_json = re.sub(r',(\s*[}\]])', r'\1', response_text)

        # Sometimes AI adds markdown ```json blocks
        if '```json' in cleaned_json:
            cleaned_json = cleaned_json.split('```json')[1].split('```')[0].strip()
        elif '```' in cleaned_json:
            cleaned_json = cleaned_json.split('```')[1].strip()

        profile = json.loads(cleaned_json)
        return {
            "success": True,
            "profile": profile
        }
    except Exception as e:
        _log(f"Error during public domain analysis: {e}", status="ERROR")
        return {"success": False, "error": str(e)}

def analyze_domain_stage(url, stage, context):
    """
    Progressively generate AI data stage-by-stage.
    """
    _log(f"Starting stage {stage} analysis for: {url}")

    clean_domain = url.replace('https://', '').replace('http://', '').replace('www.', '').split('/')[0]
    parts = clean_domain.split('.')[0].replace(r'[^a-zA-Z0-9]', '')
    pretty_name = parts.capitalize() if parts else 'Target'

    # Stage 1: Scrape & Identity
    if stage == 1:
        scraped_text = scrape_website_content(url)
        if not scraped_text:
            return {"success": False, "error": "Could not scrape the provided URL."}

        prompt = f"""
        You are an expert B2B Go-To-Market Strategist. We scraped this website ({url}):
        {scraped_text[:4000]}

        TASK:
        Return a JSON object with EXACTLY these keys:
        {{
            "name": "{pretty_name}",
            "url": "https://{clean_domain}",
            "avatar": "{pretty_name[0] if pretty_name else 'Y'}",
            "pitch": "Write a punchy, expert-level 1-2 sentence value proposition explaining exactly what they do, who they do it for, and the core benefit",
            "tags": ["Highly specific feature 1", "Specific use-case 2", "Core technology 3", "Niche persona 4", "Integration 5"]
        }}
        """

    # Stage 2: Competitors
    elif stage == 2:
        prompt = f"""
        You are a GTM Strategist. The company is {context.get('name', pretty_name)} ({url}).
        Pitch: {context.get('pitch', '')}

        TASK:
        Return a JSON object with EXACTLY these keys identifying their market and competitors:
        {{
            "catTitle": "Industry Solutions & Direct Competitors",
            "catDesc": "1 sentence describing their target market.",
            "queries": ["search query 1", "search query 2", "search query 3"],
            "competitors": [
                {{"domain": "competitor1.com", "match": "94% MATCH"}},
                {{"domain": "competitor2.io", "match": "89% MATCH"}},
                {{"domain": "competitor3.co", "match": "85% MATCH"}}
            ]
        }}
        """

    # Stage 3: Campaigns
    elif stage == 3:
        prompt = f"""
        Company: {context.get('name', pretty_name)} ({url})
        Pitch: {context.get('pitch', '')}

        TASK:
        Return a JSON object with EXACTLY these keys defining their ICP segments:
        {{
            "segments": [
                {{"title": "Niche Segment 1", "count": "8.4K TARGETS", "pain": "Describe their highly specific pain point.", "criteria": ["Criteria 1", "Criteria 2"]}},
                {{"title": "Niche Segment 2", "count": "5.2K TARGETS", "pain": "Describe their highly specific pain point.", "criteria": ["Criteria 1", "Criteria 2"]}},
                {{"title": "Niche Segment 3", "count": "3.6K TARGETS", "pain": "Describe their highly specific pain point.", "criteria": ["Criteria 1", "Criteria 2"]}}
            ]
        }}
        """

    # Stage 4: Prospects & AI Qualification
    elif stage == 4:
        segments_info = ""
        segments = context.get('segments', [])
        if segments:
            segment_titles = [s.get('title', '') for s in segments]
            segments_info = f"Target Audience Segments: {', '.join(segment_titles)}"

        competitors = context.get('competitors', [])
        comp_domains = [c.get('domain', '') for c in competitors if isinstance(c, dict)]
        comp_info = f"Known Direct Competitors to EXCLUDE: {', '.join(comp_domains)}" if comp_domains else ""

        prompt = f"""
        You are an autonomous AI SDR Engine specialized in Account Qualification & Fit Scoring.
        OUR PRODUCT / SOLUTION: {context.get('name', pretty_name)} ({url})
        WHAT OUR SOLUTION PROVIDES: {context.get('pitch', '')}
        TARGET AUDIENCE SEGMENTS: {segments_info}
        {comp_info}

        CRITICAL COMPETITOR & SERVICE-OVERLAP FILTER:
        1. NEVER qualify a direct competitor, alternative, substitute, or any company that sells the same or similar product/service as WE do!
           - For example: If OUR COMPANY ({context.get('name', pretty_name)}) is an AI content engine / marketing automation tool (like Yoppy), you MUST NEVER qualify Copy.ai, Jasper, SurferSEO, Writesonic, or any content/SEO marketing tool! They build that in-house and will NEVER buy our tool.
           - If a candidate provides the same/similar service as us, you MUST DISQUALIFY it in "qualification_logs" with action="REJECTED", fit_score=15, and reason="Direct competitor / sells same product or service. Disqualified."
        2. TARGET PROSPECTS MUST BE BUYERS OF OUR SERVICE, NOT SELLERS OF IT:
           - They must be companies in OTHER industries (e.g. Developer Tools, Cloud Infrastructure, FinTech, Legal Services, Healthcare, E-Commerce, Logistics, CyberSecurity, Industrial Manufacturing) who need our product to market or grow THEIR distinct business.
           - Their core product must be COMPLETELY DIFFERENT from what we sell.

        TASK:
        1. Discover potential prospect accounts that match the Target Audience Segments.
        2. Inspect candidate accounts against our specific solution ({context.get('name', pretty_name)}).
        3. Include 2 DISQUALIFIED / REJECTED candidates in qualification_logs (e.g., one competitor that sells a similar service, and one non-ICP candidate).
        4. Include exactly 3 QUALIFIED CANDIDATES (Fit Score >= 85) that sell a completely different product and have a genuine need to buy our solution.

        Return STRICTLY as a JSON object with this format:
        {{
            "qualification_logs": [
                {{"domain": "competitor-tool.com", "action": "REJECTED", "fit_score": 15, "reason": "Direct competitor / sells similar AI content product. Never pitch competitors."}},
                {{"domain": "prospect1.com", "action": "PASSED", "fit_score": 94, "reason": "High-growth SaaS with strong product but 0 blog posts ranking for core buying keywords."}},
                {{"domain": "candidate2.co", "action": "REJECTED", "fit_score": 35, "reason": "Inactive domain / low organic search intent detected."}},
                {{"domain": "prospect2.co", "action": "PASSED", "fit_score": 91, "reason": "High-ticket regulatory firm with massive search volume gap in fintech guides."}},
                {{"domain": "prospect3.net", "action": "PASSED", "fit_score": 88, "reason": "Large SKU e-commerce catalog missing automated buying guide indexing."}}
            ],
            "prospects": [
                {{
                    "name": "Prospect Co 1",
                    "domain": "prospect1.com",
                    "desc": "Short description of what they do/sell.",
                    "fit_score": 94,
                    "urgency": "HIGH URGENCY",
                    "reasoning": "Real, specific reason why our solution ({context.get('name', pretty_name)}) is a high-value fit for what THEY sell.",
                    "signals": ["High Growth", "Content Gap", "Active Hiring"],
                    "loc": "United States",
                    "size": "15-50",
                    "traffic": "35k ▲ 88%"
                }},
                {{
                    "name": "Prospect Co 2",
                    "domain": "prospect2.co",
                    "desc": "Short description of what they do/sell.",
                    "fit_score": 91,
                    "urgency": "HIGH URGENCY",
                    "reasoning": "Real, specific reason why our solution ({context.get('name', pretty_name)}) is a high-value fit for what THEY sell.",
                    "signals": ["Thought Leadership Gap", "High LTV", "B2B Professional"],
                    "loc": "United Kingdom",
                    "size": "10-25",
                    "traffic": "12k ▲ 45%"
                }},
                {{
                    "name": "Prospect Co 3",
                    "domain": "prospect3.net",
                    "desc": "Short description of what they do/sell.",
                    "fit_score": 88,
                    "urgency": "STRONG FIT",
                    "reasoning": "Real, specific reason why our solution ({context.get('name', pretty_name)}) is a high-value fit for what THEY sell.",
                    "signals": ["Large SKU Catalog", "SEO Indexing Needed", "E-commerce"],
                    "loc": "Canada",
                    "size": "25-100",
                    "traffic": "48k ▲ 115%"
                }}
            ]
        }}
        """

    # Stage 5: Contacts
    elif stage == 5:
        prospects_info = ""
        prospects = context.get('prospects', [])
        if prospects:
            prospect_names = [p.get('name', '') for p in prospects]
            prospects_info = f"Target Entities: {', '.join(prospect_names)}"

        prompt = f"""
        Company: {context.get('name', pretty_name)} ({url})
        Pitch: {context.get('pitch', '')}
        {prospects_info}

        TASK:
        Return a JSON object with EXACTLY these keys defining sample decision-makers or contacts specifically associated with the Target Entities listed above:
        {{
            "contacts": [
                {{"name": "John Doe", "title": "CEO / Lead", "domain": "prospect1.com", "email": "john@prospect1.com", "company": "Use one of the Target Entities"}},
                {{"name": "Jane Smith", "title": "VP of Growth", "domain": "prospect2.co", "email": "jane@prospect2.co", "company": "Use one of the Target Entities"}},
                {{"name": "Bob Vance", "title": "Head of Ops", "domain": "prospect3.net", "email": "bob@prospect3.net", "company": "Use one of the Target Entities"}}
            ]
        }}
        """

    # Stage 6: Email
    elif stage == 6:
        contacts = context.get('contacts', [])
        prospects = context.get('prospects', [])

        # Build structured context for each prospect so the AI knows exactly who they are and what THEY do
        prospect_details = []
        for i, c in enumerate(contacts):
            c_name = c.get('name', f'Contact {i+1}')
            c_comp = c.get('company', f'Company {i+1}')
            c_title = c.get('title', 'Leader')

            # Find corresponding prospect description and qualification reasoning if available
            p_desc = ""
            p_reason = ""
            for p in prospects:
                if p.get('name', '').lower() in c_comp.lower() or c_comp.lower() in p.get('name', '').lower():
                    p_desc = p.get('desc', '')
                    p_reason = p.get('reasoning', '')
                    break
            if not p_desc and i < len(prospects):
                p_desc = prospects[i].get('desc', '')
                p_reason = prospects[i].get('reasoning', '')

            prospect_details.append(f"- Prospect #{i+1}: {c_name} ({c_title} at {c_comp}). What {c_comp} sells: \"{p_desc}\". Specific Qualified Pain Point: \"{p_reason}\"")

        prospects_text = "\n".join(prospect_details) if prospect_details else "Sample Decision Makers from earlier stages"

        prompt = f"""
        You are an elite B2B SDR writing outbound cold emails on behalf of:
        OUR COMPANY: {context.get('name', pretty_name)} ({url})
        WHAT OUR SOLUTION PROVIDES: {context.get('pitch', '')}

        TARGET PROSPECTS WE ARE REACHING OUT TO (QUALIFIED WITH SPECIFIC PAIN POINTS):
        {prospects_text}

        CRITICAL RULES:
        1. Notice that each prospect is in a COMPLETELY DIFFERENT business (e.g. one may be a DevOps SaaS, another a Legal consulting firm, another an Industrial components supplier). Do NOT assume they sell what WE sell!
        2. Write a bespoke, hyper-tailored 1-on-1 cold email for EACH prospect.
        3. In each email:
           - Acknowledge THEIR specific company and what THEY do in their industry.
           - Directly address the "Specific Qualified Pain Point" diagnosed for that prospect.
           - Connect how OUR product ({context.get('name', pretty_name)}) specifically solves that exact problem for THEIR unique business model.
           - Keep it concise, natural, and conversational (around 80-110 words).
           - Do NOT use generic buzzwords or identical copy across prospects.

        Return STRICTLY as a JSON object with this format:
        {{
            "emails": [
                {{
                    "contact_name": "{contacts[0].get('name') if contacts else 'Contact 1'}",
                    "company": "{contacts[0].get('company') if contacts else 'Company 1'}",
                    "subject": "quick idea for {contacts[0].get('company') if contacts else 'Company 1'}",
                    "body": "Hi {contacts[0].get('name', 'there')},\\n\\n[Bespoke pitch tailored specifically to what {contacts[0].get('company') if contacts else 'their company'} does and how our product helps them]...\\n\\nBest,\\n[Sender Name]"
                }},
                {{
                    "contact_name": "{contacts[1].get('name') if len(contacts)>1 else 'Contact 2'}",
                    "company": "{contacts[1].get('company') if len(contacts)>1 else 'Company 2'}",
                    "subject": "quick idea for {contacts[1].get('company') if len(contacts)>1 else 'Company 2'}",
                    "body": "Hi {contacts[1].get('name', 'there') if len(contacts)>1 else 'there'},\\n\\n[Bespoke pitch tailored specifically to what {contacts[1].get('company') if len(contacts)>1 else 'their company'} does and how our product helps them]...\\n\\nBest,\\n[Sender Name]"
                }},
                {{
                    "contact_name": "{contacts[2].get('name') if len(contacts)>2 else 'Contact 3'}",
                    "company": "{contacts[2].get('company') if len(contacts)>2 else 'Company 3'}",
                    "subject": "quick idea for {contacts[2].get('company') if len(contacts)>2 else 'Company 3'}",
                    "body": "Hi {contacts[2].get('name', 'there') if len(contacts)>2 else 'there'},\\n\\n[Bespoke pitch tailored specifically to what {contacts[2].get('company') if len(contacts)>2 else 'their company'} does and how our product helps them]...\\n\\nBest,\\n[Sender Name]"
                }}
            ],
            "emailTemplate": "Hi {{name}},\\n\\nI've been following {{comp}}...\\n\\nBest,\\n[Sender Name]"
        }}
        """

    else:
        return {"success": False, "error": "Invalid stage."}

    try:
        response_text = execute_with_gemini_fallback(prompt)
        if not response_text:
            return {"success": False, "error": f"AI analysis failed for stage {stage}."}

        cleaned_json = re.sub(r',(\s*[}\]])', r'\1', response_text)
        if '```json' in cleaned_json:
            cleaned_json = cleaned_json.split('```json')[1].split('```')[0].strip()
        elif '```' in cleaned_json:
            cleaned_json = cleaned_json.split('```')[1].strip()

        profile = json.loads(cleaned_json)
        return {
            "success": True,
            "stage": stage,
            "data": profile
        }
    except Exception as e:
        _log(f"Error during stage {stage} analysis: {e}", status="ERROR")
        return {"success": False, "error": str(e)}
