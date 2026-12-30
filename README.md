# ![Yoppy Outreach](docs/brand/yoppy-outreach.png)

A single-user Flask workspace for managing outreach campaigns. Import contacts, review drafts, connect a mailbox, and track replies in a local SQLite database. You can try campaign management and CSV import without an API key.

**Manual mode is the default.** Queued delivery, inbox polling, automatic form submission and autopilot stay off until you enable workers. Testing a mailbox or sending a manual reply still sends real mail.

## Run locally

Use Python 3.12. Start in the directory containing `app.py`.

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

Open [127.0.0.1:5000](http://127.0.0.1:5000). The first launch creates `instance/yoppy.db`. Keep that directory private.

### Try a campaign

1. Open **Campaigns**, enter a name and target keywords, then select **Launch Campaign**.
2. Save the following sample as `demo.csv`. These are fictional contacts.

   ```csv
   email,company,website,phone
   alex@example.org,"North, West Studio",https://example.org,+12025550100
   sam@example.net,Field Notes,https://example.net,+12025550101
   ```

3. Choose **Import List**, select the file and review the column mapping. The preview reads the first five contacts. Importing skips duplicate addresses within the campaign.
4. Open **All Leads** to review the two records or export them. Import alone does not send messages.

## Connect services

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
