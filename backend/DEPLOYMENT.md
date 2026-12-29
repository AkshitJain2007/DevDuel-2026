# Render preparation

The optional [Blueprint](../render.yaml) describes a backend-only Python web service on a free plan with automatic deploys off. It creates no database definition. Nothing has been provisioned. Confirm hosting access, region, resource limits, database lifetime and backups before use.

**Hosted student access is blocked.** With `DEBUG=false` and `DEMO_MODE=true`, `python manage.py check --deploy` fails with `core.E001` until comms registers Notice. A write that hits the placeholder fails with 503 and rolls back. Keep student access disabled until the [real transactional hook and routes](TEAMMATE_HANDOFF.md#pickup-integration) are verified. A green health check proves database connectivity only.

## Release commands

Use `backend/` as the service root and `PYTHON_VERSION=3.11.16`. See [Render Python versions](https://render.com/docs/python-version) and [deployment phases](https://render.com/docs/deploys).

|Stage|Command or value|
|---|---|
|Build|`bash build.sh` installs `requirements.txt`, checks dependencies and deployment settings, then runs `python manage.py collectstatic --noinput`. WhiteNoise serves the generated manifest and compressed files.|
|Migration|Inspect `python manage.py migrate --plan` and run `python manage.py migrate --noinput` once from the reviewed release, then `python manage.py migrate --check`.|
|Start|`gunicorn config.wsgi:application --bind 0.0.0.0:$PORT`|
|Health|`/api/v1/health` must return HTTP 200 and `data.ok=true`. A DB failure must return 503.|

The free web service has no pre-deploy command. Run the migration from an authorized release environment with secure PostgreSQL access before routing traffic. On a plan with a pre-deploy step that step can run the same migration. Avoid a migration per worker. Health checks connectivity only. Verify applied migrations separately.

## Environment

- Supply `DATABASE_URL` for an existing PostgreSQL database, preferably in the same region. Use the provider's TLS requirements, percent-encode reserved characters in credentials and restrict network access. A local socket URL is specific to development. The migration role needs schema privileges.
- Supply independent high-entropy `SECRET_KEY` and `HANDOVER_SECRET` of at least 50 characters in the service secret manager. Keep them stable across workers. Never copy local demo secrets into a deployment.
- Explicitly set `DEBUG=false` in the process environment to prevent local `.env` loading. Supply exact hostnames without ports or wildcard suffixes in `ALLOWED_HOSTS`, including the [health probe host](https://render.com/docs/health-checks). In `CSRF_TRUSTED_ORIGINS` list exact HTTPS origins without paths. Verify the edge strips and sets `X-Forwarded-Proto` before enabling the blueprint's `TRUST_PROXY_HTTPS=true`. Only the public readiness path bypasses Django redirects behind that proxy. Verify the public edge redirects HTTP.
- Use a dedicated HTTPS hostname. Default production HSTS lasts one hour and covers subdomains. Django flags `security.W021` because preload is off. Only set `HSTS_PRELOAD=true` after confirming long-term HTTPS across subdomains. This opts into a one-year header and the preload directive. It does not register the site.
- For an authorized hosted demo after integration, enable `DEMO_MODE`, verify the target database and supply the four `DEMO_*_PASSWORD` variables from [the template](.env.example) privately to a one-off job. Use independent random passwords of at least 16 characters. Run `python manage.py seed_demo --allow-production` explicitly. Keep seeding out of builds and worker startup. The command preserves existing passwords and disabled locations. Use private interactive `changepassword` and `createsuperuser` commands for operator setup.

## Operations and recovery

- Schedule `python manage.py reconcile_expiry` **every minute** in `backend/` with the same application release and database. The default page is 100 IDs. Alert on errors and missed runs. Overlap and retries are safe. Also run `python manage.py purge_replays` regularly to remove metadata after its 24-hour lifetime. Neither job is installed by the blueprint. Coordinate 24-hour chat cleanup with comms.
- Monitor response status, latency, lock waits, connections and worker failures. Keep access logs free of request bodies, query strings, cookies, tokens and database parameters. Check the host, proxy and log drains separately from Django. Restrict operator access and keep debug tools disabled.
- Before migration, record the release revision and applied migrations. Confirm a recoverable provider snapshot or use `pg_dump -Fc` with private connection settings and restricted encrypted storage outside the checkout. Treat backups as sensitive. Rehearse `pg_restore --exit-on-error --no-owner --no-acl` into a **new isolated database**. Check migration state, counts, custody links, triggers, permissions and API smoke tests before relying on the backup. Archive listing alone cannot verify a restore.
- Inspect `migrate --plan` and test upgrades on a restored copy. On failure stop traffic and scheduled writers. Roll back the application only against a compatible schema. Otherwise use a reviewed forward repair or validate a separately restored database and reconcile intervening writes, especially custody and audit events, before switching. Resume workers, verify health and run expiry again.

## Release verification

Recheck `python manage.py check --deploy` with the actual flags, the exact host and scheme, two independent logins, secure cookies, logout revocation, admin assets, health failure handling and login throttling behind the real proxy. Keep docs disabled publicly. CI exercises strict deployment checks with synthetic hosts, student access disabled and temporary HSTS preload. Verify one-origin frontend routing separately. Use synthetic data only.
