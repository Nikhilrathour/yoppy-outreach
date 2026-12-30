import json
import datetime
import dns.resolver
from models import db, Prospect, Email, Settings
from events import log_event


def _log(msg, status="INFO"):
    log_event(msg, module="GENERATOR", status=status)

from engines.api_pool import execute_with_gemini_fallback

# ── MX Record Check (for auto-approve) ──
_mx_cache = {}

def _has_valid_mx(email_addr):
    """Check if the email domain has a valid MX record. Cached."""
    try:
        domain = email_addr.split('@')[1].lower()
    except IndexError:
        return False
    if domain in _mx_cache:
        return _mx_cache[domain]
    try:
        records = dns.resolver.resolve(domain, 'MX')
        valid = len(records) > 0
    except Exception:
        valid = False
    _mx_cache[domain] = valid
    return valid


def _auto_approve_prospect(prospect, settings):
    """
    Auto-approve a prospect: queue its emails for sending or mark for form submission.
    Called when autopilot_mode is ON.
    """
    priority = (settings.outreach_priority if (settings and settings.outreach_priority) else 'email_first').lower()
    form_only = bool(settings and settings.form_only_mode) or priority == 'form_only'
    is_email_outreach = prospect.status == 'DRAFTED' and prospect.contact_email and not form_only

    if is_email_outreach:
        # MX check — bounce bad domains before wasting sends
        if not _has_valid_mx(prospect.contact_email):
            _log(f"Auto-approve: Bouncing {prospect.business_name} — MX record invalid for {prospect.contact_email}")
            prospect.status = 'BOUNCED'
            for email in prospect.emails:
                email.status = 'BOUNCED'
            return

        now = datetime.datetime.now(datetime.UTC)
        for email in prospect.emails:
            email.status = 'QUEUED'
            if email.sequence_step == 1:
                email.scheduled_for = now
            elif email.sequence_step == 2:
                email.scheduled_for = now + datetime.timedelta(days=3)
            elif email.sequence_step == 3:
                email.scheduled_for = now + datetime.timedelta(days=7)
        prospect.status = 'APPROVED_FOR_EMAIL'
        _log(f"Auto-approved (email): {prospect.business_name}")

    elif prospect.status in ('NEEDS_FORM_SUBMIT', 'DRAFTED'):
        prospect.status = 'APPROVED_FOR_FORM'
        _log(f"Auto-approved (form): {prospect.business_name}")


def run_generator_gemini():
    from concurrent.futures import ThreadPoolExecutor, as_completed

    prospects = Prospect.query.filter(Prospect.status.in_(['PENDING', 'PENDING_FALLBACK_GENERATION'])).all()
    settings = Settings.query.first()
    db.session.expunge_all() # Expunge all so they don't expire on commit
    db.session.commit() # Release read lock

    _log(f"Starting generation for {len(prospects)} pending prospects...")
    if not prospects:
        return 0

    def _build_prompt(prospect):
        """Build the system prompt for a single prospect."""
        b_name = prospect.business_name or prospect.website_url or 'this business'
        return f"""
        You are an expert B2B sales strategist AND a lead quality analyst. You have two jobs:

        --- ABOUT US ---
        Our Product Name: {settings.product_name or 'Our Solution'}
        Our Core Service / What we do: {settings.product_description or 'We help businesses grow.'}
        We sell to this Target Audience: {settings.target_audience or 'Business Owners'}

        --- PROSPECT DETAILS ---
        Company Name: {b_name}
        Website: {prospect.website_url or 'N/A'}
        Target Keyword / Service Discovered: {prospect.matched_keyword or 'N/A'}

        --- PROSPECT WEBSITE CONTENT ---
        {prospect.scraped_content[:2500] if prospect.scraped_content else 'No website content available.'}

        --- BASE EMAIL TEMPLATE (OPTIONAL) ---
        {settings.base_email_template if settings.base_email_template else 'No base template provided. Write a plain text email from scratch.'}

        --- BASE CONTACT FORM MESSAGE TEMPLATE (OPTIONAL) ---
        {settings.base_contact_form_template if (settings and settings.base_contact_form_template) else 'No custom contact form example provided. Follow the default formula.'}

        --- YOUR TASKS ---

        TASK 1 — COMPETITOR & DIRECTORY DETECTION (FILTERING):
        You must filter out bad leads by setting "is_competitor" to true if ANY of the following apply:
        1. DIRECT COMPETITOR: A business that offers THE SAME CORE SERVICE as us.
        2. DIRECTORY / AGGREGATOR / LISTICLE: The website is a directory, a "Top 10" list, a review site, an SEO spam site, or a lead generator (e.g., Yelp, Expertise.com, TrustAnalytica, "Best Solar Companies in San Diego", etc). If the website lists multiple businesses rather than being the actual website of a single, real business, it MUST be rejected.

        Set "is_competitor" to true if the prospect is a competitor OR a directory/listicle. Otherwise set it to false.

        TASK 2 — INTENT SCORE & SUB-SCORES:
        Assign an overall "intent_score" from 1 to 100 based on how well this prospect matches our Target Audience and how much they need our product.
        (100 = Perfect fit. 1 = Completely irrelevant.)
        If you set "is_competitor" to true, you MUST set the intent_score to 0.

        Also provide three sub-scores (each 0-100):
        - "relevance_score": How well does this company match our target audience? (industry, size, services match)
        - "urgency_score": How urgently do they need our product? (outdated site, missing features, growth signals, pain indicators)
        - "reachability_score": How easy is it to reach the decision-maker? (valid email, small team, active web presence)

        TASK 3 — RESEARCH BRIEF & SIGNALS:
        Write a 2-3 sentence "research_brief" summarizing what the company does and why they are a good fit for our pitch.

        Also provide a "signals" array of 2-5 short evidence strings (max 6 words each) describing specific observations from their website. Examples:
        - "Copyright 2021 — Outdated Site"
        - "No SSL Certificate"
        - "No Mobile Optimization"
        - "Missing Chatbot or AI Tools"
        - "No Blog or Content Marketing"
        - "Active Hiring — Growth Phase"
        - "Recently Raised Funding"
        Each signal should be a real, specific observation from the scraped content, NOT a generic assumption.

        TASK 4 — EMAIL SEQUENCE:
        Write a 3-step cold email sequence following elite B2B sales development principles.

        SUBJECT LINE RULES:
        - 4 to 8 words maximum.
        - Natural, conversational, mostly lowercase (e.g. "commercial facilities in slc?", "question - {b_name}", "energy retrofits in utah").
        - Must feel like an email from a busy peer, NOT a marketing blast or agency pitch.
        - NEVER use hype or list-seller words: "leads", "lead generation", "guaranteed", "scale", "opportunity", "partnership", "exclusive", "free".
        - Specific to the prospect's industry, location, or company name.

        CORE COPYWRITING RULES (STRICT):
        1. ZERO FAKE COMPLIMENTS OR AI FLUFF (ABSOLUTE PROHIBITION):
           - NEVER say "is impressive", "impressed by", "congratulations on", "kudos", "great work on", "love what you're doing".
           - NEVER say "I came across your website", "I hope you are well", "I wanted to reach out", "I'm reaching out because".
           - NEVER lecture the prospect or describe what their company does in the 3rd person (e.g. NEVER write "{b_name} specializes in X" or "{b_name} provides Y"). They already know what their business does!
           - Speak directly to them in the second person ("you" or "your team") or dive straight into the buyer/client opportunity:
             * Good: "Reaching out to the {prospect.matched_keyword or 'consulting'} team at {b_name} — we track local businesses in your market evaluating..."
             * Good: "Quick question for the team — we scout commercial facilities in Utah currently looking into retrofit projects."

        2. DO NOT PITCH SOFTWARE OR "OUR OUTREACH ENGINE":
           - NEVER say "our autonomous outreach engine", "our AI platform", "our proprietary software", "streamline your sales workflow".
           - Prospects do NOT want software. They want CLIENTS, DEALS, and PIPELINE.
           - Frame our value in terms of the BUYERS they want to close:
             * Good: "We scout commercial property managers and manufacturing facilities in Utah who are actively evaluating energy audits and retrofit incentives this quarter."

        3. ZERO SELF-CENTERED LANGUAGE:
           - NEVER say "I would love to show you", "I would like to introduce", "We would be thrilled to demonstrate".
           - Focus 100% on their business and their prospective clients.

        4. LOW-FRICTION, VALUE-FIRST CALL TO ACTION (CTA):
           - NEVER ask for a 15-minute call, meeting, or demo in Step 1 ("Are you free for a 15-min chat?", "If you are open to a brief conversation..."). That creates high friction.
           - Instead, offer to send specific value, accounts, or research upfront for FREE:
             * Good: "Mind if I send over 2-3 local commercial facilities in Utah currently looking into retrofit projects to see if they're a fit for you?"
             * Good: "Would it be helpful if I shared a couple of commercial properties in SLC currently evaluating energy audits?"
           - This makes replying effortless (a simple "sure" or "send them over").

        5. EMAIL FORMAT & SENDER SIGNATURE:
           - In direct email bodies (step1_body, step2_body, step3_body), NEVER write your email address in the text (e.g. DO NOT write "reply to me at name@gmail.com"). The prospect simply clicks "Reply".
           - Keep total length under 75 words. Decision-makers read on mobile phones.
           - Use simple paragraph breaks (1-2 sentences per paragraph).
           - Sign off simply with:
             Best,
             {settings.form_first_name.strip() if (settings and settings.form_first_name) else '[Your Name]'}

        * Step 1 — Initial pitch: (Subject line + body, 50-75 words). Direct second-person hook / buyer pipeline inquiry → specific relevant buyer examples → low-friction value offer CTA.
        * Step 2 — Useful follow-up: (Subject line + 1-2 sentence body, <45 words). Add ONE new angle or concrete account/data point. E.g. "I pulled together 3 manufacturing facilities in Salt Lake City with upcoming efficiency deadlines — worth passing these along to your team?"
        * Step 3 — Gentle breakup: (Subject line + under 30 words). Reverse-psychology. E.g. "Assuming you have all the commercial retrofit projects you can handle in Utah right now? Let me know if I should leave this alone."

        TASK 5 — CONTACT FORM MESSAGE:
        Also generate a "form_message" — a concise, respectful message for website contact forms:
        - Under 50 words. Punchy, natural, and peer-to-peer.
        - If a BASE CONTACT FORM MESSAGE TEMPLATE is provided above, model the pitch after its hook, style, value proposition, and structure, tailoring it specifically to this prospect's company and website offerings.
        - NEVER talk about them in the third person (e.g. NEVER write "{b_name} provides/specializes in..."). You are submitting on THEIR website form!
        - NO generic greetings ("Hi there") and NO formal sign-off ("Best regards").
        - NEVER write any email address (e.g. gmail, hotmail, domain email) inside the message body. Prospects reply directly through the form or its notification.
        - Formula: Direct question/hook for their team → specific buyers/projects we identify in their territory → frictionless offer to send 2-3 accounts over.
        - Example: "Quick inquiry for the team — we track regional companies in North Carolina actively evaluating Salesforce implementation and CRM architecture upgrades. Would it be helpful to pass along 2-3 local organizations currently seeking consulting support to see if they're a fit?"

        Return STRICTLY as a JSON object with these keys:
        - "is_competitor" (boolean)
        - "intent_score" (integer)
        - "relevance_score" (integer 0-100)
        - "urgency_score" (integer 0-100)
        - "reachability_score" (integer 0-100)
        - "signals" (array of 2-5 short strings)
        - "research_brief" (string)
        - "step1_subject" (string)
        - "step1_body" (string)
        - "step2_subject" (string)
        - "step2_body" (string)
        - "step3_subject" (string)
        - "step3_body" (string)
        - "form_message" (string)
        """

    from flask import current_app
    app = current_app._get_current_object()

    def _call_gemini(prospect):
        """Fire a single Gemini API call — runs in a thread."""
        with app.app_context():
            import re
            prompt = _build_prompt(prospect)
            response_text = execute_with_gemini_fallback(prompt)
            if not response_text:
                raise Exception("API Pool exhausted or returned None")
            cleaned_json = re.sub(r',(\s*[}\]])', r'\1', response_text)
            if '```json' in cleaned_json:
                cleaned_json = cleaned_json.split('```json')[1].split('```')[0].strip()
            elif '```' in cleaned_json:
                cleaned_json = cleaned_json.split('```')[1].strip()
            result = json.loads(cleaned_json)
            return (prospect, result)

    # ── Phase 1: Fire all Gemini calls in parallel (up to 3 concurrent) ──
    api_results = []
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {}
        for prospect in prospects:
            is_fallback = prospect.status == 'PENDING_FALLBACK_GENERATION'
            if is_fallback:
                Email.query.filter(Email.prospect_id == prospect.id, Email.status.in_(['PENDING_APPROVAL', 'QUEUED'])).delete()
                db.session.commit()
            futures[executor.submit(_call_gemini, prospect)] = prospect

        for future in as_completed(futures):
            prospect = futures[future]
            b_name = prospect.business_name or prospect.website_url or 'this business'
            try:
                api_results.append(future.result())
            except Exception as e:
                _log(f"Error generating email for {b_name}: {e}")

    # ── Phase 2: Process results sequentially (DB writes are not thread-safe) ──
    # Re-read autopilot setting for this batch
    is_autopilot = app.config["WORKERS_ENABLED"] and settings and settings.autopilot_mode

    for prospect, result in api_results:
        b_name = prospect.business_name or prospect.website_url or 'this business'
        is_fallback = prospect.status == 'PENDING_FALLBACK_GENERATION'

        try:
            prospect = db.session.merge(prospect)
            intent_score = result.get('intent_score', 50)
            research_brief_text = result.get('research_brief', 'No brief generated.')
            is_competitor = result.get('is_competitor', False)

            # Build structured research brief with signals & sub-scores
            signals = result.get('signals', [])
            relevance = result.get('relevance_score', intent_score)
            urgency = result.get('urgency_score', max(0, intent_score - 10))
            reachability = result.get('reachability_score', 100 if prospect.contact_email else 60)

            structured_brief = json.dumps({
                "text": research_brief_text,
                "signals": signals[:5] if signals else [],
                "scores": {
                    "relevance": min(100, max(0, relevance)),
                    "urgency": min(100, max(0, urgency)),
                    "reachability": min(100, max(0, reachability))
                }
            })

            prospect.intent_score = intent_score
            prospect.research_brief = structured_brief

            # --- Intelligent Competitor Blacklist ---
            if is_competitor:
                _log(f"Blacklisted COMPETITOR: {b_name} — they offer the same service as us.")
                prospect.status = 'REJECTED_COMPETITOR'
                db.session.commit()
                continue

            # --- Intent Score Filter ---
            if intent_score < 70:
                _log(f"Skipping {b_name} due to low intent score: {intent_score}")
                prospect.status = 'REJECTED_LOW_INTENT'
                db.session.commit()
                continue

            # Determine channel routing based on outreach priority and fallback status
            priority = (settings.outreach_priority if (settings and settings.outreach_priority) else 'email_first').lower()
            form_only = bool(settings and settings.form_only_mode) or priority == 'form_only'

            if is_fallback:
                # Form submission failed previously — activate email fallback if email exists
                use_email = bool(prospect.contact_email and not form_only)
            elif form_only:
                # Form-only mode strictly uses contact forms
                use_email = False
            elif priority == 'form_first':
                # Contact Form First: Route to form submission first (email is preserved for fallback if form fails)
                use_email = False
            else:
                # Email First: Use email if found, fallback to form if no email
                use_email = bool(prospect.contact_email)

            if use_email:
                if is_fallback:
                    _log(f"Email fallback activated: Found email ({prospect.contact_email}) for {b_name}", status="WARNING")
                # Email mode — use full email body
                email1 = Email(
                    prospect_id=prospect.id,
                    sequence_step=1,
                    subject=result.get('step1_subject', f"Quick question for {b_name}"),
                    body=result.get('step1_body', "Failed to generate body."),
                    status='PENDING_APPROVAL'
                )
                db.session.add(email1)

                # Create Step 2
                email2 = Email(
                    prospect_id=prospect.id,
                    sequence_step=2,
                    subject=result.get('step2_subject', "Following up"),
                    body=result.get('step2_body', "Failed to generate body."),
                    status='PENDING_APPROVAL'
                )
                db.session.add(email2)

                # Create Step 3
                email3 = Email(
                    prospect_id=prospect.id,
                    sequence_step=3,
                    subject=result.get('step3_subject', "Closing the loop"),
                    body=result.get('step3_body', "Failed to generate body."),
                    status='PENDING_APPROVAL'
                )
                db.session.add(email3)
                prospect.status = 'DRAFTED'
            else:
                if is_fallback:
                    _log(f"Skipping {b_name} - Form submission failed and no email fallback available.")
                    prospect.status = 'REJECTED_NO_CONTACT_METHOD'
                    db.session.commit()
                    continue

                # Form mode — use form-optimized message
                form_body = result.get('form_message') or result.get('step1_body', "Failed to generate body.")
                email1 = Email(
                    prospect_id=prospect.id,
                    sequence_step=1,
                    subject=result.get('step1_subject', f"Inquiry for {b_name}"),
                    body=form_body,
                    status='PENDING_APPROVAL'
                )
                db.session.add(email1)
                prospect.status = 'NEEDS_FORM_SUBMIT'

            db.session.commit()

            # ── Auto-Approve if Autopilot Mode is ON ──
            if is_autopilot:
                _auto_approve_prospect(prospect, settings)
                db.session.commit()

            _log(f"Generated sequence for {b_name} (Score: {intent_score}){' [AUTO-APPROVED]' if is_autopilot else ''}")

        except Exception as e:
            db.session.rollback()
            _log(f"Error processing result for {b_name}: {e}")
            continue

    return len(prospects)
