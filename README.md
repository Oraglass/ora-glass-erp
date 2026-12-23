# Ora Glass ERP

Flask app for quoting insulated glass units. Quotes, customers, users, and tier markups are JSON files. There is no database.

## Local development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
export APP_ENV=development
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export ADMIN_EMAIL="you@oraglass.us"
export ADMIN_PASSWORD="choose a long password 1"
flask --app app run
```

Unset `ADMIN_PASSWORD` after the first successful sign-in. The password is only used to create the first administrator, and it is not kept in the repo.

`APP_ENV=development` (or running `python app.py`) allows an ephemeral `SECRET_KEY` when you do not set one. Sessions then reset on every restart. Production refuses to boot without a `SECRET_KEY` of at least 32 characters.

```bash
pytest
```

## Where data is stored

| Variable | Production value | Used for |
| --- | --- | --- |
| `DATA_DIR` | `/data` | Default directory for the JSON files |
| `QUOTES_PATH` | `/data/quotes.json` | Quote history |
| `CUSTOMERS_PATH` | `/data/customers.json` | Customer companies |
| `USERS_PATH` | `/data/users.json` | Login accounts |
| `TIERS_PATH` | `/data/tiers.json` | Tier names and markups |
| `PRICING_PATH` | unset | Optional override for `pricing_base.xlsx` |

If `DATA_DIR` is unset, it is the directory that contains `QUOTES_PATH`. On Render that means a service that only sets `QUOTES_PATH=/data/quotes.json` still stores customers, users, and tiers on the `/data` disk.

If neither variable is set, files go to `./data/` next to the app. A legacy `quotes.json` in the app directory is copied to the new path the first time it is read, and later writes go only to the new path.

Writes create the parent directory and replace the file atomically (temp file in the same directory, then `os.replace`).

`pricing_base.xlsx` is loaded from absolute paths, in order: `PRICING_PATH`, the file next to `app.py` (from `__file__`, not the process working directory), then `DATA_DIR/pricing_base.xlsx`. The workbook ships beside `app.py`. The first time an administrator opens Pricing, those rows are copied into `pricing_catalog.json` on `DATA_DIR`. After that, glass, spacer, sealant, and formula edits on the Pricing page are the prices new calculations use. A catalog revision (`guardian-q-431039-drop-large`) then copies the Guardian Clear Glass, Ultra Clear, and ClimaGuard rows from the workbook onto an existing catalog and removes the retired Clear Glass Large rows, so a deploy updates live prices without replacing unrelated Pricing-page edits. Saved quotes that still name a Large clear lite keep their stored prices, and a later recalculation uses the matching jumbo Clear Glass row. Saved quotes and orders keep the prices already stored on them. The Glass tab labels that percent `Surcharge %`; stored rows still use `tariff_percent`. Technoform spacers are priced from the spacer sheet: raw $ per foot times the labour add-on (150%, spacer cell B51), averaged over the three sample sizes, then the row's waste percent. Temper add-ons are the workbook prices (`4mm` $0.50, `5mm` $0.60, `6mm` $0.65, `8mm` $0.95, `10mm` $1.00, `12mm` $1.20).

## Accounts

Sign-in is by email. Passwords are salted with `werkzeug.security` (scrypt). The old demo accounts are gone.

Session cookies are `HttpOnly` and `SameSite=Lax`. In production they are also `Secure`. State-changing forms and API calls require a CSRF token. Login allows 5 failures per email and 30 per IP in 15 minutes, tracked in memory, so the process is started with one gunicorn worker.

Only an administrator can create or edit customers, users, tier assignments, tier markups, and module access. An Ora Glass employee sees only the modules an admin checked for them. A customer user can be limited to any subset of Quotes, Quote History, Orders, Invoices, and Financials, and cannot be given anything else. Their records stay limited to their own company. Customer accounts are either Management or Operations. Operations sees only the quotes they created. Management sees the whole company's quotes and can send a per-size quote to production. The quote keeps the tier and prices it was created with. The production order is a separate record repriced at the company tier. Operations cannot open Orders at all. Management, and Ora Glass staff who have the Orders module, can. On the calculator they can choose among the tiers an admin allowed for that person. The company tier is checked by default for a new user and can be cleared. This user's tier must be one of the allowed tiers. If only one tier is allowed, it is shown read-only. A tier that is not allowed is rejected and is not shown on pages, API responses, or quote PDFs that person can open. Staff can still choose any tier.

### First administrator

Either set `ADMIN_EMAIL` and `ADMIN_PASSWORD` before the first request (the app creates the admin only when no admin password exists yet), or run:

```bash
export ADMIN_PASSWORD="choose a long password 1"
flask --app app create-admin --email you@oraglass.us
```

The password is read from `ADMIN_PASSWORD` or from a prompt. It is not accepted as a committed value, and weak passwords are refused. Remove `ADMIN_PASSWORD` from the environment after you have signed in.

### Open Windows seed

On startup (`AUTO_SEED` defaults to `1`) the app creates, if missing:

- Customer **Open Windows** (`open-windows.ca`), company default tier **T2**
- `alex@open-windows.ca`, `kiu@open-windows.ca`, `vlad@open-windows.ca`, and `support@open-windows.ca`, each with a per-user override to **Tier 5**. Until an admin edits Allowed tiers, each of them can quote at the company tier (T2) or that T5 override. The calculator opens on T5. Tier 5 prices are twice Tier 2, including the temper add-on. The extra per square foot, the irregular-shape surcharge, and the DWG fee stay flat.

No password is stored for them. To activate someone:

1. Sign in as an administrator.
2. Open **Users**.
3. Click **Setup link** and send that URL to the person. It works once and expires in 7 days. The raw token is not saved.
4. Or click **Temp password**, tell them the password, and they will be forced to change it at first sign-in.

The same links can be printed from the shell. This replaces any unused link for users who still have no password:

```bash
flask --app app seed --links --base-url https://your-public-host
```

Display names are taken from the email (Alex, Kiu, Vlad, Open Windows Support) because no legal names were provided. Startup also corrects seed records from earlier builds of this branch: `alex@oraglass.us` is renamed to `alex@open-windows.ca`, Open Windows' company tier becomes T2, and Alex, Kiu, Vlad, and support each get a T5 override. That correction runs once. Later edits on those accounts are left as saved.

## Tier markups

T1–T4 keep their previous markups. **Tier 5** is twice the Tier 2 price of each glass, spacer, and sealant. Its markup is derived when tiers are loaded or saved, including tiers already stored on the data disk. Saved quotes and orders keep the prices they were written with. The Pricing page is admin-only and saves markups to `tiers.json`. A company has one default tier. An admin sets a user's default tier when adding or editing that person, and checks the tiers that customer may choose on the calculator. The company tier is not forced into that list. Users saved before this field existed keep the company tier and their override, so their default price does not change.

## Render

`render.yaml` sets `APP_ENV=production`, the `/data` paths, `AUTO_SEED=1`, and a generated `SECRET_KEY`. Set `ADMIN_EMAIL` and `ADMIN_PASSWORD` in the dashboard for the first boot, deploy, sign in, then delete `ADMIN_PASSWORD`.

The service already has a 1 GB disk mounted at `/data`. `render.yaml` does not declare another disk, so a blueprint sync will not try to attach a second one. The `/data` env vars stay.

Optional `BASE_URL` (for example `https://ora-glass-erp.onrender.com`) is used when an admin generates a setup link. If it is empty, the link uses the request host.

## QuickBooks Online

The ERP talks to Intuit's QuickBooks Online Accounting API directly. There is no third-party sync product. Two companies share one Intuit app: **Ora Glass Inc** (USD, realm `9341456057091137`) and **Ora Glass (Canada) Inc** (CAD, its own company). Tokens are stored per company. An administrator opens **QuickBooks** on the dashboard (`/settings/quickbooks`) and connects each company on its own card. Customer import, item mapping, tax code, sync, and the log are per company. Webhooks and the change-data poll are routed by `realmId`.

A customer whose country is Canada gets two invoices when an order is delivered. Ora Glass Inc invoices Ora Glass (Canada) Inc in USD, converting the order's CAD total at that day's Bank of Canada `FXUSDCAD` rate (CAD per 1 USD; the latest business day on or before the invoice date). That intercompany invoice stays non-taxable (`NON`). Ora Glass (Canada) Inc invoices the customer in CAD at the prices already on the order, using the QuickBooks tax code saved on that customer. The Canada card holds a province default only so an empty customer code can be suggested. A tax-exempt customer uses the exempt code. If a Canadian customer has no tax code, the invoice stays in the ERP and is not posted. Open Windows is an export customer, so Ora Glass Inc invoices it with no tax. The intercompany invoice is always untaxed. Other US customers are untaxed while a verified resale certificate is current. Otherwise Ora Glass Inc uses the tax code saved on the customer. A certificate expiring within 30 days, or already expired, is warned on the dashboard. An expired certificate makes the customer taxable. If that customer has no tax code, the invoice stays in the ERP and is not posted. When the US company has Automated Sales Tax turned on, those invoices are sent as TAX or NON with the customer ship-to address. The Canada company is realm `123146408064299`. The same five environment variables cover both companies. No new secrets.

Set these in the Render dashboard. Do not commit them.

| Variable | Purpose |
| --- | --- |
| `QBO_CLIENT_ID` | Intuit app client id |
| `QBO_CLIENT_SECRET` | Intuit app client secret |
| `QBO_REDIRECT_URI` | Must be `https://<render-host>/quickbooks/callback` |
| `QBO_ENVIRONMENT` | `sandbox` or `production` |
| `QBO_WEBHOOK_VERIFIER` | Intuit webhook verifier token |

Access and refresh tokens are written under `DATA_DIR` (`qbo_tokens.json`) and refreshed automatically.

### What to do in the Intuit developer portal

1. Sign in at [developer.intuit.com](https://developer.intuit.com).
2. Create an app and choose **QuickBooks Online** with the **Accounting** scope. Do not add a middleman app.
3. Open **Keys & credentials**. Copy the Client ID and Client Secret into `QBO_CLIENT_ID` and `QBO_CLIENT_SECRET` on Render.
4. Add the redirect URI `https://<render-host>/quickbooks/callback` (for this service, `https://ora-glass-erp.onrender.com/quickbooks/callback` once that host is the public URL) and set the same value as `QBO_REDIRECT_URI`.
5. Open **Webhooks**. Set the endpoint to `https://<render-host>/quickbooks/webhook`. Subscribe to Customer, Invoice, Payment, and CreditMemo. Copy the verifier token into `QBO_WEBHOOK_VERIFIER`.
6. Leave `QBO_ENVIRONMENT=sandbox` until Intuit has approved the app for production, then switch it to `production` and reconnect.
7. In the ERP, sign in as an administrator, open **QuickBooks**, and click **Connect to QuickBooks** on the Ora Glass Inc card, then again on the Ora Glass (Canada) Inc card. Choose the matching company each time. The existing US connection is kept; reconnect it only if the card says the connection expired.
8. On the US card, match **Ora Glass (Canada) Inc** to the customer of that name in the US QuickBooks company, or create that customer from the card. Intercompany invoices cannot sync until that customer exists. Nothing is deleted in QuickBooks.
9. Review QuickBooks customers on each card and apply the matches. Canadian customers come from the Canada company. New companies are created at tier T2 unless you link them to an existing ERP customer.
10. The webhook URL stays `https://<render-host>/quickbooks/webhook`. In the Intuit app, both companies send Customer, Invoice, Payment, and CreditMemo events to that same URL. Intuit includes `realmId`, and the ERP uses it to pick the company.

Public URLs for the Intuit production-key questionnaire, on `https://ora-glass-erp.onrender.com`:

| Intuit field | URL |
| --- | --- |
| Host domain | `https://ora-glass-erp.onrender.com` |
| EULA | `https://ora-glass-erp.onrender.com/eula` |
| Privacy policy | `https://ora-glass-erp.onrender.com/privacy` |
| Launch | `https://ora-glass-erp.onrender.com/quickbooks/launch` |
| Connect / reconnect | `https://ora-glass-erp.onrender.com/quickbooks/connect` |
| Disconnect | `https://ora-glass-erp.onrender.com/quickbooks/disconnected` |
| Redirect URI | `https://ora-glass-erp.onrender.com/quickbooks/callback` |
| Webhook | `https://ora-glass-erp.onrender.com/quickbooks/webhook` |

Quote history that was previously written to `quotes.json` in the app directory was not on the persistent disk, because `QUOTES_PATH` was ignored. If a copy of that file still exists, place it at `/data/quotes.json`. New reads and writes use `QUOTES_PATH`.
