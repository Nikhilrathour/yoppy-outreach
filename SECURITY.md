# Security and privacy

Yoppy Outreach is intended for one trusted operator. Keep the dashboard on loopback or a restricted private network. Do not expose Flask's development server to the internet.

## Protect the workspace

- Set a persistent random `SECRET_KEY` and a strong `YOPPY_ADMIN_PASSWORD` on shared systems. Use HTTPS for remote access. HTTP Basic credentials require transport protection.
- A reverse proxy can make a remote request look local. Require authentication at the proxy and in the app, preserve the original host and scheme, and restrict network access. Expose only necessary callback paths. Never forward untrusted host or scheme headers.
- The SQLite database can contain plaintext provider secrets, OAuth tokens, prospect data and message bodies. Restrict file permissions, protect backups and use encrypted storage. Remove credentials from Settings and revoke them with providers when no longer needed.
- The app fetches URLs and can run a browser. Only use trusted imports and websites. Isolate workers from sensitive networks, local services and cloud metadata endpoints. Treat scraped content and generated drafts as untrusted.
- Logs can contain contact data and provider errors. Redact logs and screenshots before sharing. The interface loads fonts from Google and charts from jsDelivr. Configured AI, search, scraping and mail services receive data needed for their respective actions.
- Use outreach only where permitted. Respect consent and opt-outs, review drafts and check the queue before activating workers. The unsubscribe header routes requests to the sender. The operator must handle them. Open tracking is optional and can be inaccurate.

## Reporting a vulnerability

Use the repository host's private vulnerability reporting feature if enabled, or contact a maintainer privately. If no private channel is listed, open a public issue asking for a contact method without including sensitive details. Include the affected revision and a minimal reproduction with fictional data in the private report.

If credentials were exposed, revoke or rotate them at the provider. Removing a file from a later commit cannot remove it from previously distributed copies.
