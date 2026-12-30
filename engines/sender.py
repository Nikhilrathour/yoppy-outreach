import smtplib
import ssl
import os
from html import escape
import base64
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from models import Settings
from events import log_event
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build


def _log(msg, status="INFO"):
    log_event(msg, module="SENDER", status=status)


def _build_email_message(email_obj, account):
    """Build a MIMEMultipart email with tracking pixel, Reply-To, and List-Unsubscribe headers."""
    msg = MIMEMultipart()
    msg['From'] = account.email_address
    msg['To'] = email_obj.prospect.contact_email
    msg['Subject'] = email_obj.subject
    msg['Reply-To'] = account.email_address

    # List-Unsubscribe header improves deliverability with Gmail/Outlook
    settings = Settings.query.first()

    base_url = os.getenv("TRACKING_BASE_URL", "").strip().rstrip("/")

    msg['List-Unsubscribe'] = f'<mailto:{account.email_address}?subject=unsubscribe>'

    # Build HTML body with tracking pixel
    if any(tag in email_obj.body.lower() for tag in ['<html', '<body', '<div', '<p>', '<br']):
        html_body = email_obj.body
    else:
        html_body = email_obj.body.replace('\n', '<br>')

    if base_url.startswith("https://"):
        html_body += f'<img src="{escape(base_url)}/track/open/{email_obj.id}.gif" width="1" height="1" alt="" />'

    msg.attach(MIMEText(html_body, 'html'))
    return msg, settings, base_url


def send_email_via_account(email_obj, account):

    if account.account_type == 'GMAIL_OAUTH':
        try:
            creds = Credentials(
                token=account.oauth_access_token,
                refresh_token=account.oauth_refresh_token,
                token_uri=account.oauth_token_uri,
                client_id=account.oauth_client_id,
                client_secret=account.oauth_client_secret
            )
            service = build('gmail', 'v1', credentials=creds)
            msg, settings, base_url = _build_email_message(email_obj, account)

            raw_message = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            service.users().messages().send(userId="me", body={'raw': raw_message}).execute()

            # Save the refreshed tokens back to DB if they changed
            account.oauth_access_token = creds.token
            account.oauth_refresh_token = creds.refresh_token
            return True
        except Exception as e:
            err_str = str(e)
            _log(f"Gmail API Error for {account.email_address}: {e}", status="ERROR")
            if 'invalid_grant' in err_str or 'Token has been expired or revoked' in err_str:
                _log(f"Gmail Account {account.email_address} token expired/revoked. Automatically deactivating account.", status="ERROR")
                account.is_active = False
            return False

    else:
        try:
            msg, settings, base_url = _build_email_message(email_obj, account)

            port = int(account.smtp_port) if account.smtp_port else 587

            if port == 465:
                server = smtplib.SMTP_SSL(account.smtp_server, port, timeout=20, context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(account.smtp_server, port, timeout=20)
                server.starttls(context=ssl.create_default_context())

            server.login(account.smtp_username, account.smtp_password)
            server.send_message(msg)
            server.quit()
            return True
        except Exception as e:
            err_str = str(e)
            _log(f"SMTP Error for {account.email_address}: {e}", status="ERROR")
            if 'Authentication' in err_str or 'auth' in err_str.lower():
                _log(f"SMTP Account {account.email_address} authentication failed. Deactivating account.", status="ERROR")
                account.is_active = False
            return False
