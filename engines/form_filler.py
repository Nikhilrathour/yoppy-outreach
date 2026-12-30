import json
import time
import re
import threading as _threading
from urllib.parse import urlparse
from models import db, Prospect, Settings, Email
from events import log_event

# Run playwright locally inside this thread
try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
except ImportError:
    sync_playwright = None

from engines.api_pool import execute_with_gemini_fallback


def _log(msg, status="INFO"):
    log_event(msg, module="FORM_FILLER", status=status)


# ─── Phase 1: Smart DOM Extraction ───────────────────────────────────────────

def extract_fields_metadata(page):
    """
    Extract structured field metadata from the live DOM using JS evaluation.
    Returns a list of dicts with tag, type, name, id, placeholder, label,
    required, visible, options, maxLength, and a reliable CSS selector.
    """
    # Try main page first, then frames
    all_fields = _extract_fields_from_context(page)

    for frame in page.frames:
        if frame == page.main_frame:
            continue
        try:
            frame_fields = _extract_fields_from_context(frame)
            # tag frame fields so we know to use frame context later
            for f in frame_fields:
                f['_frame_name'] = frame.name or frame.url
            all_fields.extend(frame_fields)
        except Exception:
            pass

    return all_fields


def _extract_fields_from_context(context):
    """Run JS in a page or frame to extract form field metadata."""
    try:
        fields = context.evaluate("""() => {
            const els = document.querySelectorAll('input, textarea, select, button[type="submit"], input[type="submit"]');
            const results = [];

            for (const el of els) {
                // Skip hidden/honeypot fields
                const style = window.getComputedStyle(el);
                const isVisible = el.offsetParent !== null
                    && style.display !== 'none'
                    && style.visibility !== 'hidden'
                    && style.opacity !== '0'
                    && el.offsetWidth > 0
                    && el.offsetHeight > 0;

                // Skip type=hidden (these are often tokens/honeypots)
                if (el.type === 'hidden') continue;

                // Find label text
                let labelText = '';
                // Check for wrapping label
                const parentLabel = el.closest('label');
                if (parentLabel) {
                    labelText = parentLabel.innerText.replace(el.value || '', '').trim();
                }
                // Check for label[for]
                if (!labelText && el.id) {
                    const forLabel = document.querySelector(`label[for="${el.id}"]`);
                    if (forLabel) labelText = forLabel.innerText.trim();
                }
                // Check aria-label
                if (!labelText) labelText = el.getAttribute('aria-label') || '';
                // Check placeholder as last resort
                if (!labelText) labelText = el.placeholder || '';

                // Build a reliable selector
                let selector = '';
                if (el.id) {
                    selector = '#' + CSS.escape(el.id);
                } else if (el.name) {
                    const tag = el.tagName.toLowerCase();
                    selector = `${tag}[name="${el.name}"]`;
                } else {
                    // Use nth-of-type as fallback
                    const siblings = el.parentElement ?
                        Array.from(el.parentElement.querySelectorAll(el.tagName.toLowerCase())) : [];
                    const idx = siblings.indexOf(el);
                    if (el.parentElement && el.parentElement.id) {
                        selector = `#${CSS.escape(el.parentElement.id)} > ${el.tagName.toLowerCase()}:nth-of-type(${idx + 1})`;
                    }
                }

                // Get options for select elements
                let options = null;
                if (el.tagName === 'SELECT') {
                    options = Array.from(el.options).map(o => ({
                        value: o.value,
                        text: o.text.trim()
                    })).filter(o => o.value !== '');  // skip empty placeholder options
                }

                results.push({
                    tag: el.tagName.toLowerCase(),
                    type: el.type || '',
                    name: el.name || '',
                    id: el.id || '',
                    placeholder: el.placeholder || '',
                    label: labelText,
                    required: el.required || false,
                    visible: isVisible,
                    options: options,
                    maxLength: (el.maxLength > 0 && el.maxLength < 100000) ? el.maxLength : null,
                    selector: selector,
                    currentValue: el.value || '',
                    checked: el.checked || false
                });
            }
            return results;
        }""")
        return fields or []
    except Exception as e:
        _log(f"DOM extraction error: {e}")
        return []


def has_visible_form_fields(fields):
    """Check if there are meaningful visible form fields (not just a search bar)."""
    visible_fields = [f for f in fields if f.get('visible') and f.get('selector')]
    # Need at least a message/textarea field or 3+ input fields to be a real contact form
    has_textarea = any(f['tag'] == 'textarea' for f in visible_fields)
    input_count = sum(1 for f in visible_fields if f['tag'] in ('input', 'textarea') and f['type'] not in ('submit', 'button', 'search'))
    return has_textarea or input_count >= 3


# ─── Phase 1: AI Field Mapping ───────────────────────────────────────────────

def get_field_mapping_from_gemini(fields_metadata, settings, message):
    """
    Send structured field metadata to Gemini and ask it to decide what value
    to fill in each field. The AI does NOT guess selectors — we already have them.
    """
    # Filter to visible fields only
    visible_fields = [f for f in fields_metadata if f.get('visible') and f.get('selector')]

    if not visible_fields:
        return None

    # Build a clean description for AI
    field_descriptions = []
    for i, f in enumerate(visible_fields):
        desc = {
            'index': i,
            'selector': f['selector'],
            'tag': f['tag'],
            'type': f['type'],
            'label': f['label'],
            'placeholder': f.get('placeholder', ''),
            'required': f.get('required', False),
        }
        if f.get('options'):
            desc['options'] = [o['text'] for o in f['options']]
        if f.get('maxLength'):
            desc['maxLength'] = f['maxLength']
        field_descriptions.append(desc)

    prompt = f"""
    You are an expert web form filling assistant. Below is a list of form fields extracted from a contact/inquiry page.
    Your task is to decide what value to fill in each field.

    OUR DETAILS:
    - First Name: {settings.form_first_name or 'John'}
    - Last Name: {settings.form_last_name or 'Doe'}
    - Full Name: {settings.form_first_name or 'John'} {settings.form_last_name or 'Doe'}
    - Email: {settings.form_email or ''}
    - Phone: {settings.form_phone or '555-0199'}
    - Company: {settings.product_name or 'Yoppy'}
    - Our Message: {message[:2000]}

    FORM FIELDS:
    {json.dumps(field_descriptions, indent=2)}

    RULES:
    1. For each field, decide what value to fill based on the label, placeholder, and type.
    2. For text/email/tel inputs: provide the string value to type.
    3. For textarea fields: provide the message text. If there is a maxLength, truncate the message to fit.
    4. For select dropdowns: choose the most appropriate option from the available options. Pick something generic like "General Inquiry" or "Other" if available. Return the option TEXT (not value).
    5. For checkboxes (like consent/agreement): set to true if it seems like a consent or agreement checkbox.
    6. For radio buttons: pick the most appropriate option.
    7. For submit buttons: set action to "click".
    8. If a field looks like a honeypot (hidden, or has suspicious names like "website", "url", "address2"), set action to "skip".
    9. If you don't know what to fill, set action to "skip".

    Return STRICTLY a JSON array where each item has:
    - "index": the field index from the input
    - "action": one of "fill", "select", "check", "click", "skip"
    - "value": the value to fill (string for fill/select, boolean for check, null for click/skip)
    """

    try:
        response_text = execute_with_gemini_fallback(prompt)
        if not response_text:
            return None

        # Clean and parse
        cleaned = re.sub(r',(\s*[\]\}])', r'\1', response_text)
        mapping = json.loads(cleaned)

        # Attach the original field metadata to each mapping entry
        for entry in mapping:
            idx = entry.get('index', -1)
            if 0 <= idx < len(visible_fields):
                entry['field'] = visible_fields[idx]

        return mapping
    except Exception as e:
        _log(f"Gemini field mapping error: {e}")
        return None


# ─── Phase 4: Contact Page Discovery ─────────────────────────────────────────

def detect_captcha(page):
    """Detect common captchas in the page source."""
    try:
        html = page.content().lower()
    except Exception:
        return False

    captcha_indicators = [
        'google.com/recaptcha', 'recaptcha.net',
        'challenges.cloudflare.com/turnstile', 'cf-turnstile',
        'hcaptcha.com',
        'checking if you are a human', 'just a moment...'
    ]
    return any(indicator in html for indicator in captcha_indicators)


def find_contact_form(page, base_url):
    """
    Attempt to find a contact form. First checks the current page,
    then navigates to contact-like pages.
    """
    # Give the page time to render lazy forms / SPAs / Embedded iFrames
    page.wait_for_timeout(3000)

    # Check if there's a usable form on the current page
    fields = extract_fields_metadata(page)
    if has_visible_form_fields(fields):
        return fields

    # Expanded keyword list for finding contact pages
    contact_keywords = [
        'contact', 'get in touch', 'reach us', 'connect',
        'quote', 'request', 'schedule', 'book', 'inquiry',
        'get-started', 'free-consultation', 'get-a-quote',
        'request-info', 'schedule-call', 'about'
    ]

    # Get all links
    try:
        links = page.evaluate("""() => {
            return Array.from(document.querySelectorAll('a')).map(a => ({
                text: (a.innerText || a.textContent || a.getAttribute('aria-label') || a.title || '').toLowerCase().trim(),
                href: a.href
            })).filter(l => l.href && l.href.startsWith('http'));
        }""")
    except Exception:
        return None

    visited_urls = set()
    base_domain = urlparse(base_url).netloc.replace('www.', '')
    current_domain = urlparse(page.url).netloc.replace('www.', '')

    valid_links = []
    for link in links:
        href = link.get('href', '')
        text = link.get('text', '')

        if not href:
            continue

        # Must be same domain
        link_domain = urlparse(href).netloc.replace('www.', '')
        if link_domain != base_domain and link_domain != current_domain and not href.startswith('/'):
            continue

        # Check if link text or href matches contact keywords
        if not any(kw in text or kw in href.lower() for kw in contact_keywords):
            continue

        valid_links.append(link)

    # Sort valid links to prioritize 'contact' pages over others like 'about'
    def score_link(l):
        h = l.get('href', '').lower()
        t = l.get('text', '')
        score = 0
        if 'contact' in h: score -= 10
        if 'contact' in t: score -= 5
        if 'quote' in h or 'quote' in t: score -= 3
        if 'about' in h or 'about' in t: score += 5  # deprioritize about
        return score

    valid_links.sort(key=score_link)

    visited_urls = set()
    links_checked = 0

    for link in valid_links:
        if links_checked >= 3:
            break

        href = link.get('href', '')
        normalized = href.split('#')[0].rstrip('/')
        if normalized in visited_urls:
            continue
        visited_urls.add(normalized)

        try:
            _log(f"Navigating to contact page: {href}")
            page.goto(href, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(3000)

            fields = extract_fields_metadata(page)
            if has_visible_form_fields(fields):
                return fields
            links_checked += 1
        except Exception:
            links_checked += 1
            continue

    # Try checking for modal triggers (buttons with data-toggle, onclick, etc.)
    try:
        page.goto(base_url, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(1000)

        modal_buttons = page.evaluate("""() => {
            const buttons = document.querySelectorAll('button, a.btn, [data-toggle="modal"], [data-bs-toggle="modal"]');
            return Array.from(buttons).map((b, idx) => {
                let selector = null;
                if (b.id) {
                    selector = '#' + CSS.escape(b.id);
                } else {
                    b.setAttribute('data-yoppy-btn', String(idx));
                    selector = `[data-yoppy-btn="${idx}"]`;
                }
                return {
                    text: (b.innerText || b.textContent || '').toLowerCase().trim(),
                    selector: selector
                };
            }).filter(b => {
                const keywords = ['contact', 'quote', 'get started', 'free', 'book', 'schedule', 'inquiry'];
                return keywords.some(k => b.text.includes(k)) && b.selector;
            });
        }""")

        for btn in modal_buttons[:3]:  # Try up to 3 modal triggers
            if btn.get('selector'):
                try:
                    page.click(btn['selector'])
                    page.wait_for_timeout(1500)
                    fields = extract_fields_metadata(page)
                    if has_visible_form_fields(fields):
                        return fields
                except Exception:
                    continue
    except Exception:
        pass

    return None


# ─── Phase 1: Smart Form Filling ─────────────────────────────────────────────

def execute_field_action(page, field, action, value):
    """
    Execute a fill/select/check/click action on a specific field.
    Tries main page first, then all frames.
    """
    selector = field.get('selector')
    if not selector:
        return False

    contexts = [page] + [f for f in page.frames if f != page.main_frame]

    for ctx in contexts:
        try:
            el = ctx.query_selector(selector)
            if not el:
                continue

            if action == 'fill':
                ctx.fill(selector, str(value or ''))
                return True
            elif action == 'select':
                # Try selecting by label text
                try:
                    ctx.select_option(selector, label=str(value))
                    return True
                except Exception:
                    # Try by value
                    try:
                        ctx.select_option(selector, value=str(value))
                        return True
                    except Exception:
                        pass
            elif action == 'check':
                if value:
                    ctx.check(selector)
                else:
                    ctx.uncheck(selector)
                return True
            elif action == 'click':
                ctx.click(selector, timeout=5000)
                return True
        except Exception:
            continue

    _log(f"Could not execute '{action}' on {selector}")
    return False


# ─── Phase 2: Post-Submit Verification ────────────────────────────────────────

def verify_submission(page, original_url):
    """
    After clicking submit, check if the form was actually submitted successfully.
    Returns: 'success', 'error', or 'uncertain'
    """
    time.sleep(3)  # Wait for any redirects or AJAX responses

    try:
        current_url = page.url.lower()
        page_text = page.inner_text('body').lower() if page.query_selector('body') else ''
    except Exception:
        return 'uncertain'

    # Check for URL-based success (redirected to thank-you page)
    success_url_patterns = ['thank', 'success', 'confirmation', 'submitted', 'received']
    if any(p in current_url for p in success_url_patterns) and current_url != original_url.lower():
        return 'success'

    # Check for success text on page
    success_text_patterns = [
        'thank you', 'thanks for', 'message has been sent',
        'form has been submitted', 'we will get back',
        'successfully submitted', 'received your message',
        'we\'ll be in touch', 'submission received',
        'your request has been', 'thanks for reaching out',
        'thanks for contacting', 'message sent'
    ]
    if any(p in page_text for p in success_text_patterns):
        return 'success'

    # Check for error indicators via specific error elements
    try:
        error_els = page.query_selector_all('.error, .field-error, .form-error, [role="alert"], .invalid-feedback, .help-block.error')
        error_text_patterns = [
            'please enter', 'is required', 'invalid email',
            'please fill', 'this field is required',
            'please provide', 'cannot be empty',
            'not a valid'
        ]
        for el in error_els:
            el_text = el.inner_text().lower().strip()
            if el_text and any(p in el_text for p in error_text_patterns):
                return 'error'
    except Exception:
        pass

    # Check if form is still visible with same state (likely didn't submit)
    try:
        fields_after = extract_fields_metadata(page)
        visible_inputs = [f for f in fields_after if f.get('visible') and f['tag'] in ('input', 'textarea')]
        if len(visible_inputs) >= 3:
            # Form still visible — check if values are cleared (success) or still filled (failure)
            filled = sum(1 for f in visible_inputs if f.get('currentValue'))
            if filled == 0:
                return 'success'  # Form cleared itself — likely submitted
            return 'uncertain'
    except Exception:
        pass

    return 'uncertain'


# ─── Main Engine ──────────────────────────────────────────────────────────────

def run_form_filler_sync():
    from flask import current_app
    if sync_playwright is None:
        _log("Playwright is not installed. Please install it using: pip install playwright && playwright install")
        return

    _app = current_app._get_current_object()  # capture app ref for sub-threads
    settings = Settings.query.first()

    candidates = Prospect.query.filter_by(status='APPROVED_FOR_FORM').limit(3).all()
    if not candidates:
        return

    candidate_ids = [p.id for p in candidates]

    # Atomically lock them
    updated_count = Prospect.query.filter(
        Prospect.id.in_(candidate_ids),
        Prospect.status == 'APPROVED_FOR_FORM'
    ).update({'status': 'FORM_PROCESSING'}, synchronize_session=False)

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        _log(f"Database lock error while claiming prospects: {e}")
        return

    if updated_count == 0:
        return

    # Only process the ones we actually claimed
    prospects = Prospect.query.filter(
        Prospect.id.in_(candidate_ids),
        Prospect.status == 'FORM_PROCESSING'
    ).all()

    if not prospects:
        return

    _log(f"Starting Form Filler for {len(prospects)} prospects...")

    # Process each prospect with its own browser instance to prevent
    # a single crash from killing the entire batch.
    # Each prospect runs in a sub-thread with a hard 300s timeout
    # so a hanging website can never freeze the daemon forever.
    PROSPECT_TIMEOUT = 300  # seconds

    for prospect in prospects:
        _log(f"Attempting to fill form for {prospect.business_name} ({prospect.website_url})")

        url = prospect.website_url
        if not url.startswith('http'):
            url = 'https://' + url

        # We run the actual browser work in a sub-thread so we can kill it on timeout
        result_holder = {'status': None, 'error': None, 'form_message': None}

        def _process_prospect(prospect_ref, url_ref, settings_ref, result_ref, app_ref):
            with app_ref.app_context():
              try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        headless=True,
                        chromium_sandbox=True,
                        args=[
                            '--disable-gpu',
                            '--disable-dev-shm-usage',
                            '--disable-extensions',
                        ]
                    )

                    context = browser.new_context(
                        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                    )
                    page = context.new_page()
                    page.set_default_timeout(15000)

                    # Navigate to the site
                    try:
                        page.goto(url_ref, wait_until="domcontentloaded")
                    except PlaywrightTimeoutError:
                        _log("Timeout loading homepage, trying to proceed anyway.")

                    # Check for captcha early
                    if detect_captcha(page):
                        _log(f"Captcha detected for {url_ref}")
                        result_ref['status'] = 'FORM_FAILED_CAPTCHA'
                        return

                    # ── Phase 1: Find the contact form and extract fields ──
                    fields = find_contact_form(page, url_ref)

                    if not fields or not has_visible_form_fields(fields):
                        _log(f"Could not find any form for {url_ref}")
                        result_ref['status'] = 'FORM_FAILED'
                        return

                    # Re-check captcha after navigation
                    if detect_captcha(page):
                        _log(f"Captcha detected on contact page for {url_ref}")
                        result_ref['status'] = 'FORM_FAILED_CAPTCHA'
                        return

                    # Get the approved message from step 1 email or fallback to contact form template
                    message = "Hello, we would love to connect."
                    email_draft = Email.query.filter_by(prospect_id=prospect_ref.id, sequence_step=1).first()
                    if email_draft and email_draft.body:
                        message = email_draft.body
                    elif settings_ref and settings_ref.base_contact_form_template:
                        message = settings_ref.base_contact_form_template

                    # ── AI Field Mapping ──
                    field_mapping = get_field_mapping_from_gemini(fields, settings_ref, message)

                    if not field_mapping:
                        _log(f"Failed to get field mapping from Gemini for {url_ref}")
                        result_ref['status'] = 'FORM_FAILED'
                        return

                    _log(f"Got {len(field_mapping)} field mappings from AI")

                    # ── Execute field actions ──
                    submit_field = None
                    fill_count = 0
                    successful_fills = []

                    for entry in field_mapping:
                        action = entry.get('action', 'skip')
                        value = entry.get('value')
                        field = entry.get('field')

                        if not field or action == 'skip':
                            continue

                        if action == 'click' and field.get('tag') in ('button', 'input') and field.get('type') in ('submit', 'button', ''):
                            submit_field = field
                            continue

                        success = execute_field_action(page, field, action, value)
                        if success:
                            fill_count += 1
                            field_name = field.get('label') or field.get('name') or field.get('selector')
                            successful_fills.append(f"{field_name} = {value}")
                            _log(f"  Filled: {field_name} = {str(value)[:50]}")

                        time.sleep(0.3)

                    if fill_count == 0:
                        _log("No fields were successfully filled.")
                        result_ref['status'] = 'FORM_FAILED'
                        return

                    _log(f"Filled {fill_count} fields successfully. Submitting...")

                    # ── Click submit ──
                    original_url = page.url
                    submitted = False

                    if submit_field:
                        submitted = execute_field_action(page, submit_field, 'click', None)

                    if not submitted:
                        try:
                            submit_selectors = [
                                'button[type="submit"]',
                                'input[type="submit"]',
                                'button:has-text("Submit")',
                                'button:has-text("Send")',
                                'button:has-text("Contact")',
                            ]
                            for sel in submit_selectors:
                                try:
                                    page.click(sel, timeout=2000)
                                    submitted = True
                                    break
                                except Exception:
                                    continue
                        except Exception:
                            pass

                    if submitted:
                        result = verify_submission(page, original_url)

                        filled_fields_text = "Fields Filled:\n"
                        for fill in successful_fills:
                            filled_fields_text += f"- {fill}\n"
                        filled_fields_text += f"\nMessage Sent:\n{message}"

                        if result == 'success':
                            _log(f"Form submitted and VERIFIED for {prospect_ref.business_name}!", status="SUCCESS")
                            result_ref['status'] = 'FORM_SUBMITTED'
                            result_ref['form_message'] = filled_fields_text
                        elif result == 'error':
                            _log(f"Form submission had validation errors for {prospect_ref.business_name}")
                            result_ref['status'] = 'FORM_FAILED'
                        else:
                            _log(f"Form submitted but could not verify for {prospect_ref.business_name}. Marking as submitted.", status="WARNING")
                            result_ref['status'] = 'FORM_SUBMITTED'
                            result_ref['form_message'] = filled_fields_text
                    else:
                        _log("Failed to click submit button.")
                        result_ref['status'] = 'FORM_FAILED'

              except Exception as e:
                error_msg = str(e)
                if 'browser has been closed' in error_msg or 'Target page' in error_msg or 'Connection closed' in error_msg:
                    _log(f"Browser crashed for {url_ref}: {e}. Re-queuing.", status="WARNING")
                    result_ref['status'] = 'APPROVED_FOR_FORM'
                else:
                    _log(f"Unexpected error processing {url_ref}: {e}")
                    result_ref['status'] = 'FORM_FAILED'

        # Run the browser work in a sub-thread so we can kill it on timeout
        import threading
        t = threading.Thread(target=_process_prospect, args=(prospect, url, settings, result_holder, _app))
        t.start()
        t.join(timeout=PROSPECT_TIMEOUT)

        if t.is_alive():
            _log(f"Timeout: Prospect {prospect.business_name} took longer than {PROSPECT_TIMEOUT}s. Moving on.", status="ERROR")
            result_holder['status'] = 'FORM_FAILED_TIMEOUT'

        # Apply the result
        status = result_holder.get('status', 'FORM_FAILED')
        if status == 'FORM_SUBMITTED':
            prospect.status = status
            for email in prospect.emails:
                email.status = 'SKIPPED_PROSPECT_' + status
            if result_holder.get('form_message'):
                prospect.form_submitted_message = result_holder['form_message']
        elif status.startswith('FORM_FAILED'):
            _log(f"Form submission failed ({status}). Routing to email fallback.")
            prospect.status = 'PENDING_FALLBACK_GENERATION'
            for email in prospect.emails:
                email.status = 'SKIPPED_PROSPECT_' + status
        else:
            prospect.status = status
            for email in prospect.emails:
                email.status = 'SKIPPED_PROSPECT_' + status
        db.session.commit()

        # Small gap between prospects to let memory recover
        time.sleep(3)


def start_form_filler_daemon(app):
    import threading

    # Reset any forms stuck in FORM_PROCESSING from a previous crash
    with app.app_context():
        try:
            stuck = Prospect.query.filter_by(status='FORM_PROCESSING').all()
            for p in stuck:
                p.status = 'APPROVED_FOR_FORM'
            if stuck:
                db.session.commit()
                _log(f"Reset {len(stuck)} stuck forms to APPROVED_FOR_FORM.")
        except Exception as e:
            _log(f"Failed to reset stuck forms: {e}")

    def daemon():
        while True:
            time.sleep(30)
            try:
                with app.app_context():
                    run_form_filler_sync()
            except Exception as e:
                _log(f"Form Filler Daemon Error: {e}")

    t = threading.Thread(target=daemon)
    t.daemon = True
    t.start()
    _log("Form Filler Daemon started.")
