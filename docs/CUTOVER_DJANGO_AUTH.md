# Go-live runbook: Django auth + no direct Supabase access

Branch `feature/django-otp-auth` in all five repos (backend, ecomWebsite,
vendor-dashboard, adminPanel/ecom_admin, ecom_app). Follow the steps in order.

## What changes for users

| App | Sign in | Email code (OTP) |
|---|---|---|
| Customer website + app | email + password | sign-up verification, forgot password |
| Vendor dashboard | email + password | sign-up verification, forgot password |
| Admin panel | email + password, then code | every sign-in; the session then lasts 30 days on that device (logout => code again) |

Existing customers keep their current password (copied from Supabase in step 4).
New admins set their first password with "Forgot password / first time?".

## 0. Before the day

- Resend: domain `xbesmart.com` verified (DKIM/SPF green). Send a test code to a real inbox.
- Decide which database Django will use (Supabase Postgres today, Railway copy later).
  Steps 3-4 must run against **that** database. If the Railway copy is refreshed
  from Supabase at go-live, run them after the refresh.
- Someone with product-approval duty needs their own admin account (the shared
  `admin@example.com` was deactivated on 2026-12-08).

## 1. Backend environment (Railway service for Django)

Add / check:

| Variable | Value |
|---|---|
| `EMAIL_HOST` | `smtp.resend.com` |
| `EMAIL_PORT` | `587` |
| `EMAIL_HOST_USER` | `resend` |
| `EMAIL_HOST_PASSWORD` | Resend API key |
| `DEFAULT_FROM_EMAIL` | `Be Smart <no-reply@xbesmart.com>` |
| `OTP_LENGTH` / `OTP_EXP_MINUTES` | `6` / `10` (defaults) |
| `ADMIN_SESSION_DAYS` | `30` (default) |
| `DB_HOST` `DB_PORT` `DB_NAME` `DB_USER` `DB_PASSWORD` | the database chosen in step 0 |

**Keep** `SUPABASE_URL`, `SUPABASE_KEY`, `SUPABASE_SERVICE_ROLE_KEY`,
`SUPABASE_JWT_SECRET` for now: app builds already in the stores still hold
Supabase sessions; the backend keeps accepting/refreshing those until users
update (see step 7). Nothing new depends on Supabase.

`requirements.txt` now includes `bcrypt` (verifies the imported Supabase password hashes).

## 2. Deploy the backend (merge `feature/django-otp-auth`)

## 3. Database migrations — use the command, NOT plain `migrate`

```
python manage.py cutover_migrate            # dry run: shows what it will do
python manage.py cutover_migrate --apply
```

Why: production's `token_blacklist` tables are already in their final shape
but `django_migrations` only records `token_blacklist.0001`. Plain `migrate`
re-runs 0002+ and fails (verified on a copy: it also leaves a stray
`jti_hex` column behind). The command checks the real tables, marks those
migrations applied without SQL, then applies the rest:

- `payments.0006` — state only, **runs no SQL** (aligns the model with the live `payments` table)
- `users.0004` — creates `email_otp`
- `users.0005` — adds `email_otp.payload`

Expected dry-run output on production (checked 2026-12-08):
```
fake (schema already present): token_blacklist -> latest
then apply normally:
  payments.0006_payment_match_live_table
  users.0004_emailotp
  users.0005_emailotp_purposes_payload
```
Re-running is safe ("No migrations to apply").

## 4. Users and passwords — run ONCE

```
python manage.py backfill_users_from_auth                                   # dry run
python manage.py backfill_users_from_auth --apply --resolve-empty-conflicts --sync-passwords
```

- creates Django users for every Supabase account (same ids, so orders/carts stay attached)
- `--sync-passwords` copies each confirmed account's Supabase password hash.
  **Never run `--sync-passwords` again after go-live** — it would undo password
  changes made in the new system. (Accounts it misses still work: the
  Supabase hash is imported on first sign-in.)

## 5. Frontends (merge + deploy)

| App | Variable |
|---|---|
| ecomWebsite | `NEXT_PUBLIC_API_URL=https://api.xbesmart.com` |
| vendor-dashboard | `BESMART_API_URL=https://api.xbesmart.com` |
| adminPanel | `BESMART_API_URL=https://api.xbesmart.com` |

The Supabase variables (`NEXT_PUBLIC_SUPABASE_*`, `SUPABASE_SERVICE_ROLE_KEY`)
are no longer used by any of the three apps and can be removed.

Squad: if the dashboard's webhook URL points at the website
(`/api/squad/webhook`), it keeps working — the website forwards to the API.
Pointing it straight at `https://api.xbesmart.com/api/payments/webhook/` is better.

## 6. Smoke test (production)

1. Website: sign up (code arrives), sign out, sign in, forgot password.
2. Website: an existing customer signs in with their **old** password.
3. Admin: password -> code -> dashboard; reload next day: still signed in.
4. Vendor: sign in; Settings -> Security -> change password.
5. App (new build, TestFlight/internal): sign in, register with code, delete account.

## 7. Later

- Ship the new mobile build; once old builds are gone, remove
  `users.authentication.SupabaseAuthentication`, the Supabase branch of
  `/token/refresh/` and the `SUPABASE_*` variables, then switch off Supabase.
- Images: no live rows point at Supabase Storage (checked 2026-12-08: 0 of
  products, categories, banners, hero, vendors, profiles, admin photos).

## Rollback

Frontends and backend can be rolled back to the previous deploy. The schema
changes are additive (`email_otp` table, migration bookkeeping) and don't
affect the old code. Passwords synced in step 4 live on Django users only;
Supabase Auth is untouched by this change.
