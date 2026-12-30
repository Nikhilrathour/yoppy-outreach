import os
import requests
import datetime
from models import db, InstagramAccount, InstagramMessage, Settings
from events import log_event
from engines.api_pool import execute_with_gemini_fallback

def _log(msg, status="INFO"):
    log_event(msg, module="INSTAGRAM", status=status)

def send_instagram_message(page_access_token, recipient_id, message_text):
    """Send a message using the Meta Graph API."""
    url = f"https://graph.facebook.com/v19.0/me/messages"
    headers = {"Authorization": f"Bearer {page_access_token}"}
    payload = {
        "recipient": {
            "id": recipient_id
        },
        "message": {
            "text": message_text
        }
    }

    response = requests.post(url, headers=headers, json=payload, timeout=15, allow_redirects=False)
    if response.status_code != 200:
        _log(f"Failed to send Instagram message: {response.text}", status="ERROR")
        return False
    return True

def handle_incoming_instagram_message(app, ig_account_id, sender_id, recipient_id, text, message_id):
    """Process an incoming DM, save it, generate an AI reply, and send it."""
    with app.app_context():
        account = db.session.get(InstagramAccount, ig_account_id)
        if not account or not account.is_active:
            _log(f"Instagram account {ig_account_id} not found or inactive.", status="WARNING")
            return

        settings = Settings.query.first()

        # Save inbound message
        inbound_msg = InstagramMessage(
            instagram_account_id=account.id,
            sender_id=sender_id,
            recipient_id=recipient_id,
            message_text=text,
            direction="INBOUND",
            message_id=message_id
        )
        db.session.add(inbound_msg)
        db.session.commit()

        _log(f"Received Instagram DM from {sender_id}: {text[:50]}...", status="INFO")

        if not app.config["WORKERS_ENABLED"]:
            return

        # Fetch conversation history (last 10 messages)
        history = InstagramMessage.query.filter_by(
            instagram_account_id=account.id,
            sender_id=sender_id
        ).order_by(InstagramMessage.timestamp.desc()).limit(10).all()

        history.reverse()

        history_str = ""
        for msg in history:
            role = "User" if msg.direction == "INBOUND" else "AI"
            history_str += f"{role}: {msg.message_text}\n"

        # Generate reply using Gemini
        prompt = f"""
        You are managing the Instagram Direct Messages for a business.
        Keep your replies short, friendly, conversational, and tailored to Instagram (feel free to use an emoji or two, but don't overdo it).
        Do NOT write an email. Do NOT include a subject line or formal sign-off.

        --- BUSINESS CONTEXT ---
        Product Name: {settings.product_name or 'Our Solution'}
        Core Service: {settings.product_description or 'We help businesses grow.'}

        --- CONVERSATION HISTORY ---
        {history_str}

        Please provide ONLY the text for the next AI response.
        """

        try:
            reply_text = execute_with_gemini_fallback(prompt, response_mime_type="text/plain")
            if reply_text:
                reply_text = reply_text.strip()

                # Send back to Instagram
                success = send_instagram_message(account.access_token, sender_id, reply_text)

                if success:
                    # Save outbound message
                    outbound_msg = InstagramMessage(
                        instagram_account_id=account.id,
                        sender_id=sender_id, # We keep sender_id as the user's ID to group the conversation
                        recipient_id=account.instagram_business_account_id or account.page_id,
                        message_text=reply_text,
                        direction="OUTBOUND"
                    )
                    db.session.add(outbound_msg)
                    db.session.commit()
                    _log(f"Replied to Instagram DM from {sender_id}.", status="SUCCESS")
                else:
                    _log("Failed to send AI reply via Graph API.", status="ERROR")
        except Exception as e:
            _log(f"Error generating Instagram reply: {str(e)}", status="ERROR")
