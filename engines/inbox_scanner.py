import time
import datetime
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from models import db, EmailAccount, Email, Prospect
from events import log_event


def _log(msg, status="INFO"):
    log_event(msg, module="INBOX_SCANNER", status=status)

def _extract_body(payload):
    import base64
    if 'parts' in payload:
        for part in payload['parts']:
            if part['mimeType'] == 'text/plain':
                data = part['body'].get('data')
                if data:
                    return base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
            elif 'parts' in part:
                # recursive for nested multipart/alternative
                for subpart in part['parts']:
                    if subpart['mimeType'] == 'text/plain':
                        data = subpart['body'].get('data')
                        if data:
                            return base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
    elif 'body' in payload and payload['body'].get('data'):
        data = payload['body']['data']
        return base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
    return ""

def start_inbox_scanner(app):
    def daemon():
        while True:
            try:
                with app.app_context():
                    _run_scan_cycle()
            except Exception:
                pass  # Silent error handling

            # Check inbox every 30 minutes (1800 seconds)
            time.sleep(1800)

    import threading
    t = threading.Thread(target=daemon)
    t.daemon = True
    t.start()

def _run_scan_cycle():
    accounts = EmailAccount.query.filter_by(account_type='GMAIL_OAUTH', is_active=True).all()

    for account in accounts:
        try:
            creds = Credentials(
                token=account.oauth_access_token,
                refresh_token=account.oauth_refresh_token,
                token_uri=account.oauth_token_uri,
                client_id=account.oauth_client_id,
                client_secret=account.oauth_client_secret
            )
            service = build('gmail', 'v1', credentials=creds)

            # Find recent unread messages
            results = service.users().messages().list(userId='me', q='is:unread').execute()
            messages = results.get('messages', [])

            for msg in messages:
                try:
                    msg_data = service.users().messages().get(userId='me', id=msg['id'], format='full').execute()
                    headers = msg_data['payload']['headers']

                    sender = ""
                    subject = ""
                    for header in headers:
                        if header['name'] == 'From':
                            sender = header['value']
                        elif header['name'] == 'Subject':
                            subject = header['value']

                    snippet = msg_data.get('snippet', '')

                    # Bounce Detection
                    if 'mailer-daemon' in sender.lower() or 'postmaster' in sender.lower():
                        # Only check emails sent in the last 14 days for bounce matching
                        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)
                        sent_emails = Email.query.filter(
                            Email.status == 'SENT',
                            Email.sent_at >= cutoff
                        ).all()
                        for sent_email in sent_emails:
                            contact_email = sent_email.prospect.contact_email
                            if contact_email and (contact_email.lower() in subject.lower() or contact_email.lower() in snippet.lower()):
                                _log(f"Inbox Scanner: BOUNCE detected for {contact_email}")
                                sent_email.status = 'BOUNCED'
                                sent_email.prospect.status = 'BOUNCED'
                                break  # One bounce per message

                    # Reply Detection
                    else:
                        import re
                        from sqlalchemy import func

                        # Extract exact email and domain from header
                        match = re.search(r'[\w\.-]+@[\w\.-]+', sender)
                        raw_email = match.group(0).lower() if match else sender.lower()
                        sender_username = raw_email.split('@')[0] if '@' in raw_email else ''
                        sender_domain = raw_email.split('@')[-1] if '@' in raw_email else ''

                        # Extract display name from From header: e.g. "Jack Doe" <jack@...>
                        display_name = ""
                        if '<' in sender:
                            display_name = sender.split('<')[0].strip(' "\'')

                        # Ignore automated emails / notifications
                        if sender_username in ['noreply', 'no-reply', 'donotreply', 'notifications', 'mailer', 'mailer-daemon', 'postmaster', 'bounce'] or 'notification' in sender_domain:
                            _log(f"Inbox Scanner: Ignoring automated email from {raw_email}")
                            # Mark message as read and skip
                            service.users().messages().modify(userId='me', id=msg['id'], body={'removeLabelIds': ['UNREAD']}).execute()
                            continue

                        matched_prospect = None

                        # CRITICAL FIX: Include 'EMAILED' in contacted statuses
                        contacted_statuses = [
                            'APPROVED_FOR_EMAIL', 'APPROVED_FOR_FORM', 'QUEUED', 'SENT',
                            'EMAILED', 'FORM_SUBMITTED', 'REPLIED', 'BOUNCED'
                        ]

                        # 1. Try exact email match via DB query (fast, uses index)
                        matched_prospect = Prospect.query.filter(
                            func.lower(Prospect.contact_email) == raw_email,
                            Prospect.status.in_(contacted_statuses)
                        ).first()

                        # 2. Try clean domain match against website URL if no exact match
                        generic_domains = {
                            'gmail.com', 'yahoo.com', 'hotmail.com', 'outlook.com', 'aol.com',
                            'icloud.com', 'me.com', 'mac.com', 'facebook.com', 'instagram.com',
                            'youtube.com', 'linkedin.com', 'twitter.com', 'x.com', 'googlemail.com',
                            'protonmail.com', 'zoho.com', 'live.com', 'msn.com'
                        }
                        is_generic = any(sender_domain == g or sender_domain.endswith('.' + g) for g in generic_domains)

                        def _clean_domain(url):
                            if not url:
                                return ""
                            u = url.lower().strip()
                            u = re.sub(r'^https?://', '', u)
                            u = re.sub(r'^www\.', '', u)
                            return u.split('/')[0].split('?')[0].split(':')[0].strip()

                        def _clean_stem(text):
                            if not text:
                                return ""
                            t = text.lower()
                            t = re.sub(r'\b(llc|inc|corp|corporation|ltd|limited|co|company|agency|services|solutions|group|holdings)\b', '', t)
                            return re.sub(r'[^a-z0-9]', '', t)

                        if not matched_prospect and sender_domain and not is_generic:
                            clean_sdomain = _clean_domain(sender_domain)
                            matched_prospect = Prospect.query.filter(
                                Prospect.website_url.ilike(f'%{clean_sdomain}%'),
                                Prospect.status.in_(contacted_statuses)
                            ).first()

                        # 3. Company Name Stem & Cross-Domain Similarity Matching
                        recent_candidates = None
                        if not matched_prospect:
                            recent_candidates = Prospect.query.filter(
                                Prospect.status.in_(contacted_statuses)
                            ).order_by(Prospect.updated_at.desc()).limit(500).all()

                            sender_sdomain_stem = _clean_stem(sender_domain.split('.')[0] if '.' in sender_domain else sender_domain)
                            sender_display_stem = _clean_stem(display_name)
                            sender_full_context = f"{display_name} {raw_email} {subject}".lower()

                            for cand in recent_candidates:
                                c_stem = _clean_stem(cand.business_name)
                                # Check if company name stem matches sender domain or sender display name
                                if c_stem and len(c_stem) >= 4:
                                    if (sender_sdomain_stem and len(sender_sdomain_stem) >= 4 and (c_stem in sender_sdomain_stem or sender_sdomain_stem in c_stem)) or \
                                       (sender_display_stem and len(sender_display_stem) >= 4 and (c_stem in sender_display_stem or sender_display_stem in c_stem)) or \
                                       (c_stem in sender_full_context):
                                        matched_prospect = cand
                                        break

                                # Check if website domain stem matches sender domain stem
                                if cand.website_url and sender_sdomain_stem and not is_generic:
                                    cand_web_clean = _clean_domain(cand.website_url)
                                    cand_web_stem = _clean_stem(cand_web_clean.split('.')[0] if '.' in cand_web_clean else cand_web_clean)
                                    if len(cand_web_stem) >= 4 and len(sender_sdomain_stem) >= 4:
                                        if cand_web_stem in sender_sdomain_stem or sender_sdomain_stem in cand_web_stem:
                                            matched_prospect = cand
                                            break

                        # 4. Quoted Subject Line or Thread Text Match
                        if not matched_prospect:
                            if recent_candidates is None:
                                recent_candidates = Prospect.query.filter(
                                    Prospect.status.in_(contacted_statuses)
                                ).order_by(Prospect.updated_at.desc()).limit(500).all()

                            combined_text = f"{subject} {snippet}".lower()
                            for cand in recent_candidates:
                                # Check if candidate business name is mentioned in subject/snippet
                                if cand.business_name and len(cand.business_name) >= 5 and cand.business_name.lower() in combined_text:
                                    matched_prospect = cand
                                    break

                                # Check if email subject line was quoted (e.g. "Re: Quick question regarding...")
                                matched_by_subject = False
                                for em in cand.emails:
                                    # Match against the incoming subject only to avoid false positives from body text snippets
                                    if em.subject and len(em.subject) >= 10 and em.subject.lower() in subject.lower():
                                        matched_prospect = cand
                                        matched_by_subject = True
                                        break
                                if matched_by_subject:
                                    break

                        if matched_prospect:
                            _log(f"REPLY matched for {matched_prospect.business_name or matched_prospect.website_url} (from {raw_email})", status="SUCCESS")
                            matched_prospect.status = 'REPLIED'
                            matched_prospect.last_reply_message = _extract_body(msg_data['payload']) or snippet

                            # Update contact email if previously missing
                            if not matched_prospect.contact_email or matched_prospect.contact_email != raw_email:
                                matched_prospect.contact_email = raw_email

                            # Mark all their sent emails as REPLIED and ensure opened_at is set
                            for email in matched_prospect.emails:
                                if email.status in ('SENT', 'QUEUED'):
                                    email.status = 'REPLIED'
                                if not email.opened_at:
                                    email.opened_at = datetime.datetime.now(datetime.timezone.utc)

                    # Mark message as read so we don't process it again
                    service.users().messages().modify(userId='me', id=msg['id'], body={'removeLabelIds': ['UNREAD']}).execute()

                    # Commit changes for this specific message
                    db.session.commit()

                except Exception:
                    # If this specific message fails to save, rollback so we can continue with the next one
                    db.session.rollback()

            # Save refreshed tokens back to DB
            account.oauth_access_token = creds.token
            if creds.refresh_token:
                account.oauth_refresh_token = creds.refresh_token
            db.session.commit()

        except Exception:
            db.session.rollback()
