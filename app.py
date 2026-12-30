import os
import csv
import hmac
import secrets
import ssl
from pathlib import Path
import io
import re
import datetime
import threading
import base64
import json
import queue
import dns.resolver
from dotenv import load_dotenv
load_dotenv(Path(__file__).with_name(".env"))
from flask import Flask, render_template, request, redirect, url_for, flash, Response, session, send_file, make_response
from events import clients, log_event
from sqlalchemy import func, event
from sqlalchemy.engine import Engine
from models import db, Prospect, Email, Settings, EmailAccount, Campaign
from engines.prospector import run_prospector_mock
from engines.generator import run_generator_gemini
from engines.sender import send_email_via_account
from engines.dispatcher import start_dispatcher
from engines.inbox_scanner import start_inbox_scanner
from engines.strategist import generate_campaigns, run_expansion_loop
from engines.form_filler import start_form_filler_daemon
from engines.autopilot import start_autopilot
from engines.instagram_bot import handle_incoming_instagram_message
from engines.onboarding import analyze_and_setup, analyze_domain_public
from engines.verifier import verify_email_batch, verify_email_detailed
from metrics import get_prospect_metrics, get_dashboard_metrics, calc_rate

from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_SAMESITE="Lax",
    SQLALCHEMY_DATABASE_URI=os.getenv("YOPPY_DATABASE_URI") or "sqlite:///yoppy.db",
    WORKERS_ENABLED=os.getenv("YOPPY_WORKERS", "").lower() in ("1", "true", "yes"),
    ADMIN_PASSWORD=os.getenv("YOPPY_ADMIN_PASSWORD"),
    META_APP_SECRET=os.getenv("META_APP_SECRET"),
    TRUSTED_HOSTS=["localhost", "127.0.0.1", "[::1]"],
)
if app.config["ADMIN_PASSWORD"]:
    app.config["TRUSTED_HOSTS"].extend(
        host.strip() for host in os.getenv("YOPPY_HOSTS", "").split(",") if host.strip()
    )


@app.before_request
def protect_workspace():
    # Public callbacks have their own checks. Never serve local screenshots or dumps.
    if request.endpoint == "static" and request.view_args["filename"] not in {"style.css", "yoppy.svg"}:
        return "Not found", 404
    if request.endpoint in {"track_open", "verify_instagram_webhook", "handle_instagram_webhook"}:
        return
    password = app.config["ADMIN_PASSWORD"]
    if password:
        auth = request.authorization
        if not (auth and auth.type == "basic" and auth.username == "admin"
                and hmac.compare_digest((auth.password or "").encode(), password.encode())):
            return Response("Sign in required", 401, {"WWW-Authenticate": 'Basic realm="Yoppy"'})
    elif request.remote_addr not in {"127.0.0.1", "::1"}:
        return "Local access only", 403
    if request.method == "POST" and request.headers.get("Origin") != request.host_url.rstrip("/"):
        return "A matching Origin header is required", 403


@app.after_request
def protect_responses(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    return response


app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'connect_args': {'timeout': 15}
}
# Increase max payload and form field memory limit to 50 MB for large CSV imports
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024
app.config['MAX_FORM_MEMORY_SIZE'] = 50 * 1024 * 1024

app.jinja_env.filters['from_json'] = json.loads


@app.template_filter("website_link")
def website_link(value):
    url = (value or "").strip()
    if not url or any(ch.isspace() for ch in url):
        return "#"
    if url.lower().startswith(("https://", "http://")):
        return url
    return "#" if ":" in url or url.startswith("/") else "https://" + url


def filter_parse_email_reply(text):
    if not text:
        return {"main": "", "quoted": ""}
    import re
    quote_patterns = [
        r'(?i)\s*On\s+[A-Za-z]{3,},\s+[A-Za-z]{3,}\s+\d+.*?\s+wrote:\s*',
        r'(?i)\s*On\s+.+?\s+wrote:\s*',
        r'(?i)\s*---\s*Original Message\s*---',
        r'(?i)\s*From:\s+.+?\nSent:\s+',
    ]
    main_text = text
    quoted_text = ""
    for pat in quote_patterns:
        match = re.search(pat, main_text)
        if match:
            quoted_text = main_text[match.start():].strip()
            main_text = main_text[:match.start()].strip()
            break

    return {"main": main_text or text, "quoted": quoted_text}

app.jinja_env.filters['parse_email_reply'] = filter_parse_email_reply

def filter_parse_form_submission(text):
    if not text:
        return {"fields": "", "message": ""}
    if "Message Sent:" in text:
        parts = text.split("Message Sent:", 1)
        fields_text = parts[0].replace("Fields Filled:", "").strip()
        return {"fields": fields_text, "message": parts[1].strip()}
    return {"fields": "", "message": text.strip()}

app.jinja_env.filters['parse_form_submission'] = filter_parse_form_submission

@app.context_processor
def inject_global_settings():
    try:
        settings = Settings.query.first()
    except Exception:
        settings = None
    return {'settings': settings}


@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    try:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.close()
    except Exception as e:
        print(f"Failed to set SQLite pragma: {e}")

db.init_app(app)

# Global Engine State Tracker
ENGINE_STATE = {
    'is_running': False
}

def run_engine_async(app_context):
    with app_context:
        try:
            from models import db, Settings, Prospect, Email
            settings = Settings.query.first()
            if app.config["WORKERS_ENABLED"] and settings and settings.autopilot_mode:
                drafted = Prospect.query.filter(Prospect.status.in_(['DRAFTED', 'NEEDS_FORM_SUBMIT'])).all()
                if drafted:
                    from engines.generator import _auto_approve_prospect
                    print(f"Auto-approving {len(drafted)} backlogged prospects...")
                    for p in drafted:
                        _auto_approve_prospect(p, settings)
                    db.session.commit()

            if app.config["WORKERS_ENABLED"]:
                from engines.form_filler import run_form_filler_sync
                run_form_filler_sync()

            # Queue Size Check
            queued_forms = Prospect.query.filter(Prospect.status.in_(['APPROVED_FOR_FORM', 'FORM_PROCESSING'])).count()
            pending_prospects = Prospect.query.filter(Prospect.status.in_(['PENDING_APPROVAL', 'PENDING', 'DRAFTED', 'NEEDS_FORM_SUBMIT'])).count()

            total_queued = queued_forms + pending_prospects
            QUEUE_LIMIT = 50

            if total_queued >= QUEUE_LIMIT:
                print(f"Queue full ({total_queued} items). Skipping Prospector.")
            else:
                from engines.prospector import run_prospector_mock
                run_prospector_mock()

            from engines.generator import run_generator_gemini
            run_generator_gemini()

            # After each engine run, check if any campaigns are dead and replace them
            from engines.strategist import run_expansion_loop
            run_expansion_loop(app.app_context())
        except Exception as e:
            print(f"Background Engine Error: {e}")
        finally:
            ENGINE_STATE['is_running'] = False

def get_settings():
    settings = Settings.query.first()
    if not settings:
        settings = Settings()
        db.session.add(settings)
        db.session.commit()
    return settings

with app.app_context():
    db.create_all()
    # Auto-migrate SQLite schema if new columns are missing
    try:
        from sqlalchemy import text
        with db.engine.connect() as conn:
            columns = [c[1] for c in conn.execute(text("PRAGMA table_info(settings)")).fetchall()]
            if 'outreach_priority' not in columns:
                conn.execute(text("ALTER TABLE settings ADD COLUMN outreach_priority VARCHAR(50) DEFAULT 'email_first'"))
            if 'base_contact_form_template' not in columns:
                conn.execute(text("ALTER TABLE settings ADD COLUMN base_contact_form_template TEXT"))
            conn.commit()
    except Exception as e:
        print(f"Migration error: {e}")
    get_settings() # Ensure settings row exists

if app.config["WORKERS_ENABLED"] and (not app.debug or os.getenv("WERKZEUG_RUN_MAIN") == "true"):
    # Start Dispatcher Daemon
    start_dispatcher(app)

    # Start Form Filler Daemon
    start_form_filler_daemon(app)

    # Start Inbox Scanner Daemon
    start_inbox_scanner(app)

    # Start Autopilot Daemon
    start_autopilot(app)



@app.route('/search')
def search_prospect():
    q = request.args.get('q', '').strip()
    if not q:
        flash("Please enter a domain or URL to search.")
        return redirect(request.referrer or url_for('dashboard'))

    import urllib.parse
    search_domain = q.lower()
    if search_domain.startswith('http'):
        parsed = urllib.parse.urlparse(search_domain)
        search_domain = parsed.netloc
    if search_domain.startswith('www.'):
        search_domain = search_domain[4:]

    search_domain = search_domain.strip('/')

    # 1. Try matching URL domain
    prospect = Prospect.query.filter(Prospect.website_url.ilike(f'%{search_domain}%')).first()

    # 2. Try email domain or business name
    if not prospect:
        prospect = Prospect.query.filter(
            (Prospect.contact_email.ilike(f'%@{search_domain}%')) |
            (Prospect.business_name.ilike(f'%{q}%'))
        ).first()

    if not prospect:
        flash(f"No outreach found for '{q}'.")
        return redirect(request.referrer or url_for('dashboard'))

    return redirect(url_for('prospect_detail', prospect_id=prospect.id))



@app.route('/')
@app.route('/dashboard')
def dashboard():
    today = datetime.datetime.now(datetime.timezone.utc).date()
    metrics = get_dashboard_metrics(today)
    metrics['pitch_sent_rate'] = calc_rate(metrics['total_dispatched'], metrics['prospects_found'])
    accounts = EmailAccount.query.all()
    metrics['total_daily_limit'] = sum([acc.daily_limit for acc in accounts]) if accounts else 50


    # Recent active pipeline activity (exclude rejected and failed forms to keep dashboard clean)
    excluded_statuses = ['REJECTED', 'REJECTED_COMPETITOR', 'REJECTED_LOW_INTENT', 'FORM_FAILED', 'FORM_FAILED_CAPTCHA', 'PENDING_FALLBACK_GENERATION']
    recent_prospects = Prospect.query.filter(~Prospect.status.in_(excluded_statuses)).order_by(Prospect.intent_score.desc(), Prospect.updated_at.desc()).limit(8).all()
    settings = Settings.query.first()

    from events import AUTOPILOT_STATE
    import time
    ap_state = dict(AUTOPILOT_STATE)
    if ap_state.get("next_cycle_epoch"):
        ap_state["seconds_remaining"] = max(0, int(ap_state["next_cycle_epoch"] - time.time()))
    else:
        ap_state["seconds_remaining"] = 0

    return render_template('dashboard.html', metrics=metrics, recent_prospects=recent_prospects, engine_running=ENGINE_STATE['is_running'], settings=settings, autopilot_state=ap_state)

@app.route('/analytics')
def analytics():
    # ── Conversion Funnel ──
    metrics = get_prospect_metrics()

    funnel = {
        'prospects': metrics['total_prospects'],
        'outreach': metrics['contacted'],
        'emails_sent': metrics['emails_contacted'],
        'forms_submitted': metrics['forms_submitted'],
        'opened': metrics['opened'],
        'replied': metrics['replied'],
        'form_replied': metrics['form_replied'],
        'email_replied': metrics['email_replied'],
        'bounced': metrics['bounced'],
        'bounced_post_send': metrics['bounced_post_send'],
        'pre_send_caught': metrics['pre_send_caught'],
        'outreach_rate': metrics['outreach_rate'],
        'open_rate': metrics['open_rate'],
        'reply_rate': metrics['reply_rate'],
        'form_reply_rate': metrics['form_reply_rate'],
        'email_reply_rate': metrics['email_reply_rate'],
        'bounce_rate': metrics['bounce_rate'],
        'step_opened_to_reply_rate': metrics['step_opened_to_reply_rate'],
    }

    # ── Daily Outreach Chart (Last 30 days) ──
    thirty_days_ago = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)

    # Emails sent per day
    daily_emails_raw = db.session.query(
        func.date(Email.sent_at),
        func.count(Email.id)
    ).filter(
        Email.sent_at >= thirty_days_ago,
        Email.status.in_(['SENT', 'REPLIED', 'BOUNCED'])
    ).group_by(func.date(Email.sent_at)).all()

    # Forms submitted per day
    daily_forms_raw = db.session.query(
        func.date(Prospect.updated_at),
        func.count(Prospect.id)
    ).filter(
        Prospect.updated_at >= thirty_days_ago,
        (Prospect.status == 'FORM_SUBMITTED') | (Prospect.form_submitted_message != None)
    ).group_by(func.date(Prospect.updated_at)).all()

    # Build daily data for chart (last 30 days, fill gaps with 0)
    email_by_day = {str(row[0]): row[1] for row in daily_emails_raw}
    form_by_day = {str(row[0]): row[1] for row in daily_forms_raw}

    chart_labels = []
    chart_emails = []
    chart_forms = []
    for i in range(30):
        day = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=29 - i)).date()
        day_str = str(day)
        chart_labels.append(day.strftime('%b %d'))
        chart_emails.append(email_by_day.get(day_str, 0))
        chart_forms.append(form_by_day.get(day_str, 0))

    chart_data = {
        'labels': chart_labels,
        'emails': chart_emails,
        'forms': chart_forms,
    }

    # ── Campaign Breakdown (Prospect-based deduplicated) ──
    campaigns = Campaign.query.all()
    campaign_stats = []
    for campaign in campaigns:
        c_prospects = Prospect.query.filter(
            Prospect.campaign_id == campaign.id,
            ~Prospect.status.like('REJECTED%')
        ).count()
        c_sent = Prospect.query.filter(
            Prospect.campaign_id == campaign.id,
            (Prospect.status == 'EMAILED') | Prospect.emails.any(Email.sent_at != None)
        ).count()
        c_forms = Prospect.query.filter(
            Prospect.campaign_id == campaign.id,
            (Prospect.status == 'FORM_SUBMITTED') | (Prospect.form_submitted_message != None)
        ).count()
        c_total_outreach = Prospect.query.filter(
            Prospect.campaign_id == campaign.id,
            (Prospect.status.in_(['EMAILED', 'FORM_SUBMITTED', 'REPLIED'])) |
            (Prospect.form_submitted_message != None) |
            Prospect.emails.any(Email.sent_at != None)
        ).count()
        c_opened = Prospect.query.filter(
            Prospect.campaign_id == campaign.id,
            (Prospect.status == 'REPLIED') | Prospect.emails.any(Email.opened_at != None) | Prospect.emails.any(Email.status == 'REPLIED')
        ).count()
        c_replied = Prospect.query.filter_by(campaign_id=campaign.id, status='REPLIED').count()
        c_bounced = Prospect.query.filter(
            Prospect.campaign_id == campaign.id,
            Prospect.status == 'BOUNCED',
            Prospect.emails.any(Email.sent_at != None)
        ).count()
        if c_replied > c_opened:
            c_opened = c_replied
        c_reply_rate = calc_rate(c_replied, c_total_outreach)

        campaign_stats.append({
            'name': campaign.name,
            'id': campaign.id,
            'status': campaign.status,
            'prospects': c_prospects,
            'sent': c_sent,
            'forms': c_forms,
            'opened': c_opened,
            'replied': c_replied,
            'bounced': c_bounced,
            'reply_rate': c_reply_rate,
        })

    # ── Top Performers (Replied prospects) ──
    replied_prospects = Prospect.query.filter(Prospect.status == 'REPLIED').order_by(Prospect.updated_at.desc()).limit(10).all()

    return render_template('analytics.html',
        funnel=funnel,
        chart_data=chart_data,
        campaign_stats=campaign_stats,
        replied_prospects=replied_prospects,
    )

def spreadsheet_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@app.route('/api/export_csv')
@app.route('/api/export_qualified_csv')
def export_csv():

    filter_type = request.args.get('filter', '').strip().lower()
    qualified_only = (
        request.path.endswith('/export_qualified_csv') or
        request.args.get('qualified_only', '').strip().lower() in ('1', 'true', 'yes') or
        request.args.get('only_qualified', '').strip().lower() in ('1', 'true', 'yes') or
        filter_type == 'qualified'
    )
    campaign_id = request.args.get('campaign_id', type=int)

    query = Prospect.query
    if campaign_id:
        query = query.filter(Prospect.campaign_id == campaign_id)

    if qualified_only:
        rejected_statuses = ['REJECTED', 'REJECTED_COMPETITOR', 'REJECTED_LOW_INTENT', 'REJECTED_NO_CONTACT_METHOD']
        query = query.filter(
            ~Prospect.status.in_(rejected_statuses),
            ~Prospect.status.like('REJECTED%')
        )

    if qualified_only:
        prospects = query.order_by(Prospect.intent_score.desc(), Prospect.created_at.desc()).all()
    else:
        prospects = query.order_by(Prospect.created_at.desc()).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        'Business Name', 'Website', 'Contact Email', 'Phone Number', 'Address', 'Campaign',
        'Status', 'Intent Score', 'Source', 'Matched Keyword',
        'Research Brief', 'Created Date', 'Last Updated'
    ])

    for p in prospects:
        writer.writerow(map(spreadsheet_cell, [
            p.business_name or '',
            p.website_url or '',
            p.contact_email or '',
            p.phone_number or '',
            p.address or '',
            p.campaign.name if p.campaign else '',
            p.status,
            p.intent_score if p.intent_score is not None else '',
            p.source or '',
            p.matched_keyword or '',
            p.research_brief or '',
            p.created_at.strftime('%Y-%m-%d %H:%M') if p.created_at else '',
            p.updated_at.strftime('%Y-%m-%d %H:%M') if p.updated_at else '',
        ]))

    output.seek(0)
    today_str = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')
    file_prefix = 'yoppy_qualified_prospects' if qualified_only else 'yoppy_prospects'
    if campaign_id:
        file_prefix += f'_campaign_{campaign_id}'

    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8-sig')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'{file_prefix}_{today_str}.csv'
    )



@app.route('/leads')
def leads():
    return redirect(url_for('campaigns'))

def run_generator_async(app_context):
    with app_context:
        try:
            run_generator_gemini()
        except Exception as e:
            print(f"Background Generator Error: {e}")

@app.route('/api/run_generator', methods=['POST'])
def run_generator():
    thread = threading.Thread(target=run_generator_async, args=(app.app_context(),))
    thread.daemon = True
    thread.start()
    flash("AI Generator started in the background! Emails will appear in the Review tab.")
    return redirect(request.referrer or url_for('campaigns'))

def run_prospector_async(app_context):
    with app_context:
        try:
            run_prospector_mock()
        except Exception as e:
            print(f"Background Prospector Error: {e}")

@app.route('/api/run_prospector', methods=['POST'])
def run_prospector():
    thread = threading.Thread(target=run_prospector_async, args=(app.app_context(),))
    thread.daemon = True
    thread.start()
    flash("Prospector started! It will scrape new leads for active campaigns in the background.")
    return redirect(request.referrer or url_for('campaigns'))

@app.route('/api/prospect/<int:prospect_id>/retry', methods=['POST'])
def retry_prospect(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    if prospect:
        prospect.status = 'PENDING'
        db.session.commit()
        flash(f"Prospect '{prospect.business_name or prospect.website_url}' reset to PENDING and will be retried.")
    return redirect(request.referrer or url_for('campaigns'))

@app.route('/api/onboard', methods=['POST'])
def onboard_website():
    url = request.json.get('url') if request.is_json else request.form.get('url')
    if not url:
        return {"success": False, "error": "URL is required."}, 400

    result = analyze_and_setup(app.app_context(), url)

    if app.config["WORKERS_ENABLED"] and result.get('success'):
        # Automatically start the background engine to prospect and generate
        if not ENGINE_STATE['is_running']:
            ENGINE_STATE['is_running'] = True
            thread = threading.Thread(target=run_engine_async, args=(app.app_context(),))
            thread.daemon = True
            thread.start()

    return result

@app.route('/api/analyze-domain-public', methods=['POST'])
def analyze_domain_public_endpoint():
    url = request.json.get('url') if request.is_json else request.form.get('url')
    if not url:
        return {"success": False, "error": "URL is required."}, 400

    result = analyze_domain_public(url)
    return result

@app.route('/api/analyze-stage', methods=['POST'])
def analyze_stage_endpoint():
    url = request.json.get('url') if request.is_json else request.form.get('url')
    stage = request.json.get('stage')
    context = request.json.get('context', {})
    if not url or not stage:
        return {"success": False, "error": "URL and stage are required."}, 400

    from engines.onboarding import analyze_domain_stage
    result = analyze_domain_stage(url, stage, context)
    return result

@app.route('/api/run_engine', methods=['POST'])
def run_engine():
    active_campaigns = Campaign.query.filter_by(status='ACTIVE').all()
    if not active_campaigns:
        flash("Please create an active Campaign before running the engine.")
        return redirect(url_for('campaigns'))

    if ENGINE_STATE['is_running']:
        flash("Engine is already running in the background!")
        return redirect(url_for('dashboard'))

    ENGINE_STATE['is_running'] = True

    thread = threading.Thread(target=run_engine_async, args=(app.app_context(),))
    thread.daemon = True # Allows app to shutdown even if thread is running
    thread.start()

    flash("Engine started in the background! Refresh the dashboard to watch your numbers climb.")
    return redirect(url_for('dashboard'))

@app.route('/campaigns/<int:campaign_id>')
def campaign_manage(campaign_id):
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        return redirect(url_for('campaigns'))

    # All prospects in this campaign
    all_prospects = Prospect.query.filter_by(campaign_id=campaign_id).order_by(Prospect.updated_at.desc()).all()

    # Review queues
    draft_prospects = [p for p in all_prospects if p.status == 'DRAFTED']
    form_prospects = [p for p in all_prospects if p.status == 'NEEDS_FORM_SUBMIT']

    # Analytics
    metrics = get_prospect_metrics(campaign_id=campaign_id)

    stats = {
        'total_sent': metrics['contacted'],
        'open_rate': metrics['open_rate'],
        'reply_rate': metrics['reply_rate'],
        'bounce_rate': metrics['bounce_rate'],
        'forms_submitted': metrics['forms_submitted']
    }

    return render_template('campaign_workspace.html', campaign=campaign, all_prospects=all_prospects, draft_prospects=draft_prospects, form_prospects=form_prospects, stats=stats)

@app.route('/setup', methods=['GET', 'POST'])
def setup():
    settings = get_settings()

    if request.method == 'POST':
        settings.website_domain = request.form.get('website_domain')
        settings.target_country = request.form.get('target_country') or 'us'
        settings.call_to_action_type = request.form.get('call_to_action_type') or 'email_reply'
        settings.call_to_action_url = request.form.get('call_to_action_url')
        settings.product_description = request.form.get('product_description')
        settings.product_name = request.form.get('product_name')
        settings.target_audience = request.form.get('target_audience')
        for field in ("gemini_api_key", "serper_api_key", "hunter_api_key", "meta_verify_token"):
            value = request.form.get(field, "").strip()
            if value:
                setattr(settings, field, value)
            elif request.form.get("clear_" + field):
                setattr(settings, field, None)
        settings.base_email_template = request.form.get('base_email_template')

        settings.form_first_name = request.form.get('form_first_name')
        settings.form_last_name = request.form.get('form_last_name')
        settings.form_email = request.form.get('form_email')
        settings.form_phone = request.form.get('form_phone')
        settings.base_contact_form_template = request.form.get('base_contact_form_template')

        # Outreach Channel Priority & Form-Only Synchronization
        priority = request.form.get('outreach_priority') or 'email_first'
        is_form_only_checked = request.form.get('form_only_mode') == 'on'
        if is_form_only_checked or priority == 'form_only':
            settings.form_only_mode = True
            settings.outreach_priority = 'form_only'
        else:
            settings.form_only_mode = False
            settings.outreach_priority = priority

        # Autopilot settings
        if app.config["WORKERS_ENABLED"]:
            settings.autopilot_mode = request.form.get('autopilot_mode') == 'on'
        try:
            settings.autopilot_interval_minutes = max(1, int(request.form.get('autopilot_interval_minutes', 15)))
        except (ValueError, TypeError):
            settings.autopilot_interval_minutes = 15

        db.session.commit()
        flash("Setup saved successfully.")
        return redirect(url_for('setup'))

    return render_template('setup.html', settings=settings)

@app.route('/campaigns')
def campaigns():
    campaigns_list = Campaign.query.order_by(Campaign.created_at.desc()).all()

    for c in campaigns_list:
        metrics = get_prospect_metrics(campaign_id=c.id)

        c.total_found = metrics['total_found']
        c.total_rejected = metrics['total_rejected']
        c.total_qualified = metrics['total_prospects']
        c.forms_submitted = metrics['forms_submitted']

    return render_template('campaigns.html', campaigns=campaigns_list)

@app.route('/campaigns/new', methods=['POST'])
def new_campaign():
    name = request.form.get('name')
    keywords = request.form.get('target_keywords')
    data_source = request.form.get('data_source', 'BOTH')
    if name and keywords:
        c = Campaign(name=name, target_keywords=keywords, data_source=data_source)
        db.session.add(c)
        db.session.commit()
        flash("Campaign created!")
        return redirect(url_for('campaign_manage', campaign_id=c.id))
    return redirect(url_for('campaigns'))

def contact_rows(data):
    reader = csv.reader(io.StringIO(data.lstrip("\ufeff"), newline=""), strict=True)
    return (row for row in reader if any(field.strip() for field in row))


@app.post("/api/csv/preview")
def preview_csv():
    rows = contact_rows(request.get_data(as_text=True))
    try:
        headers = next(rows)
        preview = []
        count = 0
        for count, row in enumerate(rows, 1):
            if count <= 5:
                preview.append(row)
        if count:
            return {"headers": headers, "rows": preview, "count": count}
    except (StopIteration, csv.Error):
        pass
    return {"error": "Choose a valid CSV with column names and at least one contact."}, 400


@app.route('/campaigns/<int:campaign_id>/import_csv', methods=['POST'])
def import_csv(campaign_id):
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        flash("Campaign not found.")
        return redirect(url_for('campaigns'))

    destination = url_for('campaign_manage', campaign_id=campaign_id)
    rows = contact_rows(request.form.get("csv_data", ""))
    try:
        headers = next(rows)
        mapping = json.loads(request.form.get("column_mapping", "{}"))
        fields = {"email", "business_name", "first_name", "website_url", "phone"}
        if not isinstance(mapping, dict) or "email" not in mapping.values():
            raise ValueError
        indices = {str(i) for i in range(len(headers))}
        if any(key not in indices or field not in fields for key, field in mapping.items()):
            raise ValueError
        if len(set(mapping.values())) != len(mapping):
            raise ValueError
    except (TypeError, ValueError, StopIteration, csv.Error):
        flash("Map the email column and select each field at most once.")
        return redirect(destination)

    seen = {address.casefold() for address, in db.session.query(Prospect.contact_email)
            .filter_by(campaign_id=campaign_id) if address}
    imported = skipped = 0
    try:
        for row in rows:
            contact = {field: row[int(i)].strip() for i, field in mapping.items() if int(i) < len(row)}
            email = contact.get("email", "")
            if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+", email) or email.casefold() in seen:
                skipped += 1
                continue
            seen.add(email.casefold())
            db.session.add(Prospect(
                campaign_id=campaign_id, contact_email=email,
                business_name=contact.get("business_name") or contact.get("first_name"),
                website_url=contact.get("website_url"), phone_number=contact.get("phone"),
                source="CSV_IMPORT", status="PENDING",
            ))
            imported += 1
    except csv.Error:
        db.session.rollback()
        flash("Malformed CSV. No contacts imported.")
        return redirect(destination)
    db.session.commit()
    flash(f"Imported {imported} contacts. Skipped {skipped} duplicates or invalid addresses.")
    return redirect(destination)


@app.route('/campaigns/auto-generate', methods=['POST'])
def auto_generate_campaigns():
    try:
        count = generate_campaigns(app.app_context())
        flash(f"AI Strategist successfully created {count} new targeted campaigns!")
    except Exception as e:
        flash(f"Error generating campaigns: {str(e)}")
    return redirect(url_for('campaigns'))

@app.route('/campaigns/<int:campaign_id>/toggle', methods=['POST'])
def toggle_campaign(campaign_id):
    c = db.session.get(Campaign, campaign_id)
    if c:
        c.status = 'PAUSED' if c.status == 'ACTIVE' else 'ACTIVE'
        db.session.commit()
        flash(f"Campaign {c.status}!")
    return redirect(url_for('campaigns'))

@app.route('/campaigns/<int:campaign_id>/delete', methods=['POST'])
def delete_campaign(campaign_id):
    c = db.session.get(Campaign, campaign_id)
    if c:
        db.session.delete(c)
        db.session.commit()
        flash("Campaign deleted.")
    return redirect(url_for('campaigns'))

@app.route('/accounts', methods=['GET', 'POST'])
def accounts():
    if request.method == 'POST':
        account = EmailAccount(
            email_address=request.form.get('email_address'),
            smtp_server=request.form.get('smtp_server'),
            smtp_port=int(request.form.get('smtp_port', 587)),
            smtp_username=request.form.get('smtp_username'),
            smtp_password=request.form.get('smtp_password')
        )
        db.session.add(account)
        db.session.commit()
        flash("Email account added successfully!")
        return redirect(url_for('accounts'))

    all_accounts = EmailAccount.query.all()

    twenty_four_hours_ago = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)
    for acc in all_accounts:
        acc.sent_last_24h = Email.query.filter(
            Email.sender_account_id == acc.id,
            Email.sent_at >= twenty_four_hours_ago
        ).count()

    client_secret_exists = os.path.exists('client_secret.json')

    from models import InstagramAccount
    ig_accounts = InstagramAccount.query.all()

    return render_template('accounts.html', accounts=all_accounts, ig_accounts=ig_accounts, client_secret_exists=client_secret_exists)

@app.route('/accounts/instagram/add', methods=['POST'])
def add_instagram_account():
    from models import InstagramAccount
    account = InstagramAccount(
        account_name=request.form.get('account_name'),
        page_id=request.form.get('page_id'),
        instagram_business_account_id=request.form.get('instagram_business_account_id'),
        access_token=request.form.get('access_token')
    )
    db.session.add(account)
    db.session.commit()
    flash("Instagram account added successfully!")
    return redirect(url_for('accounts'))

@app.route('/accounts/instagram/<int:account_id>/delete', methods=['POST'])
def delete_instagram_account(account_id):
    from models import InstagramAccount
    account = InstagramAccount.query.get_or_404(account_id)
    db.session.delete(account)
    db.session.commit()
    return redirect(url_for('accounts'))

@app.route('/accounts/<int:account_id>/test', methods=['POST'])
def test_account(account_id):
    import smtplib
    account = db.session.get(EmailAccount, account_id)
    if not account:
        flash("Account not found.")
        return redirect(url_for('accounts'))

    if account.account_type == 'SMTP':
        try:
            if account.smtp_port == 465:
                server = smtplib.SMTP_SSL(account.smtp_server, account.smtp_port, timeout=10, context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(account.smtp_server, account.smtp_port, timeout=10)
                server.starttls(context=ssl.create_default_context())
            server.login(account.smtp_username, account.smtp_password)

            from email.message import EmailMessage
            settings = get_settings()
            recipient_email = settings.form_email if (settings and settings.form_email) else account.email_address
            msg = EmailMessage()
            msg.set_content("Hello! This is a test email to verify your SMTP connection is working correctly.")
            msg['Subject'] = 'SMTP Connection Test'
            msg['From'] = account.email_address
            msg['To'] = recipient_email

            server.send_message(msg)
            server.quit()
            flash(f"Connection successful! A test email was sent to {recipient_email} from {account.email_address}.")
        except Exception as e:
            flash(f"Connection failed for {account.email_address}: {str(e)}")
    else:
        if account.oauth_access_token:
            try:
                from google.oauth2.credentials import Credentials
                from googleapiclient.discovery import build
                from email.mime.text import MIMEText
                import base64

                creds = Credentials(
                    token=account.oauth_access_token,
                    refresh_token=account.oauth_refresh_token,
                    token_uri=account.oauth_token_uri,
                    client_id=account.oauth_client_id,
                    client_secret=account.oauth_client_secret
                )
                service = build('gmail', 'v1', credentials=creds)

                settings = get_settings()
                recipient_email = settings.form_email if (settings and settings.form_email) else account.email_address
                msg = MIMEText("Hello! This is a test email to verify your Google OAuth connection is working correctly.")
                msg['To'] = recipient_email
                msg['From'] = account.email_address
                msg['Subject'] = 'Google OAuth Connection Test'

                raw_message = base64.urlsafe_b64encode(msg.as_bytes()).decode()
                service.users().messages().send(userId="me", body={'raw': raw_message}).execute()

                flash(f"Connection successful! A test email was sent to {recipient_email} from {account.email_address} via Google OAuth.")
            except Exception as e:
                flash(f"Google OAuth connection failed for {account.email_address}: {str(e)}")
        else:
            flash(f"OAuth setup incomplete for {account.email_address}.")

    return redirect(url_for('accounts'))

@app.route('/oauth/google/login')
def google_login():
    if not os.path.exists('client_secret.json'):
        flash("client_secret.json not found! Please place it beside app.py.")
        return redirect(url_for('accounts'))

    flow = Flow.from_client_secrets_file(
        'client_secret.json',
        scopes=['https://www.googleapis.com/auth/gmail.send', 'https://www.googleapis.com/auth/gmail.modify', 'openid', 'https://www.googleapis.com/auth/userinfo.email'],
        redirect_uri=url_for('google_callback', _external=True)
    )
    auth_url, state = flow.authorization_url(prompt='consent', access_type='offline')
    session['oauth_state'] = state
    if hasattr(flow, 'code_verifier'):
        session['code_verifier'] = flow.code_verifier
    return redirect(auth_url)

@app.route('/oauth/google/callback')
def google_callback():
    if not os.path.exists('client_secret.json'):
        return redirect(url_for('accounts'))

    state = session.pop('oauth_state', None)
    if not state or state != request.args.get("state"):
        return "Invalid OAuth state", 400

    flow = Flow.from_client_secrets_file(
        'client_secret.json',
        scopes=['https://www.googleapis.com/auth/gmail.send', 'https://www.googleapis.com/auth/gmail.modify', 'openid', 'https://www.googleapis.com/auth/userinfo.email'],
        state=state,
        redirect_uri=url_for('google_callback', _external=True)
    )

    code = request.args.get("code")
    if not code or request.args.get("error"):
        flash("Google authorization was cancelled or incomplete.")
        return redirect(url_for("accounts"))
    kwargs = {"code": code, "timeout": 30}
    code_verifier = session.pop('code_verifier', None)
    if code_verifier:
        kwargs['code_verifier'] = code_verifier

    flow.fetch_token(**kwargs)
    credentials = flow.credentials

    service = build('oauth2', 'v2', credentials=credentials)
    user_info = service.userinfo().get().execute()
    email_address = user_info.get('email')

    if not email_address:
        flash("Could not fetch email address from Google.")
        return redirect(url_for('accounts'))

    account = EmailAccount.query.filter_by(email_address=email_address).first()
    if not account:
        account = EmailAccount(email_address=email_address)
        db.session.add(account)

    account.account_type = 'GMAIL_OAUTH'
    account.oauth_access_token = credentials.token
    account.oauth_refresh_token = credentials.refresh_token
    account.oauth_token_uri = credentials.token_uri
    account.oauth_client_id = credentials.client_id
    account.oauth_client_secret = credentials.client_secret

    db.session.commit()
    flash(f"Successfully connected {email_address} via Gmail OAuth!")
    return redirect(url_for('accounts'))

@app.route('/accounts/<int:account_id>/toggle', methods=['POST'])
def toggle_account(account_id):
    account = EmailAccount.query.get_or_404(account_id)
    account.is_active = not account.is_active
    db.session.commit()
    return redirect(url_for('accounts'))

@app.route('/accounts/<int:account_id>/delete', methods=['POST'])
def delete_account(account_id):
    account = EmailAccount.query.get_or_404(account_id)
    db.session.delete(account)
    db.session.commit()
    return redirect(url_for('accounts'))

# ── INSTAGRAM WEBHOOKS ──

@app.route('/webhook/instagram', methods=['GET'])
def verify_instagram_webhook():
    """Verify webhook subscription with Meta."""
    settings = get_settings()
    verify_token = settings.meta_verify_token
    if not verify_token or not app.config["META_APP_SECRET"]:
        return "Webhook disabled", 403

    mode = request.args.get('hub.mode')
    token = request.args.get('hub.verify_token')
    challenge = request.args.get('hub.challenge')

    if mode and token:
        if mode == 'subscribe' and challenge and hmac.compare_digest(token.encode(), verify_token.encode()):
            print("WEBHOOK_VERIFIED")
            return challenge, 200
        else:
            return "Forbidden", 403
    return "OK", 200

@app.route('/webhook/instagram', methods=['POST'])
def handle_instagram_webhook():
    """Authenticate the unmodified request body before processing messages."""
    secret = app.config["META_APP_SECRET"]
    if not secret or not get_settings().meta_verify_token:
        return "Webhook disabled", 403
    signature = "sha256=" + hmac.digest(secret.encode(), request.get_data(), "sha256").hex()
    if not hmac.compare_digest(signature.encode(), request.headers.get("X-Hub-Signature-256", "").encode()):
        return "Invalid signature", 403
    data = request.json

    if data and data.get("object") == "instagram":
        for entry in data.get("entry", []):
            ig_account_id_from_meta = entry.get("id") # The Instagram Business Account ID

            # Find which internal account this belongs to
            from models import InstagramAccount
            account = InstagramAccount.query.filter_by(instagram_business_account_id=ig_account_id_from_meta).first()
            if not account:
                # Fallback: maybe it's the page_id
                account = InstagramAccount.query.filter_by(page_id=ig_account_id_from_meta).first()

            if not account:
                continue

            for messaging_event in entry.get("messaging", []):
                sender_id = messaging_event.get("sender", {}).get("id")
                recipient_id = messaging_event.get("recipient", {}).get("id")

                if "message" in messaging_event:
                    text = messaging_event["message"].get("text")
                    message_id = messaging_event["message"].get("mid")

                    if text:
                        # Offload to background thread to avoid blocking webhook acknowledgment
                        thread = threading.Thread(
                            target=handle_incoming_instagram_message,
                            args=(app, account.id, sender_id, recipient_id, text, message_id)
                        )
                        thread.daemon = True
                        thread.start()

        return "EVENT_RECEIVED", 200
    return "Not Found", 404

_mx_cache = {}  # domain -> bool cache (avoids repeated DNS lookups)

def has_valid_mx_record(email):
    """Check if the email domain has a valid MX record. Results are cached in memory."""
    try:
        domain = email.split('@')[1].lower()
    except IndexError:
        return False

    if domain in _mx_cache:
        return _mx_cache[domain]

    try:
        records = dns.resolver.resolve(domain, 'MX')
        valid = len(records) > 0
    except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN, dns.exception.Timeout, Exception):
        valid = False

    _mx_cache[domain] = valid
    return valid

@app.route('/api/approve_sequence/<int:prospect_id>', methods=['POST'])
def approve_sequence(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    if not prospect:
        return redirect(url_for('campaigns'))

    # Check if we are approving for email
    is_email_outreach = prospect.status != 'NEEDS_FORM_SUBMIT' and prospect.contact_email

    if is_email_outreach and not has_valid_mx_record(prospect.contact_email):
        prospect.status = 'BOUNCED'
        for email in prospect.emails:
            email.status = 'BOUNCED'
        db.session.commit()
        flash(f"Skipped: The domain for {prospect.contact_email} does not have a valid mail server (MX record missing).")
        return redirect(url_for('campaign_manage', campaign_id=prospect.campaign_id))

    for email in prospect.emails:
        # Get the edited subject and body from the form
        new_subject = request.form.get(f'subject_{email.sequence_step}')
        new_body = request.form.get(f'body_{email.sequence_step}')

        if new_subject and new_body:
            email.subject = new_subject
            email.body = new_body
            email.status = 'QUEUED' # New status for Phase 2 Dispatcher

            # For Phase 1, just set scheduled_for basic delays
            now = datetime.datetime.now(datetime.UTC)
            if email.sequence_step == 1:
                email.scheduled_for = now
            elif email.sequence_step == 2:
                email.scheduled_for = now + datetime.timedelta(days=3)
            elif email.sequence_step == 3:
                email.scheduled_for = now + datetime.timedelta(days=7)

    settings = Settings.query.first()
    if is_email_outreach and settings and not settings.form_only_mode:
        prospect.status = 'APPROVED_FOR_EMAIL'
    else:
        prospect.status = 'APPROVED_FOR_FORM'

    db.session.commit()

    flash("Sequence approved and queued for sending!")
    return redirect(url_for('campaign_manage', campaign_id=prospect.campaign_id))

@app.route('/api/reject_sequence/<int:prospect_id>', methods=['POST'])
def reject_sequence(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    campaign_id = None
    if prospect:
        campaign_id = prospect.campaign_id
        prospect.status = 'REJECTED'
        db.session.commit()
        flash("Sequence rejected and trashed.")
    if campaign_id:
        return redirect(url_for('campaign_manage', campaign_id=campaign_id))
    return redirect(url_for('campaigns'))

@app.route('/api/campaign/<int:campaign_id>/bulk_action', methods=['POST'])
def bulk_campaign_action(campaign_id):
    action = request.form.get('action')
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        return redirect(url_for('campaigns'))

    prospects = Prospect.query.filter_by(campaign_id=campaign_id).filter(Prospect.status.in_(['DRAFTED', 'NEEDS_FORM_SUBMIT'])).all()
    count = 0

    for prospect in prospects:
        if action == 'approve':
            for email in prospect.emails:
                email.status = 'QUEUED'
                now = datetime.datetime.now(datetime.UTC)
                if email.sequence_step == 1:
                    email.scheduled_for = now
                elif email.sequence_step == 2:
                    email.scheduled_for = now + datetime.timedelta(days=3)
                elif email.sequence_step == 3:
                    email.scheduled_for = now + datetime.timedelta(days=7)
            settings = Settings.query.first()
            if prospect.status == 'NEEDS_FORM_SUBMIT' or not prospect.contact_email or (settings and settings.form_only_mode):
                prospect.status = 'APPROVED_FOR_FORM'
            else:
                if not has_valid_mx_record(prospect.contact_email):
                    prospect.status = 'BOUNCED'
                    for email in prospect.emails:
                        email.status = 'BOUNCED'
                else:
                    prospect.status = 'APPROVED_FOR_EMAIL'
        elif action == 'reject':
            prospect.status = 'REJECTED'
        count += 1

    db.session.commit()
    flash(f"Successfully {action}d {count} sequences.")
    return redirect(url_for('campaign_manage', campaign_id=campaign_id))

@app.route('/api/pause_sequence/<int:prospect_id>', methods=['POST'])
def pause_sequence(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    if prospect:
        prospect.status = 'PAUSED'
        db.session.commit()
        flash("Sequence paused. No further follow-ups will be sent.")
    return redirect(request.referrer or url_for('campaigns'))

@app.route('/api/prospect/<int:prospect_id>/draft_fallback_email', methods=['POST'])
def draft_fallback_email(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    if prospect and prospect.status == 'FORM_SUBMITTED' and prospect.contact_email:
        prospect.status = 'PENDING_FALLBACK_GENERATION'
        db.session.commit()
        # Trigger the generator in the background
        thread = threading.Thread(target=run_generator_async, args=(app.app_context(),))
        thread.daemon = True
        thread.start()
        flash(f"Generating fallback email sequence for {prospect.business_name}...")
    return redirect(request.referrer or url_for('campaigns'))
@app.route('/inbox')
def inbox():
    prospects = Prospect.query.filter_by(status='REPLIED').order_by(Prospect.updated_at.desc()).all()
    email_accounts = EmailAccount.query.filter_by(is_active=True).all()
    selected_id = request.args.get('selected', type=int)
    return render_template('inbox.html', prospects=prospects, email_accounts=email_accounts, selected_id=selected_id)

@app.route('/api/inbox/generate_reply/<int:prospect_id>', methods=['POST'])
def generate_inbox_reply(prospect_id):
    from engines.api_pool import execute_with_gemini_fallback
    prospect = db.session.get(Prospect, prospect_id)
    settings = Settings.query.first()

    if not prospect or not prospect.last_reply_message:
        return {"success": False, "error": "No reply message found."}, 400

    import re
    clean_reply = re.sub(r'<[^>]+>', ' ', prospect.last_reply_message)
    clean_reply = ' '.join(clean_reply.split())

    orig_pitch = ""
    if prospect.form_submitted_message:
        orig_pitch = prospect.form_submitted_message
    elif prospect.emails:
        for em in prospect.emails:
            if em.body:
                orig_pitch = em.body
                break

    prompt = f"""
    You are a sales professional representing {settings.product_name}.
    Product context: {settings.product_description}
    Target audience: {settings.target_audience}

    You reached out to {prospect.business_name} with this initial message:
    "{orig_pitch[:600] if orig_pitch else 'Initial inquiry regarding services.'}"

    They replied with the following message:
    "{clean_reply}"

    Write a concise, professional, and persuasive reply addressing their message directly.
    Do NOT include subject lines, just the body of the email. Keep it under 150 words.
    """

    reply = execute_with_gemini_fallback(prompt, response_mime_type="text/plain")
    if not reply:
        return {"success": False, "error": "AI failed to generate response."}, 500

    return {"success": True, "reply": reply.strip()}

@app.route('/api/inbox/reply/<int:prospect_id>', methods=['POST'])
def send_manual_reply(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    reply_body = request.form.get('reply_body')
    account_id = request.form.get('account_id')

    if prospect and reply_body and prospect.contact_email:
        account = None
        if account_id:
            try:
                account = db.session.get(EmailAccount, int(account_id))
            except Exception:
                account = None
        if not account and prospect.emails and prospect.emails[0].sender_account:
            account = prospect.emails[0].sender_account
        if not account:
            account = EmailAccount.query.filter_by(is_active=True).first()

        if account:
            orig_subj = "Following up"
            if prospect.emails:
                for em in prospect.emails:
                    if em.subject:
                        orig_subj = em.subject
                        break
            subj = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"

            email = Email(
                prospect_id=prospect.id,
                sender_account_id=account.id,
                subject=subj,
                body=reply_body,
                sequence_step=99,
                status='PENDING_APPROVAL'
            )
            db.session.add(email)
            db.session.commit()

            success = send_email_via_account(email, account)
            if success:
                email.status = 'SENT'
                email.sent_at = datetime.datetime.now(datetime.timezone.utc)
                db.session.commit()
                flash("Reply sent successfully!")
            else:
                email.status = 'FAILED'
                db.session.commit()
                flash("Failed to send reply.", "error")
        else:
            flash("No active email account found to send from.", "error")

    return redirect(url_for('inbox', selected=prospect_id))


@app.route('/prospect/<int:prospect_id>')
def prospect_detail(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    if not prospect:
        flash("Prospect not found.")
        return redirect(url_for('campaigns'))

    # For draft statuses, redirect to campaign review page
    if prospect.status in ['DRAFTED', 'NEEDS_FORM_SUBMIT', 'PENDING_APPROVAL'] and prospect.campaign_id:
        return redirect(url_for('campaign_manage', campaign_id=prospect.campaign_id) + f'#prospect-{prospect.id}')

    return render_template('prospect_detail.html', prospect=prospect, settings=get_settings())

@app.route('/track/open/<int:email_id>.gif')
def track_open(email_id):
    email = db.session.get(Email, email_id) if os.getenv("TRACKING_BASE_URL") else None
    if email and not email.opened_at:
        email.opened_at = datetime.datetime.now(datetime.timezone.utc)
        db.session.commit()
        if email.prospect:
            log_event(f"Email opened by {email.prospect.contact_email or email.prospect.business_name}", module="TRACKING", status="SUCCESS")

    # Return a 1x1 transparent GIF with anti-caching headers
    gif_data = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
    response = make_response(send_file(io.BytesIO(gif_data), mimetype='image/gif'))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response
@app.route('/api/stream_logs')
def stream_logs():
    def event_stream():
        from events import recent_events
        # Replay recent events so newly opened tabs immediately see recent activity
        for past_event in list(recent_events):
            yield f"data: {past_event}\n\n"

        q = queue.Queue(maxsize=50)
        clients.append(q)
        try:
            while True:
                try:
                    msg = q.get(timeout=15)
                    yield f"data: {msg}\n\n"
                except queue.Empty:
                    yield f"data: {{\"status\": \"KEEPALIVE\"}}\n\n"
        except GeneratorExit:
            pass
        finally:
            if q in clients:
                clients.remove(q)
    return Response(event_stream(), mimetype="text/event-stream")



@app.route('/api/prospect/<int:prospect_id>/rewrite_pitch', methods=['POST'])
def rewrite_pitch(prospect_id):
    from engines.api_pool import execute_with_gemini_fallback
    prospect = db.session.get(Prospect, prospect_id)
    if not prospect:
        return {"success": False, "error": "Prospect not found."}, 404

    data = request.json or request.form
    tone = data.get('tone', 'direct')
    step = int(data.get('step', 1))

    settings = get_settings()
    b_name = prospect.business_name or prospect.website_url or 'your company'

    tone_instructions = {
        'direct': "Tone: Direct, punchy, concise, no fluff. Straight to the value proposition.",
        'casual': "Tone: Friendly, conversational, peer-to-peer founder voice. Warm and approachable.",
        'exec': "Tone: Formal, executive, authoritative, consultative language suitable for C-level leaders."
    }

    prompt = f"""
    You are an elite B2B sales copywriter writing cold outreach to {b_name}.
    Rewrite Outreach Step {step} for the following prospect in a {tone.upper()} style.

    Target Company: {b_name}
    Website: {prospect.website_url or 'N/A'}
    Research Findings / Context: {prospect.research_brief or (prospect.scraped_content[:1000] if prospect.scraped_content else 'Active business')}
    Our Offering: We scout and connect them with high-intent commercial clients seeking their exact services.

    {tone_instructions.get(tone, tone_instructions['direct'])}

    CRITICAL RULES:
    - Return a JSON object with keys: "subject" and "body"
    - Subject line: 2-4 words, natural, lowercase/conversational. NEVER use "leads", "guaranteed", "scale".
    - Body: 50-80 words maximum.
    - NEVER say "is impressive", "impressed by", "I hope you are well", "I came across your website".
    - NEVER lecture the company or describe what they do in the third person (e.g. NEVER say "{b_name} specializes in X"). Speak directly to them ("your team", "you") or jump straight into the buyer pipeline.
    - NEVER pitch "our autonomous engine", "AI software", or "streamline your sales workflow". Pitch CLIENTS and PIPELINE.
    - NEVER say "I would love to show you".
    - NEVER write an email address inside the body text.
    - CTA must be a low-friction offer to share 2-3 specific accounts/data for free, NOT asking for a 15-min call.
    - Sign off simply with: Best,\n{settings.form_first_name.strip() if (settings and settings.form_first_name) else '[Your Name]'}
    """

    try:
        raw_res = execute_with_gemini_fallback(prompt, response_mime_type="application/json")
        if raw_res:
            res_json = json.loads(raw_res)
            subj = res_json.get('subject', '')
            body = res_json.get('body', '')

            target_email = None
            for em in prospect.emails:
                if em.sequence_step == step:
                    target_email = em
                    break

            if target_email:
                target_email.subject = subj
                target_email.body = body
                db.session.commit()
            elif step == 0:
                prospect.form_submitted_message = body
                db.session.commit()

            return {"success": True, "subject": subj, "body": body, "step": step, "tone": tone}
    except Exception as e:
        print(f"Rewrite Pitch Error: {e}")

    return {"success": False, "error": "Could not rewrite pitch at this time."}, 500

@app.route('/api/prospect/<int:prospect_id>/switch_channel', methods=['POST'])
def switch_channel(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    if not prospect:
        return {"success": False, "error": "Prospect not found."}, 404

    if prospect.status in ('DRAFTED', 'PENDING_APPROVAL'):
        # Switch to form mode
        prospect.status = 'NEEDS_FORM_SUBMIT'
        channel = 'form'
    elif prospect.status == 'NEEDS_FORM_SUBMIT':
        # Switch to email mode (only if they have an email)
        if prospect.contact_email:
            prospect.status = 'DRAFTED'
            channel = 'email'
        else:
            return {"success": False, "error": "No email available for this prospect."}, 400
    else:
        return {"success": False, "error": f"Cannot switch channel in {prospect.status} status."}, 400

    db.session.commit()
    return {"success": True, "channel": channel, "status": prospect.status}

@app.route('/api/settings/toggle_autopilot', methods=['POST'])
def toggle_autopilot_endpoint():
    settings = get_settings()
    if not app.config["WORKERS_ENABLED"]:
        return {"success": False, "error": "Start with YOPPY_WORKERS=1 to use autopilot."}, 409
    settings.autopilot_mode = not settings.autopilot_mode
    db.session.commit()
    from events import update_autopilot_state
    if not settings.autopilot_mode:
        update_autopilot_state("PAUSED", "Automation paused by user")
    else:
        update_autopilot_state("RUNNING", "Resuming automated cycle...")
    return {"success": True, "autopilot_mode": settings.autopilot_mode}

@app.route('/api/autopilot/status')
def get_autopilot_status():
    from events import AUTOPILOT_STATE
    import time
    data = dict(AUTOPILOT_STATE)
    if data.get("next_cycle_epoch"):
        data["seconds_remaining"] = max(0, int(data["next_cycle_epoch"] - time.time()))
    else:
        data["seconds_remaining"] = 0
    return data

@app.route('/api/prospect/<int:prospect_id>/quick_approve', methods=['POST'])
def quick_approve_prospect(prospect_id):
    prospect = db.session.get(Prospect, prospect_id)
    if not prospect:
        return {"success": False, "error": "Prospect not found"}, 404

    settings = get_settings()
    is_email = prospect.status != 'NEEDS_FORM_SUBMIT' and prospect.contact_email and not settings.form_only_mode

    if is_email:
        if not has_valid_mx_record(prospect.contact_email):
            prospect.status = 'BOUNCED'
            for email in prospect.emails:
                email.status = 'BOUNCED'
            db.session.commit()
            return {"success": False, "status": "BOUNCED", "error": "Invalid MX server"}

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
    else:
        prospect.status = 'APPROVED_FOR_FORM'

    db.session.commit()
    return {"success": True, "prospect_id": prospect.id, "status": prospect.status}


# ==========================================
# BULK EMAIL VERIFICATION SUITE ROUTES
# ==========================================

@app.route('/verifier')
def email_verifier_page():
    """Standalone Bulk Email Verification Suite page."""
    campaigns = Campaign.query.order_by(Campaign.created_at.desc()).all()
    return render_template('verifier.html', campaigns=campaigns)

@app.route('/api/verify/bulk', methods=['POST'])
def api_verify_bulk():
    """API endpoint to run concurrent batch email verification."""
    data = request.get_json(silent=True) or {}
    raw_emails = data.get('emails', [])

    if isinstance(raw_emails, str):
        raw_emails = [e.strip() for e in re.split(r'[\r\n,;]+', raw_emails) if e.strip()]

    if not raw_emails:
        return {"success": False, "error": "No email addresses provided."}, 400

    check_smtp = bool(data.get('check_smtp', False))
    batch_result = verify_email_batch(raw_emails, max_workers=20, check_smtp=check_smtp)
    return {"success": True, "counts": batch_result['counts'], "results": batch_result['results']}

@app.route('/campaigns/<int:campaign_id>/bulk_verify_emails', methods=['POST'])
def bulk_verify_campaign_emails(campaign_id):
    """1-Click in-campaign scrub: verifies all pending/review candidate emails and marks invalid ones as BOUNCED."""
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        flash("Campaign not found.")
        return redirect(url_for('campaigns'))

    prospects = Prospect.query.filter(
        Prospect.campaign_id == campaign_id,
        Prospect.contact_email.isnot(None),
        Prospect.contact_email != '',
        Prospect.status.in_(['PENDING', 'NEEDS_APPROVAL', 'APPROVED_FOR_EMAIL'])
    ).all()

    if not prospects:
        flash("No candidate emails found to verify in this campaign.")
        return redirect(url_for('campaign_manage', campaign_id=campaign_id))

    email_to_prospects = {}
    for p in prospects:
        em = p.contact_email.strip().lower()
        if em not in email_to_prospects:
            email_to_prospects[em] = []
        email_to_prospects[em].append(p)

    batch_result = verify_email_batch(list(email_to_prospects.keys()), max_workers=20)

    valid_count = 0
    bounced_count = 0

    for item in batch_result['results']:
        em = item['email'].strip().lower()
        plist = email_to_prospects.get(em, [])
        is_deliv = item['deliverable']

        for p in plist:
            if is_deliv:
                valid_count += 1
            else:
                p.status = 'BOUNCED'
                for email_seq in p.emails:
                    email_seq.status = 'BOUNCED'
                bounced_count += 1

    db.session.commit()
    flash(f"Scrubbed {len(prospects)} campaign prospects: {valid_count} deliverable, {bounced_count} flagged as BOUNCED (invalid/dead domains).")
    return redirect(url_for('campaign_manage', campaign_id=campaign_id))

@app.route('/api/verify/import_to_campaign', methods=['POST'])
def api_verify_import_to_campaign():
    """Import verified deliverable contacts directly into a selected campaign."""
    data = request.get_json(silent=True) or {}
    campaign_id = data.get('campaign_id')
    contacts = data.get('contacts', [])

    if not campaign_id or not contacts:
        return {"success": False, "error": "Missing campaign ID or contacts list."}, 400

    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        return {"success": False, "error": "Campaign not found."}, 404

    imported = 0
    skipped = 0

    for c in contacts:
        email = (c.get('email') if isinstance(c, dict) else str(c)).strip()
        if not email:
            skipped += 1
            continue

        existing = Prospect.query.filter_by(campaign_id=campaign_id, contact_email=email).first()
        if existing:
            skipped += 1
            continue

        business_name = c.get('business_name', '') if isinstance(c, dict) else ''
        website_url = c.get('website_url', '') if isinstance(c, dict) else ''

        domain_part = email.split('@')[1] if '@' in email else ''
        default_name = email.split('@')[0].capitalize()

        p = Prospect(
            campaign_id=campaign_id,
            contact_email=email,
            business_name=business_name or default_name,
            website_url=website_url or (f"https://{domain_part}" if domain_part else None),
            source='VERIFIED_IMPORT',
            status='PENDING'
        )
        db.session.add(p)
        imported += 1

    db.session.commit()
    return {"success": True, "imported": imported, "skipped": skipped, "campaign_id": campaign_id}


if __name__ == '__main__':
    app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=False)
