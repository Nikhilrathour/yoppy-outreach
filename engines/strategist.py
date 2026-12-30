import json
from models import db, Settings, Campaign, Prospect, Email

from engines.api_pool import execute_with_gemini_fallback

def generate_campaigns(app_context):
    """AI Autopilot: Generate 3 targeted campaigns from product settings."""
    with app_context:
        settings = Settings.query.first()
        if not settings:
            raise Exception("Settings required to use the AI Autopilot.")

        product_name = settings.product_name or 'Our Solution'
        product_description = settings.product_description or 'We help businesses grow.'
        target_audience = settings.target_audience or 'Business Owners'

        existing_campaigns = Campaign.query.all()
        existing_list = [c.target_keywords for c in existing_campaigns]
        existing_str = ", ".join(existing_list) if existing_list else "None"
        db.session.commit() # Release read lock

        system_prompt = f"""
        You are an expert Lead Generation Strategist.

        Our Product Name: {product_name}
        Our Pitch: {product_description}
        Target Audience: {target_audience}

        We ALREADY have campaigns targeting these exact keywords: {existing_str}.

        YOUR TASK:
        Based on our Target Audience and Pitch, brainstorm 3 highly specific Google search queries that we can scrape to find our ideal clients.
        Use a mix of niche modifiers and city/location modifiers (e.g., "plumbers in austin texas", "best dental clinics near me", "roofing contractors dallas").
        Make sure the queries are distinct from each other, strictly target potential clients (NOT competitors), and are COMPLETELY DIFFERENT from our existing campaigns.

        Return the result STRICTLY as a JSON array of objects, where each object has:
        - "name": A short, descriptive name for the campaign (e.g., "Austin Plumbers")
        - "keywords": The exact Google search query (e.g., "plumber in austin tx")
        """

        try:
            response_text = execute_with_gemini_fallback(system_prompt)
            if not response_text:
                raise Exception("API Pool returned None")
            import re
            cleaned_json = re.sub(r',(\s*[}\]])', r'\1', response_text)
            if '```json' in cleaned_json:
                cleaned_json = cleaned_json.split('```json')[1].split('```')[0].strip()
            elif '```' in cleaned_json:
                cleaned_json = cleaned_json.split('```')[1].strip()
            results = json.loads(cleaned_json)
        except Exception as e:
            print(f"Strategist JSON Parse Error: {e}")
            results = []

        created_count = 0
        for item in results:
            if 'name' in item and 'keywords' in item:
                c = Campaign(
                    name=f"AI: {item['name']}",
                    target_keywords=item['keywords'],
                    status='ACTIVE'
                )
                db.session.add(c)
                created_count += 1

        db.session.commit()
        return created_count


def run_expansion_loop(app_context):
    """
    Niche Expansion Loop — monitors active campaigns and replaces them when:
    1. EXHAUSTED: All keyword variations used up AND all outreach completed (emails sent + forms submitted).
    2. DEAD: >= 20 total outreach (emails + forms) with 0% reply rate, AND at least 5 days since first outreach.
    Creates replacement campaigns targeting different sub-niches via AI.
    """
    import datetime

    with app_context:
        settings = Settings.query.first()
        if not settings:
            return

        product_name = settings.product_name or 'Our Solution'
        product_description = settings.product_description or 'We help businesses grow.'
        target_audience = settings.target_audience or 'Business Owners'

        active_campaigns = Campaign.query.filter_by(status='ACTIVE').all()
        replace_keywords = []  # Keywords to avoid when generating replacements
        replace_reasons = []   # For logging

        for campaign in active_campaigns:
            import json as _json

            # ── Check 1: Is this campaign EXHAUSTED? (all variations used, no pending work) ──
            variations = []
            if campaign.keyword_variations:
                try:
                    variations = _json.loads(campaign.keyword_variations)
                except Exception:
                    pass

            var_index = campaign.current_variation_index or 0
            all_variations_used = len(variations) > 0 and var_index >= len(variations)

            if all_variations_used:
                # Only block retirement if there are raw unprocessed prospects awaiting qualification/generation
                unprocessed_count = Prospect.query.filter(
                    Prospect.campaign_id == campaign.id,
                    Prospect.status.in_(['PENDING', 'DRAFTED', 'NEEDS_FORM_SUBMIT', 'PENDING_FALLBACK_GENERATION'])
                ).count()

                if unprocessed_count == 0:
                    print(f"Expansion Loop: Campaign EXHAUSTED → '{campaign.name}' (all {len(variations)} variations used, intake completed). Marking complete...")
                    campaign.status = 'COMPLETED'
                    replace_keywords.append(campaign.target_keywords)
                    replace_reasons.append(f"'{campaign.name}' (exhausted)")
                    continue

            # ── Check 2: Is this campaign DEAD? (enough outreach, 0% reply, 5-day grace) ──
            # Count email outreach
            total_emails_sent = Email.query.join(Prospect).filter(
                Prospect.campaign_id == campaign.id,
                Email.status.in_(['SENT', 'REPLIED', 'BOUNCED'])
            ).count()

            # Count form outreach
            total_forms_submitted = Prospect.query.filter_by(
                campaign_id=campaign.id, status='FORM_SUBMITTED'
            ).count()

            total_outreach = total_emails_sent + total_forms_submitted

            if total_outreach < 20:
                continue  # Not enough data yet

            # Count replies deduplicated by Prospect
            total_all_replies = Prospect.query.filter(
                Prospect.campaign_id == campaign.id,
                Prospect.status == 'REPLIED'
            ).count()

            if total_all_replies > 0:
                continue  # Campaign is getting replies, it's working

            # ── 5-day grace period: don't kill campaigns too early ──
            first_sent = Email.query.join(Prospect).filter(
                Prospect.campaign_id == campaign.id,
                Email.status.in_(['SENT', 'REPLIED', 'BOUNCED']),
                Email.sent_at != None
            ).order_by(Email.sent_at.asc()).first()

            first_form = Prospect.query.filter(
                Prospect.campaign_id == campaign.id,
                Prospect.status == 'FORM_SUBMITTED'
            ).order_by(Prospect.updated_at.asc()).first()

            # Find the earliest outreach date
            earliest_outreach = None
            if first_sent and first_sent.sent_at:
                earliest_outreach = first_sent.sent_at
            if first_form and first_form.updated_at:
                if earliest_outreach is None or first_form.updated_at < earliest_outreach:
                    earliest_outreach = first_form.updated_at

            if earliest_outreach is None:
                continue

            now_utc = datetime.datetime.now(datetime.timezone.utc)
            if earliest_outreach.tzinfo is None:
                earliest_outreach = earliest_outreach.replace(tzinfo=datetime.timezone.utc)
            days_since_first = (now_utc - earliest_outreach).days
            if days_since_first < 5:
                continue  # Give people time to reply

            # Campaign is dead: 20+ outreach, 0 replies, 5+ days old
            print(f"Expansion Loop: Dead campaign detected → '{campaign.name}' ({total_outreach} outreach, 0 replies, {days_since_first} days). Pausing...")
            campaign.status = 'PAUSED'
            replace_keywords.append(campaign.target_keywords)
            replace_reasons.append(f"'{campaign.name}' (dead — 0 replies after {days_since_first} days)")

        if not replace_keywords:
            db.session.commit()
            return

        db.session.commit()

        # ── Generate replacement campaigns ──
        # Also gather all existing campaign keywords to avoid overlap
        all_campaigns = Campaign.query.all()
        all_existing = [c.target_keywords for c in all_campaigns]
        existing_str = ", ".join([f'"{k}"' for k in all_existing])
        db.session.commit() # Release read lock

        replacement_prompt = f"""
        You are an expert Lead Generation Strategist.

        Our Product Name: {product_name}
        Our Pitch: {product_description}
        Target Audience: {target_audience}

        We already have campaigns with these keywords (DO NOT duplicate): {existing_str}

        The following campaigns need replacement: {', '.join(replace_reasons)}

        YOUR TASK:
        Generate {len(replace_keywords)} NEW Google search queries targeting completely DIFFERENT sub-niches or locations
        that we have NOT tried yet. These should still find our ideal clients but from fresh angles.
        Make sure to vary locations, service types, and industry segments.

        Return STRICTLY as a JSON array of objects with:
        - "name": A short descriptive campaign name
        - "keywords": The exact Google search query
        """

        try:
            response_text = execute_with_gemini_fallback(replacement_prompt)
            if not response_text:
                raise Exception("API Pool returned None")
            import re
            cleaned_json = re.sub(r',(\s*[}\]])', r'\1', response_text)
            if '```json' in cleaned_json:
                cleaned_json = cleaned_json.split('```json')[1].split('```')[0].strip()
            elif '```' in cleaned_json:
                cleaned_json = cleaned_json.split('```')[1].strip()
            replacements = json.loads(cleaned_json)

            for item in replacements:
                if 'name' in item and 'keywords' in item:
                    c = Campaign(
                        name=f"AI Replacement: {item['name']}",
                        target_keywords=item['keywords'],
                        status='ACTIVE'
                    )
                    db.session.add(c)
                    print(f"Expansion Loop: Created replacement campaign → '{item['name']}' ({item['keywords']})")

            db.session.commit()

        except Exception as e:
            print(f"Expansion Loop Error generating replacement campaigns: {e}")
