"""Run in a separate process with python -m unittest discover -s tests."""
import csv
import hmac
import io
import json
import os
import unittest
from unittest.mock import Mock, patch

# Override local configuration before importing the application or any engine.
os.environ.update(
    PYTHON_DOTENV_DISABLED="1",
    YOPPY_WORKERS="0",
    YOPPY_DATABASE_URI="sqlite:///:memory:",
    YOPPY_ADMIN_PASSWORD="",
    META_APP_SECRET="",
    GEMINI_API_KEYS="",
    SERPER_API_KEYS="",
    FIRECRAWL_API_KEY="",
    TRACKING_BASE_URL="",
)
with patch("threading.Thread.start") as start:
    from app import app, db, Campaign, Settings, Prospect
    from engines import api_pool
    from engines.onboarding import scrape_website_content
    from engines.sender import _build_email_message

    started_on_import = start.call_count


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.assertEqual(app.config["SQLALCHEMY_DATABASE_URI"], "sqlite:///:memory:")
        app.testing = True
        self.client = app.test_client()
        context = app.app_context()
        context.push()
        self.addCleanup(context.pop)
        db.drop_all()
        db.create_all()
        db.session.add(Settings())
        db.session.commit()

    def post(self, path, **kwargs):
        return self.client.post(path, headers={"Origin": "http://localhost"}, **kwargs)

    def campaign(self):
        response = self.post("/campaigns/new", data={"name": "Demo", "target_keywords": "example"})
        self.assertEqual(response.status_code, 302)
        return Campaign.query.one().id

    def test_manual_start_and_pages(self):
        self.assertFalse(started_on_import)
        self.assertFalse(app.config["WORKERS_ENABLED"])
        self.assertEqual(self.post("/api/settings/toggle_autopilot").status_code, 409)
        self.assertFalse(Settings.query.one().autopilot_mode)
        self.campaign()
        for path in ("/", "/campaigns", "/campaigns/1", "/setup", "/analytics",
                     "/accounts", "/inbox", "/verifier", "/static/style.css"):
            with self.subTest(path=path), self.client.get(path) as response:
                self.assertEqual(response.status_code, 200)
        self.assertIn(b"Manual mode", self.client.get("/").data)

    def test_workspace_boundaries(self):
        self.assertEqual(self.client.get("/", base_url="http://other.invalid").status_code, 400)
        self.assertEqual(self.client.get("/", environ_base={"REMOTE_ADDR": "192.0.2.1"}).status_code, 403)
        self.assertEqual(self.client.get("/static/screenshot/private.png").status_code, 404)
        self.assertEqual(self.client.get("/static/other.svg").status_code, 404)
        for headers in ({}, {"Origin": "https://other.invalid"}):
            self.assertEqual(self.client.post("/setup", headers=headers).status_code, 403)
        with patch.dict(app.config, ADMIN_PASSWORD="test-only"):
            self.assertEqual(self.client.get("/api/export_csv").status_code, 401)
            self.assertEqual(self.client.get("/", auth=("admin", "wrong")).status_code, 401)
            self.assertEqual(self.client.get("/", auth=("admin", "test-only")).status_code, 200)

    def test_workspace_brand(self):
        html = self.client.get("/").data
        self.assertIn(b'href="/static/yoppy.svg"', html)
        self.assertIn(b'src="/static/yoppy.svg"', html)
        with self.client.get("/static/yoppy.svg") as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "image/svg+xml")

    def test_settings_keep_replace_and_clear(self):
        self.post("/setup", data={"gemini_api_key": "demo-private-value"})
        self.post("/setup", data={"gemini_api_key": "", "autopilot_mode": "on"})
        self.assertEqual(Settings.query.one().gemini_api_key, "demo-private-value")
        self.assertFalse(Settings.query.one().autopilot_mode)
        self.assertNotIn(b"demo-private-value", self.client.get("/setup").data)
        self.post("/setup", data={"clear_gemini_api_key": "on"})
        self.assertIsNone(Settings.query.one().gemini_api_key)

    def test_csv_round_trip(self):
        campaign = self.campaign()
        data = ('\ufeffemail,company,phone\r\none@example.org,"Studio ""A"",\nWest",+123\r\n'
                'ONE@example.org,Duplicate,\r\ninvalid,Skip,\r\ntwo@example.org,=1+1,\r\n')
        preview = self.post("/api/csv/preview", data=data).get_json()
        self.assertEqual(preview["count"], 4)
        self.assertEqual(preview["headers"][0], "email")
        self.assertEqual(preview["rows"][0][1], 'Studio "A",\nWest')
        self.assertEqual(Prospect.query.count(), 0)
        form = {"column_mapping": json.dumps({0: "email", 1: "business_name", 2: "phone"}),
                "csv_data": data}
        for _ in range(2):
            self.post(f"/campaigns/{campaign}/import_csv", data=form)
        self.assertEqual(Prospect.query.count(), 2)
        first = Prospect.query.filter_by(contact_email="one@example.org").one()
        self.assertEqual(first.phone_number, "+123")
        self.assertEqual(first.business_name, preview["rows"][0][1])
        response = self.client.get("/api/export_csv")
        rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        self.assertIn("'=1+1", {row["Business Name"] for row in rows})
        self.assertEqual(self.client.get("/campaigns/1").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_bad_csv_is_atomic(self):
        path = f"/campaigns/{self.campaign()}/import_csv"
        for mapping in ('{"0":"email"}', '[]', '{"-1":"email"}', '{"x":"email"}', 'bad'):
            self.post(path, data={"csv_data": 'email\nvalid@example.org\n"broken', "column_mapping": mapping})
            self.assertEqual(Prospect.query.count(), 0)
        self.assertEqual(self.post("/api/csv/preview", data="header").status_code, 400)

    def test_inbound_mail_escaped(self):
        db.session.add(Prospect(last_reply_message="<script>alert(1)</script>", status="REPLIED",
                                business_name="Sample", website_url="javascript:alert(1)"))
        db.session.commit()
        html = self.client.get("/prospect/1").data
        self.assertIn(b"&lt;script&gt;", html)
        self.assertNotIn(b'href="javascript:', html)

    @patch("app.os.path.exists", return_value=True)
    @patch("app.Flow.from_client_secrets_file")
    def test_oauth_state_required_and_single_use(self, flow, exists):
        path = "/oauth/google/callback"
        self.assertEqual(self.client.get(path + "?code=demo").status_code, 400)
        flow.assert_not_called()
        with self.client.session_transaction() as session:
            session["oauth_state"] = "one-use"
        cancelled = path + "?state=one-use&error=access_denied"
        self.assertEqual(self.client.get(cancelled).status_code, 302)
        flow.return_value.fetch_token.assert_not_called()
        self.assertEqual(self.client.get(cancelled).status_code, 400)

    def test_webhook_requires_secrets_and_signature(self):
        path = "/webhook/instagram"
        self.assertEqual(self.client.get(path).status_code, 403)
        Settings.query.one().meta_verify_token = "local-test"
        db.session.commit()
        with patch.dict(app.config, META_APP_SECRET="sample"):
            response = self.client.get(path + "?hub.mode=subscribe&hub.verify_token=local-test&hub.challenge=42")
            self.assertEqual(response.data, b"42")
            body = b'{"object":"instagram","entry":[]}'
            self.assertEqual(self.client.post(path, data=body).status_code, 403)
            signature = "sha256=" + hmac.digest(b"sample", body, "sha256").hex()
            response = self.client.post(path, data=body, content_type="application/json",
                                        headers={"X-Hub-Signature-256": signature})
            self.assertEqual(response.status_code, 200)

    def test_gemini_credentials_and_content(self):
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
        with patch.dict(os.environ, GEMINI_API_KEYS="first,second"), \
                patch.object(api_pool, "_gemini_index", 0), \
                patch("requests.post", side_effect=[Mock(status_code=429), response]) as post:
            self.assertEqual(api_pool.execute_with_gemini_fallback("demo"), "ok")
            self.assertEqual([c.kwargs["headers"]["x-goog-api-key"] for c in post.call_args_list],
                             ["first", "second"])
            self.assertEqual(post.call_args.kwargs["json"]["generationConfig"]["responseMimeType"],
                             "application/json")

    def test_no_firecrawl_without_key(self):
        with patch("requests.post") as post, patch("requests.get") as get:
            get.return_value.text = "<main>Example</main>"
            get.return_value.content = b"<main>Example</main>"
            self.assertEqual(scrape_website_content("example.org"), "Example")
            post.assert_not_called()

    def test_tracking_is_opt_in(self):
        email = Mock(id=1, subject="Test", body="Hello")
        email.prospect.contact_email = "contact@example.org"
        account = Mock(email_address="team@example.org")
        for base_url in ("", "https://mail.example.org"):
            with patch.dict(os.environ, TRACKING_BASE_URL=base_url):
                message, _, _ = _build_email_message(email, account)
                html = message.get_payload(0).get_payload(decode=True)
                self.assertEqual(b"/track/open/1.gif" in html, bool(base_url))
