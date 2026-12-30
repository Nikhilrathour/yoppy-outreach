# ![Yoppy Outreach](docs/brand/yoppy-outreach.png)

**Yoppy Outreach is an open-source outreach engine that finds companies in your niche, looks up their contact email addresses, and sends personalized emails on your behalf.**

Tell Yoppy what you sell and who you want to reach. It reads each company's website and uses AI to write a pitch and two follow-ups tailored to that business. Review the drafts yourself or let **Autopilot** send them from your Gmail or SMTP account.

[Dashboard](#dashboard) · [Quick start](#quick-start) · [Run your first campaign](#run-your-first-campaign) · [Enable automatic sending](#enable-automatic-sending) · [Configuration](#configuration)

## Dashboard

Follow new prospects as Yoppy finds contact emails, scores each company and drafts messages for review. These screenshots show a fictional Austin dental campaign with simulated activity and results. Select any image to see it at full size.

[![Yoppy dashboard showing qualified prospects, drafts awaiting review, live discovery events and reply rates](docs/screenshots/dashboard.png)](docs/screenshots/dashboard.png)

| Review queue | Campaign analytics |
| --- | --- |
| [![Cedar Dental's website research, fit score and personalized email draft](docs/screenshots/review.png)](docs/screenshots/review.png) | [![Outreach funnel from qualified companies to replies, with a 30-day chart of emails and forms](docs/screenshots/analytics.png)](docs/screenshots/analytics.png) |
| Check the website details behind each pitch and edit the email before approving it. | Compare sends, opens, replies and bounces, then check daily activity over the past 30 days. |

## How it works

| Step | What Yoppy does |
| --- | --- |
| **Find companies** | Uses Serper to search Google and Google Maps for businesses in your niche and location. Filters out directories and previously discovered domains. |
| **Find contact emails** | Looks for public email addresses on company websites, including contact, about and team pages. Checks whether the domain can receive mail. |
| **Research each prospect** | Gemini compares the company's website with your offer and target audience. It scores the fit, flags competitors and writes a short research brief. |
| **Personalize the pitch** | For qualified prospects, Gemini uses details from the site and your optional email template to draft an introduction and two follow-ups. |
| **Send and follow up** | Sends through your connected mailbox, respecting per-account daily limits. Follow-ups are scheduled for 3 and 7 days after approval. |
| **Track replies** | Scans connected Gmail inboxes for replies and bounces. Once Yoppy detects either, it skips the remaining emails for that prospect. |

## What a personalized email looks like

Suppose you build online booking pages for **dental clinics in Austin**. In this fictional example, Yoppy finds a clinic that offers Saturday appointments but takes bookings by phone only on weekdays.

> **Subject: Saturday bookings at Cedar Dental**
>
> Hi Cedar Dental team,
>
> Your site lists Saturday appointments, but patients who want one need to call Monday through Friday. Could they request a Saturday slot online while the office is closed?
>
> I build booking pages for dental practices. Would it help if I sent over a sketch of how that could work on your site?
>
> Best,<br>
> Alex

The opening question connects a detail from the clinic's site to the service you offer. You can check that detail in the **Review Queue** before approving the email.

## Quick start

Use Python 3.12 and Git. To discover companies and write emails, you'll need a [Serper](https://serper.dev/) API key and a [Gemini](https://aistudio.google.com/) API key. You can explore the dashboard and import contacts without either key.

```sh
git clone https://github.com/Nikhilrathour/yoppy-outreach.git
cd yoppy-outreach
```

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\run.bat
```

**macOS or Linux**

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

Open [127.0.0.1:5000](http://127.0.0.1:5000). The first launch creates a local SQLite database in `instance/yoppy.db`. Keep the app and database on a trusted machine.

## Run your first campaign

1. **Describe your offer.** In **Settings & Keys**, add your Gemini and Serper keys and save. Enter your product, target audience and sender name, or paste your website into **Analyze My Offer** to generate a profile and campaign ideas. Review the results, choose **Email First** and save.
2. **Pick a niche.** In **Campaigns**, name your campaign and enter a search such as `dental clinics in Austin, Texas`. Choose Google Search, Maps or both, then click **Launch Campaign**.
3. **Find prospects and draft emails.** Click **Run Cycle** on the dashboard. Yoppy searches across active campaigns. Open your campaign's **All Leads** tab to see the companies it found.
4. **Review the sequence.** In **Review Queue**, check the recipient, read the research brief and edit the subjects and messages. **Approve & Dispatch** queues the sequence. A fresh installation holds queued messages until you enable sending.

If a company publishes no email address, **Email First** can prepare a contact form message instead. A domain check can't confirm that a particular mailbox exists.

## Enable automatic sending

Connect **Gmail or SMTP** under **Email Inboxes**. Copy [.env.example](.env.example) to `.env` if you don't already have one. Choose how much you want Yoppy to handle.

| Mode | Settings | What happens |
| --- | --- | --- |
| **Research and draft** | `YOPPY_WORKERS=0` (default) | Run discovery and drafting on demand. Queued email and form submissions wait. |
| **Review before sending** | `YOPPY_WORKERS=1`, Autopilot off | Yoppy sends the sequences you approve and processes approved forms. |
| **Autopilot** | `YOPPY_WORKERS=1`, Autopilot on | Yoppy repeats discovery, qualifies companies, writes and approves messages, and sends them on your behalf. It can also create new campaigns when searches run out. |

Restart after changing `.env`. To turn on Autopilot, open **Settings & Keys**, enable **24/7 Autopilot Engine Loop**, choose the interval and save. Keep the app running for scheduled work.

> [!IMPORTANT]
> Check the queue before starting workers. They can send previously approved messages immediately. Autopilot can also approve existing drafts and form submissions. Pausing Autopilot leaves queued delivery running. Mailbox tests and manual replies send real mail even with workers off.

Use outreach only where permitted and honor opt-outs. Automatic reply detection requires a connected Gmail account. If you send through SMTP alone, monitor replies and pause follow-ups yourself. See [Security and privacy](SECURITY.md).

<details>
<summary>Already have a contact list? Import a CSV</summary>

1. Open **Campaigns**, enter a name and target keywords, then select **Launch Campaign**.
2. Save the following sample as `demo.csv`. These are fictional contacts.

   ```csv
   email,company,website,phone
   alex@example.org,"North, West Studio",https://example.org,+12025550100
   sam@example.net,Field Notes,https://example.net,+12025550101
   ```

3. Choose **Import List**, select the file and review the column mapping. The preview reads the first five contacts. Importing skips duplicate addresses within the campaign.
4. Open **All Leads** to review the two records or export them. Import alone does not send messages.

</details>

## Configuration

Copy [.env.example](.env.example) to `.env` if you do not already have one. Set only what you need and restart after changing the file. Process environment variables take precedence.

| Setting | Purpose |
| --- | --- |
| `SECRET_KEY` | Persistent session signing key. If blank, sessions expire at restart. Generate with `python -c "import secrets; print(secrets.token_hex(32))"`. |
| `YOPPY_ADMIN_PASSWORD` | Enables HTTP Basic authentication with username `admin`. Without it, only local requests with a loopback host can access the workspace. |
| `YOPPY_HOSTS` | Comma-separated additional trusted hostnames, accepted only with a password. This does not change the local listen address. |
| `YOPPY_DATABASE_URI` | SQLite URI. Relative database paths resolve under Flask's instance directory. |
| `GEMINI_API_KEYS`, `GEMINI_MODEL` | Credentials and model for drafting, profile analysis and strategy via [Gemini generateContent](https://ai.google.dev/api/generate-content). |
| `SERPER_API_KEYS` | Search and Maps discovery. Search and Gemini accept comma-separated keys, with saved dashboard keys tried first. |
| `FIRECRAWL_API_KEY` | Optional website extraction. With no key the app fetches the page directly. |
| `YOPPY_WORKERS` | Set to `1` to process queued email and forms, scan Gmail and allow autopilot. |
| `TRACKING_BASE_URL` | Optional HTTPS base URL for this app's tracking endpoint. Leave blank to omit the email pixel. |
| `META_APP_SECRET` | Instagram webhook signature verification. Also configure a private verification token in Settings. Automatic replies require workers and an active linked account. |

**Mailboxes** — Add SMTP credentials under **Email Inboxes**. For Gmail, enable the Gmail API, save your OAuth web client file as `client_secret.json` beside `app.py`, and register the exact callback, for example `http://127.0.0.1:5000/oauth/google/callback`. Sign in from that same host. Keep the client file out of Git.

**Browser automation** — If you intend to submit authorized contact forms, install Chromium inside the activated environment with `python -m playwright install chromium`. Run the browser under a restricted, unprivileged account.

## Upgrading an existing installation

- Stop the old process and back up the entire `instance/` directory and local configuration privately. Start with a fresh virtual environment and install the updated requirements. Windows `run.bat` uses `.venv`.
- Check pending sends, approved forms and the saved autopilot setting **before** enabling workers. Restarting with workers enabled can process an existing queue immediately. Autopilot can approve new drafts automatically.
- Firecrawl now reads its key from the environment. Replace any key previously embedded in code. Set `TRACKING_BASE_URL` explicitly if you use tracking. `APP_URL` and `SERVER_DOMAIN` no longer enable it.
- External API clients posting to the workspace must send a matching `Origin` header, including the scheme and port. The signed Instagram webhook uses its own verification.
- Run a single application process without a reloader when workers are enabled. Queues and live events are process-local. A private Linux example is `gunicorn -w 1 --threads 8 --bind 127.0.0.1:5000 wsgi:app`. Read [SECURITY.md](SECURITY.md) before connecting services.

## Development

With the virtual environment activated, run `python -m unittest discover -s tests -v`. Tests use in-memory SQLite, disable workers and mock provider calls.

- `app.py` contains Flask routes and startup configuration.
- `models.py`, `metrics.py` and `events.py` handle persistence, reporting and live events.
- `engines/` contains discovery, drafting, verification, mailbox and automation integrations.
- `templates/` and `static/` contain the dashboard.

See [Contributing](CONTRIBUTING.md) and the [MIT license](LICENSE).

## Brand assets

<img src="static/yoppy.svg" alt="Orange paper plane and a cream star" width="64" height="64">

[Vector logo](static/yoppy.svg) · [512 × 512 avatar](docs/brand/yoppy.png) · [README banner](docs/brand/yoppy-outreach.png)
