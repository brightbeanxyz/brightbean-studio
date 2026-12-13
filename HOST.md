# BrightBean on this host

## Status
- App: https://social.axiwar.com (nginx → 127.0.0.1:8090)
- Compose: `docker compose -f docker-compose.yml -f docker-compose.host.yml`
- Signup: closed (`SIGNUP_MODE=closed`)
- SSL redirect: on (behind nginx TLS)

## Start / stop
```bash
cd /opt/brightbean
env -u BRIGHTBEAN_PG_PASSWORD docker compose -f docker-compose.yml -f docker-compose.host.yml up -d
env -u BRIGHTBEAN_PG_PASSWORD docker compose -f docker-compose.yml -f docker-compose.host.yml down
```

## Admin
- Login email: see `.admin_login`
- Password: see `.admin_password` (mode 600)
- Django admin: https://social.axiwar.com/admin/

## Secrets
- `.env` (mode 600) — includes `API_KEY` for REST `/api/v1/`
- `.pgpass` — Postgres password for compose

## Next for Hermes / public access
1. Pick a domain (e.g. social.axiwar.com) and nginx → 127.0.0.1:8090
2. Set `APP_URL`, `ALLOWED_HOSTS`, `SECURE_SSL_REDIRECT=true`, `SECURE_COOKIES=true`
3. Add Meta/TikTok/… platform credentials in Settings
4. Point Hermes at `APP_URL/api/v1/` with `API_KEY`

## Stopped to free RAM
- `odoo-skillanda` (disabled) — data kept in DB `odoo_skillanda`
- Chatwoot containers (restart=no) — data kept in Docker volumes

## Facebook (shared Axiwar Meta app)

`PLATFORM_FACEBOOK_APP_ID` / `PLATFORM_FACEBOOK_APP_SECRET` come from Axiwar `backend/.env.facebook`.
Webhook verify token: `/opt/brightbean/.facebook_webhook_verify_token`.

In [Meta for Developers](https://developers.facebook.com/) on **that same app**, add:

**Facebook Login → Valid OAuth Redirect URIs**
```
https://social.axiwar.com/social-accounts/callback/facebook/
https://social.axiwar.com/social-accounts/callback/instagram/
```

**Webhooks → Page** (and Instagram object if using IG via Facebook)
- Callback URL: `https://social.axiwar.com/webhooks/facebook/`
- Verify token: contents of `.facebook_webhook_verify_token`
- Page fields: `feed`, `mention`, `messages`
- Instagram fields (if used): `comments`, `mentions`, `messages`

Then in BrightBean UI: connect Facebook Page (and Instagram if linked).

Axiwar page publishing still uses its own page token in `.env.facebook`; BrightBean connects via OAuth separately.
