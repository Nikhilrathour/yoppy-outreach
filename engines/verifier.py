import re
import smtplib
import socket
import ssl
import dns.resolver
from concurrent.futures import ThreadPoolExecutor, as_completed

def _log(msg):
    print(f"[VERIFIER] {msg}")

# Cache MX records to avoid repeated DNS queries for the same domain
_mx_cache = {}

# Common disposable & temporary email domains
DISPOSABLE_DOMAINS = {
    'mailinator.com', 'yopmail.com', 'tempmail.com', '10minutemail.com', 'guerrillamail.com',
    'sharklasers.com', 'throwawaymail.com', 'getairmail.com', 'dispostable.com', 'temp-mail.org',
    'fakeinbox.com', 'burnermail.io', 'inboxkitten.com', 'trashmail.com', 'generator.email',
    'mohmal.com', 'emailondeck.com', 'crazymailing.com', 'mytemp.email', 'tempinbox.com',
    'nada.ltd', 'dropmail.me', 'getnada.com', 'abcvg.com', 'armyspy.com', 'cuvox.de',
    'dayrep.com', 'fleckens.hu', 'gustr.com', 'jourrapide.com', 'rhyta.com', 'superrito.com',
    'teleworm.us', 'einrot.com'
}

# Role-based mailbox prefixes
ROLE_PREFIXES = {
    'admin', 'administrator', 'support', 'help', 'info', 'sales', 'marketing', 'contact',
    'billing', 'finance', 'accounting', 'careers', 'jobs', 'hr', 'legal', 'compliance',
    'office', 'team', 'press', 'media', 'general', 'inquires', 'inquiries', 'feedback',
    'privacy', 'security', 'abuse', 'webmaster', 'postmaster', 'hostmaster', 'service'
}

EMAIL_REGEX = re.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$"
)

def get_mx_record(domain):
    """Get the highest priority MX record for a domain (cached)."""
    if not domain:
        return None
    domain = domain.strip().lower()
    if domain in _mx_cache:
        return _mx_cache[domain]

    try:
        records = dns.resolver.resolve(domain, 'MX', lifetime=4)
        sorted_records = sorted(records, key=lambda rec: rec.preference)
        if sorted_records:
            mx_record = sorted_records[0].exchange.to_text().rstrip('.')
            _mx_cache[domain] = mx_record
            return mx_record
        _mx_cache[domain] = None
        return None
    except Exception as e:
        _mx_cache[domain] = None
        return None

def verify_email_detailed(email, from_email="", check_smtp=False):
    """
    Perform deep verification of an email address.
    Returns a dictionary with comprehensive status:
    {
        'email': str,
        'status': 'valid' | 'risky' | 'invalid' | 'disposable',
        'deliverable': bool,
        'reason': str,
        'username': str,
        'domain': str,
        'mx_valid': bool,
        'mx_host': str | None,
        'is_disposable': bool,
        'is_role': bool,
        'syntax_valid': bool
    }
    """
    raw_email = (email or '').strip()
    result = {
        'email': raw_email,
        'status': 'invalid',
        'deliverable': False,
        'reason': 'Invalid email format',
        'username': '',
        'domain': '',
        'mx_valid': False,
        'mx_host': None,
        'is_disposable': False,
        'is_role': False,
        'syntax_valid': False
    }

    if not raw_email or '@' not in raw_email:
        result['reason'] = 'Missing @ or empty address'
        return result

    parts = raw_email.split('@')
    if len(parts) != 2:
        result['reason'] = 'Malformed email structure'
        return result

    username, domain = parts[0].strip().lower(), parts[1].strip().lower()
    result['username'] = username
    result['domain'] = domain

    # 1. Syntax check
    if not EMAIL_REGEX.match(f"{username}@{domain}"):
        result['reason'] = 'Invalid email syntax'
        return result
    result['syntax_valid'] = True

    # 2. Disposable check
    if domain in DISPOSABLE_DOMAINS:
        result['is_disposable'] = True
        result['status'] = 'disposable'
        result['deliverable'] = False
        result['reason'] = 'Disposable / temporary email domain'
        return result

    # 3. Role-based check
    if username in ROLE_PREFIXES:
        result['is_role'] = True

    # 4. MX Record check
    mx_record = get_mx_record(domain)
    if not mx_record:
        result['status'] = 'invalid'
        result['deliverable'] = False
        result['reason'] = f"No active mail server (MX) found for {domain}"
        return result

    result['mx_valid'] = True
    result['mx_host'] = mx_record

    # 5. Optional SMTP Handshake check (port 25)
    if check_smtp:
        smtp_error_reason = None
        try:
            # 12s timeout to accommodate connection, EHLO, STARTTLS, and RCPT negotiation
            s = smtplib.SMTP(mx_record, 25, timeout=12)
            s.ehlo()
            if s.has_extn('STARTTLS'):
                s.starttls(context=ssl.create_default_context())
                s.ehlo()
            s.mail(from_email)
            code, msg = s.rcpt(raw_email)
            msg_str = msg.decode('utf-8', errors='ignore') if isinstance(msg, bytes) else str(msg)

            if code in [550, 551, 552, 553, 554]:
                try:
                    s.quit()
                except Exception:
                    pass
                result['status'] = 'invalid'
                result['deliverable'] = False
                result['reason'] = f"Mailbox rejected by server (Code {code}: {msg_str.strip()})"
                return result
            elif code in [250, 251]:
                # Check for catch-all domain by probing a random nonexistent address
                import uuid
                random_user = f"verify_probe_{uuid.uuid4().hex[:10]}"
                try:
                    code_probe, _ = s.rcpt(f"{random_user}@{domain}")
                except Exception:
                    code_probe = None
                try:
                    s.quit()
                except Exception:
                    pass

                if code_probe in [250, 251]:
                    # Server accepts ANY address - Catch-All domain
                    result['status'] = 'risky'
                    result['deliverable'] = True
                    result['reason'] = f"Catch-All server: accepts all recipients (cannot confirm mailbox '{username}' exists without sending)"
                    return result
                else:
                    result['status'] = 'valid'
                    result['deliverable'] = True
                    result['reason'] = f"Mailbox verified deliverable on {mx_record}"
                    return result
            else:
                try:
                    s.quit()
                except Exception:
                    pass
                smtp_error_reason = f"Server returned code {code}: {msg_str.strip()}"
        except (socket.timeout, TimeoutError):
            smtp_error_reason = f"SMTP connection timed out on {mx_record}:25 (Port 25 blocked or filtered by network)"
        except ConnectionRefusedError:
            smtp_error_reason = f"Connection refused by {mx_record}:25"
        except smtplib.SMTPServerDisconnected:
            smtp_error_reason = f"Server {mx_record} closed connection unexpectedly (rate-limited or greylisted)"
        except Exception as e:
            smtp_error_reason = f"SMTP check failed: {str(e)}"

        # If SMTP check was explicitly requested and failed/timed out, DO NOT claim deliverable!
        result['status'] = 'risky'
        result['deliverable'] = False
        result['reason'] = f"Unverified mailbox: {smtp_error_reason}"
        return result

    # Determine final verdict when check_smtp is False (DNS MX check only)
    if result['is_role']:
        result['status'] = 'risky'
        result['deliverable'] = True
        result['reason'] = f"Valid mail server, but role-based inbox ({username}@)"
    else:
        result['status'] = 'valid'
        result['deliverable'] = True
        result['reason'] = f"Domain MX valid on {mx_record} (Mailbox unverified — enable Deep SMTP to verify mailbox)"

    return result

def verify_email(email, from_email=""):
    """
    Standard boolean verification for backwards-compatibility.
    Returns True if valid or unknown (err on the side of caution).
    Returns False ONLY if hard invalid or no MX record.
    """
    res = verify_email_detailed(email, from_email=from_email, check_smtp=False)
    return res['deliverable']

def verify_email_batch(email_list, max_workers=15, check_smtp=False):
    """
    Verify a list of emails concurrently.
    Returns a dictionary containing summary counts and detailed results.
    """
    # Clean and deduplicate while preserving order
    seen = set()
    cleaned_emails = []
    for item in email_list:
        clean = (item or '').strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            cleaned_emails.append(clean)

    results = []
    counts = {
        'total': len(cleaned_emails),
        'valid': 0,
        'risky': 0,
        'invalid': 0,
        'disposable': 0,
        'deliverable': 0
    }

    if not cleaned_emails:
        return {'counts': counts, 'results': results}

    with ThreadPoolExecutor(max_workers=min(max_workers, len(cleaned_emails) or 1)) as executor:
        future_to_email = {
            executor.submit(verify_email_detailed, em, check_smtp=check_smtp): em
            for em in cleaned_emails
        }
        for future in as_completed(future_to_email):
            try:
                res = future.result()
                results.append(res)
                st = res['status']
                if st in counts:
                    counts[st] += 1
                if res['deliverable']:
                    counts['deliverable'] += 1
            except Exception as e:
                em = future_to_email[future]
                err_res = {
                    'email': em,
                    'status': 'invalid',
                    'deliverable': False,
                    'reason': f"Verification error: {str(e)}",
                    'username': '',
                    'domain': '',
                    'mx_valid': False,
                    'mx_host': None,
                    'is_disposable': False,
                    'is_role': False,
                    'syntax_valid': False
                }
                results.append(err_res)
                counts['invalid'] += 1

    return {
        'counts': counts,
        'results': results
    }
