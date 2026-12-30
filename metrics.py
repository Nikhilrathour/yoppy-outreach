import datetime
from sqlalchemy import func, or_, and_
from models import Prospect, Email, db

def calc_rate(count, total, max_decimals=1):
    """
    Calculate a percentage rate cleanly.
    Never truncates small positive percentages (e.g. 2 / 448 = 0.45%) to 0%.
    """
    if not total or total <= 0 or not count or count <= 0:
        return 0
    rate = (count / total) * 100
    if rate >= 10:
        return round(rate, max_decimals) if (rate % 1 >= 0.05) else int(round(rate))
    elif rate >= 1:
        return round(rate, max_decimals) if (rate % 1 >= 0.05) else int(round(rate))
    else:
        # For rates between 0% and 1%, keep 1 or 2 decimal places so it never displays as 0%
        r = round(rate, max_decimals)
        return r if r > 0 else round(rate, 2)

def get_prospect_metrics(campaign_id=None, start_date=None, end_date=None):
    """
    Returns metrics based on distinct prospects rather than emails, preventing
    3-step sequences from inflating numbers by 3x.
    """
    query = Prospect.query
    if campaign_id:
        query = query.filter(Prospect.campaign_id == campaign_id)

    if start_date:
        query = query.filter(Prospect.created_at >= start_date)
    if end_date:
        query = query.filter(Prospect.created_at <= end_date)

    # Total prospects ever found by prospector
    total_found = query.count()

    # Fully exclude all rejected prospects (competitors, low intent, and no contact method)
    total_rejected = query.filter(Prospect.status.like('REJECTED%')).count()
    total_prospects = query.filter(~Prospect.status.like('REJECTED%')).count()

    # Forms submitted (including prospects that subsequently replied)
    forms_submitted = query.filter(
        (Prospect.status == 'FORM_SUBMITTED') | (Prospect.form_submitted_message != None)
    ).count()

    # Emails contacted (at least one sent email or status EMAILED)
    emails_contacted = query.filter(
        (Prospect.status == 'EMAILED') | Prospect.emails.any(Email.sent_at != None)
    ).count()

    # Total dispatched: distinct prospects that received email outreach or form submission
    contacted = query.filter(
        (Prospect.status.in_(['EMAILED', 'FORM_SUBMITTED', 'REPLIED'])) |
        (Prospect.form_submitted_message != None) |
        Prospect.emails.any(Email.sent_at != None)
    ).count()

    # Replies breakdown by channel
    replied = query.filter(Prospect.status == 'REPLIED').count()
    form_replied = query.filter(
        Prospect.status == 'REPLIED',
        Prospect.form_submitted_message != None
    ).count()
    email_replied = max(0, replied - form_replied)

    # Bounces: Post-send vs Pre-send caught
    # Post-send bounce: marked BOUNCED and actually had at least one email sent
    bounced_post_send = query.filter(
        Prospect.status == 'BOUNCED',
        Prospect.emails.any(Email.sent_at != None)
    ).count()

    # Pre-send suppressed: marked BOUNCED before sending (verifier caught & stopped them)
    pre_send_caught = query.filter(
        Prospect.status == 'BOUNCED',
        ~Prospect.emails.any(Email.sent_at != None)
    ).count()

    total_bounced = query.filter(Prospect.status == 'BOUNCED').count()

    # Opened - a prospect is opened if they had an email open recorded, OR replied
    # (a reply inherently requires opening and reading the outreach)
    opened = query.filter(
        (Prospect.status == 'REPLIED') |
        Prospect.emails.any(Email.opened_at != None) |
        Prospect.emails.any(Email.status == 'REPLIED')
    ).count()

    # In any funnel, opened cannot be less than replied
    if replied > opened:
        opened = replied

    outreach_rate = calc_rate(contacted, total_prospects)
    # Open rate: accurately calculated on email outreach (since forms have no open pixels)
    open_rate = calc_rate(opened, emails_contacted)
    reply_rate = calc_rate(replied, contacted)
    form_reply_rate = calc_rate(form_replied, forms_submitted)
    email_reply_rate = calc_rate(email_replied, emails_contacted)
    # Post-send bounce rate: calculated on actual emails sent
    bounce_rate = calc_rate(bounced_post_send, emails_contacted)

    # Step conversion: Stage 3 (Opened) -> Stage 4 (Replied)
    step_opened_to_reply_rate = calc_rate(replied, opened)

    return {
        'total_found': total_found,
        'total_rejected': total_rejected,
        'total_prospects': total_prospects,
        'contacted': contacted,
        'emails_contacted': emails_contacted,
        'forms_submitted': forms_submitted,
        'replied': replied,
        'form_replied': form_replied,
        'email_replied': email_replied,
        'bounced': total_bounced,
        'bounced_post_send': bounced_post_send,
        'pre_send_caught': pre_send_caught,
        'opened': opened,
        'outreach_rate': outreach_rate,
        'open_rate': open_rate,
        'reply_rate': reply_rate,
        'form_reply_rate': form_reply_rate,
        'email_reply_rate': email_reply_rate,
        'bounce_rate': bounce_rate,
        'step_opened_to_reply_rate': step_opened_to_reply_rate
    }

def get_dashboard_metrics(today):
    today_start = datetime.datetime.combine(today, datetime.time.min)

    # Today's specific metrics using actual sent_at
    emails_sent_today = Email.query.filter(
        Email.status.in_(['SENT', 'REPLIED']),
        or_(Email.sent_at >= today_start, and_(Email.sent_at == None, Email.updated_at >= today_start))
    ).count()

    forms_submitted_today = Prospect.query.filter(
        (Prospect.status == 'FORM_SUBMITTED') | (Prospect.form_submitted_message != None),
        Prospect.updated_at >= today_start
    ).count()

    # Using prospects waiting for review instead of counting pending emails
    prospects_waiting = Prospect.query.filter(
        Prospect.status.in_(['PENDING', 'DRAFTED', 'NEEDS_FORM_SUBMIT', 'PENDING_APPROVAL'])
    ).count()

    # All-time base metrics
    prospects_found = Prospect.query.count()
    total_with_email = Prospect.query.filter(Prospect.contact_email != None, Prospect.contact_email != '').count()
    email_found_rate = calc_rate(total_with_email, prospects_found)

    # Incorporate the deduplicated shared metrics
    shared_metrics = get_prospect_metrics()

    return {
        'prospects_found': prospects_found,
        'emails_sent': emails_sent_today, # Today
        'forms_submitted': forms_submitted_today, # Today
        'prospects_waiting': prospects_waiting,
        'email_found_rate': email_found_rate,

        # Merge shared pipeline metrics
        'total_raw_found': shared_metrics['total_found'],
        'total_qualified': shared_metrics['total_prospects'],
        'total_dispatched': shared_metrics['contacted'],
        'total_replied': shared_metrics['replied'],
        'open_rate': shared_metrics['open_rate'],
        'reply_rate': shared_metrics['reply_rate'],
        'bounce_rate': shared_metrics['bounce_rate'],
        'bounced_post_send': shared_metrics['bounced_post_send'],
        'pre_send_caught': shared_metrics['pre_send_caught'],
        'form_reply_rate': shared_metrics['form_reply_rate'],
        'email_reply_rate': shared_metrics['email_reply_rate'],
    }
