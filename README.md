# nanny webportal
Portal to connect nannies and parents.

## Setup
1. Copy `.env.example` to `.env` and fill in required values (never commit `.env`).
2. Install dependencies: `pip install -r requirements.txt`
3. Apply migrations: `python manage.py migrate`
4. (Optional, recommended for existing data) Backfill search coordinates off the request path: `python manage.py geocode_profiles`
5. Run locally: `python manage.py runserver`

## Security & production configuration
- **Secrets**: `SECRET_KEY`, DB credentials, SMTP credentials, and Stripe keys must come from environment/secret storage. Treat any credential ever committed to git history as exposed and rotate it.
- **HTTPS/proxy/HSTS**: production defaults to HTTPS redirects. Terminate TLS at a trusted reverse proxy/load balancer, configure `ALLOWED_HOSTS`/`CSRF_TRUSTED_ORIGINS`, and enable `SECURE_PROXY_SSL_HEADER_ENABLED=True` only if the proxy strips and sets `X-Forwarded-Proto` consistently. Set `RATE_LIMIT_TRUSTED_PROXY_CIDRS` to the proxy IP/CIDR ranges if client IP rate limits should use `X-Forwarded-For`. Roll out HSTS (`SECURE_HSTS_SECONDS`) in stages after HTTPS is verified end-to-end.
- **Cookies/sessions**: sane defaults are provided (`HttpOnly` session cookies, `SameSite=Lax`, limited session age, password reset token timeout). Unmodified sessions are not written on every request.
- **Database**: SQLite is for local development only. Production startup rejects SQLite and requires PostgreSQL configuration through `DB_ENGINE`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, and `DB_PORT`.
- **Redis and background worker**: production requires a shared Redis cache and Celery broker. Configure `CACHE_BACKEND=django.core.cache.backends.redis.RedisCache`, `CACHE_LOCATION`, and `CELERY_BROKER_URL`; use a dedicated, authenticated Redis service for the broker, with a no-eviction policy, and a separate Redis database for the cache. Restrict Redis to trusted networks and use TLS where available because queued tasks can contain email addresses and contact-form content. Run a worker alongside the web service with `celery -A mysite worker --loglevel=INFO`. The worker delivers mail with retries and handles first-time search geocoding.
- **Backups/DR**: implement automated database backups, encrypted/secured backup storage, restore testing, and migration testing. User-uploaded media and DB storage must be protected and backed up according to policy.
- **Uploads/media**: profile images are validated by byte size and pixel count, EXIF-stripped, resized server-side, and stored under a private upload path. Public media serving via Django is disabled outside `DEBUG`; use object storage or a fronting server with access controls in production. User-uploaded photos should not be committed to the repository.
- **Geocoding**: profile geocoding is off the profile-save request path by default (`GEOCODE_ON_SAVE=False`). Search geocoding runs asynchronously and caches results; run `python manage.py geocode_profiles` periodically/background to backfill profile coordinates. Search terms are sent to the configured provider, so disclose this data sharing and avoid entering sensitive details.
- **Email and rate limiting**: configure SMTP/TLS/host in env. Mail is queued to Celery rather than creating a thread per request. Rate limits use atomic shared-cache counters and return an error if the cache is unavailable; retain edge/WAF rate limiting for internet-facing deployments.

## Stripe payments
Checkout sessions are created only for authenticated users via POST. A subscription is activated only by the signed Stripe webhook at `/stripe/webhook` after Stripe reports a paid Checkout Session. Configure `STRIPE_WEBHOOK_SECRET` and subscribe to at least:
- `checkout.session.completed`
- `checkout.session.async_payment_succeeded`

## Docker (production)
The Docker image runs Gunicorn (not `runserver`). Inject secrets/config via environment at runtime. For real traffic use PostgreSQL and appropriate worker/process architecture; do not rely on container-local filesystem for durable uploads.

## CI
GitHub Actions workflow runs Django checks and tests in `.github/workflows/ci.yml`.

## Tests
```bash
DJANGO_ALLOW_INSECURE_DEFAULTS=1 DEBUG=1 python manage.py test web.tests
```

## Notes on committed media and history
- Files under `web/media/web/images/` may include committed assets with embedded metadata; review consent/licensing for pictured persons and strip sensitive metadata before distribution. Treat this as an operational/content review item.
- Scan git history/blobs for previously committed secrets (e.g. `git log -p --all -S 'SECRET_KEY'`, `gitleaks`/`trufflehog`) and rotate any values that may have been exposed.
