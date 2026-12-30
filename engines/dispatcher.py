import time
import random
import datetime
from models import db, Email, EmailAccount
from engines.sender import send_email_via_account
from events import log_event

def _log(msg, status="INFO"):
    log_event(msg, module="DISPATCHER", status=status)

def start_dispatcher(app):
    """
    Runs in a continuous background loop.
    Wakes up every 60 seconds to check for queued emails.
    """
    # Reset any emails stuck in PROCESSING from a previous crash/restart
    with app.app_context():
        try:
            stuck_count = Email.query.filter_by(status='PROCESSING').update({'status': 'QUEUED'}, synchronize_session=False)
            if stuck_count:
                db.session.commit()
                _log(f"Recovered {stuck_count} emails stuck in PROCESSING back to QUEUED.", status="WARNING")
        except Exception as e:
            _log(f"Error resetting stuck PROCESSING emails: {e}", status="ERROR")

    def daemon():
        while True:
            delay_to_sleep = 60  # Default check interval
            try:
                with app.app_context():
                    sleep_request = _run_dispatch_cycle()
                    if sleep_request > 0:
                        delay_to_sleep = sleep_request
                    elif sleep_request == -1:
                        # Processed something but no long sleep needed, check next immediately
                        delay_to_sleep = 0
            except Exception as e:
                _log(f"Error: {e}", status="ERROR")
                delay_to_sleep = 60

            if delay_to_sleep > 0:
                time.sleep(delay_to_sleep)

    import threading
    t = threading.Thread(target=daemon)
    t.daemon = True
    t.start()
    _log("Daemon started.")

def _run_dispatch_cycle():
    now = datetime.datetime.now(datetime.timezone.utc)
    today = now.date()

    from models import Settings
    settings = Settings.query.first()
    if settings and settings.form_only_mode:
        # Silently sleep so we don't spam the log every 60s
        return 60

    # Auto-unstick any emails that have been in PROCESSING
    try:
        stuck_emails = Email.query.filter_by(status='PROCESSING').update({'status': 'QUEUED'}, synchronize_session=False)
        if stuck_emails:
            db.session.commit()
            _log(f"Auto-recovered {stuck_emails} stuck PROCESSING emails to QUEUED.", status="WARNING")
    except Exception:
        pass

    candidate = Email.query.filter(
        Email.status == 'QUEUED',
        Email.scheduled_for <= now
    ).order_by(Email.scheduled_for.asc()).first()

    if not candidate:
        return 0 # Nothing to send right now, signal to sleep default 60s

    updated_count = Email.query.filter(
        Email.id == candidate.id,
        Email.status == 'QUEUED'
    ).update({'status': 'PROCESSING'}, synchronize_session=False)

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        _log(f"Database lock error while claiming email: {e}")
        return 0

    if updated_count == 0:
        return -1 # Someone else claimed it, check next immediately

    email = Email.query.get(candidate.id)

    # Safeguard: Sequence Pausing / Emergency Brake
    # Step 1 requires APPROVED_FOR_EMAIL. Steps 2 & 3 require EMAILED (step 1 already sent).
    # Always block: REPLIED, BOUNCED, PAUSED, REJECTED, FORM_*, etc.
    allowed_statuses = {'APPROVED_FOR_EMAIL'}
    if email.sequence_step > 1:
        allowed_statuses.add('EMAILED')

    if email.prospect.status not in allowed_statuses:
        _log(f"Safeguard: Skipping Email {email.id} (Step {email.sequence_step}) because Prospect status is {email.prospect.status}")
        email.status = f"SKIPPED_PROSPECT_{email.prospect.status}"
        db.session.commit()
        return -1 # Processed (skipped) an email, check next immediately

    # Find available email accounts, ordered by usage for Round-Robin
    accounts = EmailAccount.query.filter_by(is_active=True).order_by(EmailAccount.emails_sent_today.asc()).all()
    if not accounts:
        _log("Warning: No active email accounts found to send mail.", status="WARNING")
        # Re-queue email so it is not stuck in PROCESSING
        email.status = 'QUEUED'
        db.session.commit()
        return 0

    # Try active accounts with available capacity
    sent_successfully = False
    for account in accounts:
        # Reset daily limits if a new day
        if account.last_sent_date != today:
            account.emails_sent_today = 0
            account.last_sent_date = today

        if account.emails_sent_today >= account.daily_limit:
            continue

        _log(f"Sending Email {email.id} (Step {email.sequence_step}) via {account.email_address}")
        success = send_email_via_account(email, account)

        if success:
            email.status = 'SENT'
            email.sent_at = now
            email.sender_account_id = account.id
            if email.sequence_step == 1:
                email.prospect.status = 'EMAILED'
            account.emails_sent_today += 1
            db.session.commit()

            delay = random.randint(60, 180)
            _log(f"Success! Next send in {delay} seconds...", status="SUCCESS")
            return delay
        else:
            db.session.commit()
            _log(f"Send failed via {account.email_address}. Trying next available account...", status="WARNING")
            continue

    # If all accounts failed or hit daily limits
    email.status = 'QUEUED'
    email.scheduled_for = now + datetime.timedelta(minutes=15)
    db.session.commit()
    _log(f"Could not dispatch Email {email.id} via any account. Rescheduled in 15 minutes.", status="WARNING")
    return 60
