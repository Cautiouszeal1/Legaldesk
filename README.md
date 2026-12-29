# LegalDesk

PDF and legal opinion workspace for businesses, with paid access and a private owner back office.

## Run it on your computer
Needs Python 3.11+ and LibreOffice (for PDF export of drafts; `soffice` must be on the PATH).

    pip install -r requirements.txt        # on Windows, skip the gunicorn line
    python manage.py create-admin you@example.com
    python run.py

- Site: http://127.0.0.1:5000
- Your back office: http://127.0.0.1:5000/backoffice/login (email, password, authenticator code)

## Settings (environment variables, see .env.example)
The app does not read a .env file itself. Set these in your host's settings or your shell.

| Name | Purpose |
|---|---|
| PRODUCTION=1 | Secure cookies; expects one HTTPS reverse proxy in front |
| PUBLIC_URL | Your https address, used for the payment return link |
| PAYSTACK_SECRET_KEY | Turns on online payment |
| ADMIN_PATH | Move the back office to a private address |
| ANTHROPIC_API_KEY, CLAUDE_MODEL | Optional AI drafting help (each firm must also opt in) |
| FILE_KEY, SECRET_KEY | Encryption keys; generated into DATA_DIR if unset |
| DATA_DIR | Database and encrypted files (default ./data) |

## Deploy on Vercel
Vercel builds `Dockerfile.vercel`. It keeps no files, so all data goes to PostgreSQL.
Vercel's free Hobby plan does not allow commercial use, so a paid business needs Pro.

1. In Vercel, import this repository.
2. Under Storage, add a Postgres database (for example Neon) and connect it. This sets DATABASE_URL.
3. Add these environment variables:
   - `SECRET_KEY` and `FILE_KEY`: two different random strings, 32+ characters. Save FILE_KEY somewhere safe;
     without it, stored documents cannot be opened. Never change it.
   - `ADMIN_EMAIL` and `ADMIN_PASSWORD` (12+ characters): your back-office login.
   - `PORT` = `8000`
   - `VERCEL_SUPPORT_LARGE_FUNCTIONS` = `1` (LibreOffice makes the image large; this is a Vercel beta)
4. Deploy, set `PUBLIC_URL` to your site address and redeploy.
5. Open /backoffice/login, sign in with ADMIN_EMAIL and ADMIN_PASSWORD (any 6 digits for the code the
   first time), add the shown key to your authenticator app, then remove ADMIN_PASSWORD.

Uploads are limited to 4 MB on Vercel.

## Payments (Paystack)
1. Create and activate a Paystack business.
2. USD needs international payments enabled and, for a Nigerian business, a USD payout account. Otherwise set the price in NGN in the back office.
3. Set PAYSTACK_SECRET_KEY (use the test key first).
4. In Paystack, set the webhook URL to https://YOUR-DOMAIN/webhooks/paystack
5. Make one test payment and confirm the business turns Active.

Each payment buys a fixed number of days (default $5 for 30). Nothing renews automatically.
Without Paystack you can collect money yourself and press "Mark paid" in the back office.

## Deploy
Use a host with a persistent disk. With the Dockerfile:

    docker build -t legaldesk .
    docker run -p 127.0.0.1:8000:8000 -v legaldesk-data:/data --env-file .env legaldesk
    docker exec -it <container> python manage.py create-admin you@example.com

Put Caddy, nginx or your host's HTTPS in front. Back up the data folder AND the file.key inside it
(store a copy of the key separately). Without the key, documents cannot be recovered.

## Tests
    python -m unittest tests.test_app

## Limits to know before selling
- PDF "text editing" is white-out plus new text. White-out does not remove text; Redact does.
- Redacted pages become images (no longer searchable). Older versions keep the original.
- Added text uses Helvetica: Latin characters only (the naira sign will not print).
- Word import keeps headings, bold/italic/underline, lists and tables. It drops footnotes, headers,
  footers, images, comments, custom numbering and most styling. Check every import.
- Scanned PDFs cannot be turned into text (no OCR).
- No password-reset email, no email verification, no receipts, no virus scanning.
- Deleted documents are hidden, not erased; there is no restore or purge screen.
- Without DATABASE_URL the app uses SQLite, which suits one server only.
- Files are encrypted on disk, but whoever controls the server holds the key.
- Get a security review, and write terms and a privacy notice (Nigeria: NDPA), before real client files.
