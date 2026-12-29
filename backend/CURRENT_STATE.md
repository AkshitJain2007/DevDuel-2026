# Pingo handoff • 29 December 2026

**Phase 4 core hardening verified locally.** Integration owner Karthikk. Clean starting point `f128073` on `feature/pingo-core` after Phase 3C. No deployed URL yet. Read [AGENTS.md](../AGENTS.md), [BACKEND_BIBLE.md](BACKEND_BIBLE.md), [CONTRACT.md](CONTRACT.md) and [DECISIONS.md](DECISIONS.md) before editing.

## Working surface

|Local route|Verified behavior|
|---|---|
|`GET /api/v1/health`|Public PostgreSQL probe, 200 or sanitized 503|
|`GET /api/v1/auth/session`|Public bootstrap with nullable public user and masked csrfToken|
|`POST /api/v1/auth/login`|Seeded students only, required CSRF, session rotation and rolling IP and username limits|
|`POST /api/v1/auth/logout`|Revokes the session and returns a fresh anonymous bootstrap|
|`GET /api/v1/locations`|Student session required, enabled locations and current open capacity|
|`POST /api/v1/quests`|Ask, 201 PENDING or targeted HELD|
|`GET /api/v1/quests/mine?as=requester` or `?as=runner`|Own requests or linked work, including holds|
|`GET /api/v1/quests/{q}`|Participant detail with restricted parcelRef and canChat|
|`POST /api/v1/runs`|Ping, 201 OPEN with capacity 1–5 for 5, 10 or 15 minutes|
|`GET /api/v1/runs?locationId={uuid}`|Available runs excluding the caller's own|
|`GET /api/v1/runs/mine`|Current and recent runs with live availability|
|`GET /api/v1/runs/{r}/candidates`|Run owner only, own holds first and eligible pending previews|
|`POST /api/v1/runs/{r}/lock`|Owner stops intake, releases holds and keeps accepted work until the deadline|
|`POST /api/v1/runs/{r}/abort`|Owner ends an OPEN or LOCKED run. Collected and protected work stays linked|
|`POST /api/v1/quests/{q}/accept`|Add, 200 ACCEPTED with a fresh assignmentId|
|`POST /api/v1/quests/{q}/skip`|Eligible runner dismisses a candidate for one run and releases its own hold|
|`POST /api/v1/quests/{q}/cancel`|Requester cancels before collection. Current assignment closes and capacity returns|
|`POST /api/v1/quests/{q}/collect`|Assigned runner, 200 COLLECTED with the same assignmentId|
|`POST /api/v1/quests/{q}/code`|Requester only, 200 with code and expiresAt exactly once per issuance|
|`POST /api/v1/quests/{q}/verify`|Assigned runner, 200 COMPLETED with chat closed|
|`POST /api/v1/quests/{q}/report`|Participant only, 201 with a report UUID and OPEN status|

[Swagger](http://127.0.0.1:8000/api/docs/) and [schema](http://127.0.0.1:8000/api/schema/) are debug-only. [Admin](http://127.0.0.1:8000/admin/) is staff-only. Domain forms are read-only. Explicit single-record actions are described below.

## Phase 2A • internal interfaces

`core.api.mutation` guards strict DRF POSTs with locked student/session revalidation, 24-hour PostgreSQL replay and resource reauthorization. `core.access` supplies ordered workflow locks and owner, participant and recipient checks. Scope `chat` enforces the rolling 20-send limit. Scope `notice.read` enforces the recipient. Comms owns its models and routes.

For existing installations, run `.venv/bin/python manage.py migrate --plan` and `.venv/bin/python manage.py migrate --noinput` from `backend/`. Optional `.venv/bin/python manage.py purge_replays` removes expired replay metadata. Cleanup is unscheduled and key reuse works without it.

## Setup and startup

Use Python 3.11 explicitly. The verified checkout already has `backend/.venv` and an ignored owner-only `backend/.env`. For a fresh checkout with an existing local PostgreSQL database, start at the repository root.

~~~sh
python3.11 check_contract.py
python3.11 -m venv backend/.venv
cd backend
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python init_local.py
.venv/bin/python manage.py migrate --plan
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py seed_demo
.venv/bin/python manage.py runserver 127.0.0.1:8000
~~~

For subsequent starts from the repository root, run `backend/.venv/bin/python backend/manage.py runserver 127.0.0.1:8000`. Wait for the listening message before smoke tests. No Docker or global installs.

- `init_local.py` creates `.env` from [the example](.env.example) with fresh secrets and refuses to replace an existing file. Process environment takes priority. The local URL `postgresql:////tmp/pingo` uses the `/tmp` Unix socket, default port 5432 and the current OS user. Adjust `DATABASE_URL` privately before migrating on another machine. No SQLite fallback.
- Four synthetic student usernames are `requester_1`, `requester_2`, `runner_1` and `runner_2`. Read the matching `DEMO_<UPPERCASE_USERNAME>_PASSWORD` in the private file using a local editor. Either role is available to each student. Never print or share the file. Seeding preserves existing passwords and disabled locations. Main Gate, North Parcel Desk and Hostel Pickup Point are seeded. No runs or quests are seeded.
- No staff account was seeded. An authorized operator can run `.venv/bin/python manage.py createsuperuser` from `backend/` in a private interactive terminal. Choose a separate identity and unique password. Use a separate browser profile.
- Native PostgreSQL 18.6 has 23 migrations applied through `core.0005_reports_and_staff_resolution`. This adds reports, staff permissions, recorded returns and account audit links. Comms has no migrations yet.

### Expiry scheduling

From `backend/`, run `.venv/bin/python manage.py reconcile_expiry` once per minute with the application environment and PostgreSQL connection. The optional `--batch-size` accepts 1–100 due IDs per page and defaults to 100. Each transaction also locks the work linked to its runs. The command reports transitions and exits. It is safe to repeat or overlap, including after a failed batch. No scheduler has been installed. Workflow reads and writes enforce deadlines independently.

## Frontend integration

Use one origin. Proxy `/api/` to `http://127.0.0.1:8000`, preserving the full path, Host, Origin, Cookie, Set-Cookie and X-CSRFToken. With a local UI at `http://localhost:5173` the proxy should preserve `Host: localhost:5173`. If the proxy must rewrite Host, add only the exact browser origin to local `CSRF_TRUSTED_ORIGINS` and restart Django. Forward `/admin/` and `/static/` if needed. No CORS or frontend build is configured.

Use relative fetches with credentials. GET `/api/v1/auth/session` first. Keep `data.csrfToken` in memory, send it in `X-CSRFToken` on every JSON POST, and replace it after login and logout. Send an explicit JSON object, including `{}` on logout and other empty actions. Duplicate keys and extra query parameters are invalid. Refresh the bootstrap on CSRF failure and respect Retry-After. Never cache API responses.

### Pickup example

Use `/api/v1` and a new UUID `Idempotency-Key` per action. On timeout retry the identical body and key. Substitute the UUIDs returned by the API.

1. Requester posts `/quests` with `{"locationId":"<location>","parcelRef":"PKG-DEMO1","size":"SMALL","prepaid":true,"authorized":true}`.
2. Runner posts `/runs` with `{"locationId":"<location>","capacity":1,"durationMinutes":10}`, then fetches `/runs/{r}/candidates`.
3. Runner posts `/quests/{q}/accept` with `{"runId":"<run>","expectedStatus":"PENDING"}`. Use the exact candidate status. Refetch on 409 or 410. A successful retry returns current state.

For a targeted Ask, discover the run first and include its `runId`. Display `holdUntil` against `serverTime`. The runner can accept their HELD candidate even at zero free slots. A timed-out hold returns to the pool while the 30-minute request is timely. See [the frozen flow](CONTRACT.md) and `tests/test_workflow_http.py`.

### Run and request actions

Use the same CSRF and idempotency headers. Send `{"runId":"<run>"}` to `/quests/{q}/skip` and `{}` to `/runs/{r}/lock`, `/runs/{r}/abort` or `/quests/{q}/cancel`. Each returns 200 with the updated resource. Refresh candidates and availability afterward. Lock can return CLOSED immediately if no work remains. An aborted run may still have collected parcels to hand over. Cancelled assignments appear in runner history without renewed detail or chat access.

### Physical exchange

Use the accepted assignment UUID in `{"assignmentId":"<assignment>","authorized":true}` for collect. Only confirm actual authorized pickup. At exchange the requester checks the parcel and posts `{}` to code. Keep the six digits in memory for in-person display only. Never send them in chat, log them or store them. The runner submits `{"assignmentId":"<assignment>","code":"<six digits>"}` to verify. Keep the value a string. This confirms receipt within PINGO and cannot authorize courier pickup.

A lost issuance response requires a fresh intent after the 30-second cooldown. A retry with the original key returns `CODE_ALREADY_ISSUED`. Use the same key for a transport retry of verification, a new key for a corrected entry. Respect `Retry-After`. See [DECISIONS.md](DECISIONS.md) for timers and replay behavior.

### Report and resolve a pickup

Either current participant can POST `{"reason":"UNRESPONSIVE"}` to `/api/v1/quests/{q}/report` for ACCEPTED, COLLECTED or COMPLETED work. The other options are UNSAFE and WRONG_PARCEL. Use the usual CSRF and idempotency headers. The response data contains only `id` and `status` (OPEN). Refetch details on a hold. Disable actions when `onHold` is true and stop chat when `canChat` is false.

Use a separate staff session. Credentials and role grants are private operator setup. No persistent staff account was created.

|Admin task|Permissions and procedure|
|---|---|
|[Open reports](http://127.0.0.1:8000/admin/core/report/?state=open)|Active staff with `core.view_report` and `core.resolve_report` select one report, choose **Resolve one open report**, give the reason and confirm.|
|[Overdue custody](http://127.0.0.1:8000/admin/core/assignment/?overdue=yes)|`core.view_assignment` lists unresolved collections at least 30 minutes old, including disputed work.|
|[Student access](http://127.0.0.1:8000/admin/core/profile/)|`core.view_profile` and `core.deactivate_student` allow **Deactivate one student account** with a reason. Existing assignments stay intact.|

Dismissal rechecks deadlines. Cancellation needs explicit verification of non-collection. A manual return or delivery requires a non-sensitive evidence reference. Completed history can only be dismissed. See [resolution rules](DECISIONS.md#phase-3c--reports-and-staff-actions). Never include credentials, codes, private messages or personal details in staff notes.

## Checks executed locally

**Phase 4** passed **238/238** PostgreSQL tests in 42.364 s, including 48 workflow, mutation, report and lifecycle races, one concurrent login test and four multi-user loopback HTTP tests. Recheck focused coverage with `manage.py test tests.test_hardening tests.test_contract`. The full run used `manage.py test --verbosity 2`. Django removed the test database. Development counts stayed at four profiles, three locations, seven attempt windows and no workflow rows.

`manage.py check --database default`, `makemigrations --check --dry-run`, `migrate --check`, strict `spectacular --validate --fail-on-warn`, `pip check`, `python3 check_contract.py` and `python3.11 check_contract.py` passed. OpenAPI matches all 21 core operations on 20 paths. Checked required fields, nullability, headers, examples, status codes and anonymous denial. Four communications operations remain.

In a temporary checkout with synthetic configuration, all 23 migrations applied to a clean database. Offline `bash build.sh`, static collection, repeat seeding, two expiry passes, archive inventory, Gunicorn and WhiteNoise probes passed. The default deployment check reported only W021. Strict checks passed with temporary HSTS preload and student access disabled. With student access enabled, missing Notice storage correctly blocked release with `core.E001`. CI and Render YAML were checked locally. No remote CI, hosted TLS, scheduler, full restore or delivery verification.

Measured SQL statements per authenticated request on disposable PostgreSQL data, including transaction control. Nonempty discovery 7 → 6, candidates 8 → 7, Ping 26 → 25, Add 31 → 30, report 29 → 27, report retry 21 → 20. Runner history stayed at five with 100 returned records. Public list queries omit parcel labels and participant password hashes.

**Phase 3C** passed **220/220** PostgreSQL tests. The 38 new tests include 11 independent-connection races and a loopback HTTP flow with three student sessions and a disposable staff login. Focus with `manage.py test tests.test_reports tests.test_report_races tests.test_report_http`. Verified holds, quota, replay, invalidation, competing decisions, overdue filters, rollback, account deactivation and staff return without delivery. No permanent staff credentials were created.

`manage.py check --database default`, `makemigrations --check --dry-run`, `migrate --check`, strict `spectacular --validate --fail-on-warn`, `python3 check_contract.py` and `python3.11 check_contract.py` passed. Schema comparison matched all 21 core operations on 20 paths. Four communications operations remain. Migration 0005 preserved existing development counts. Django removed the test database. Notification calls were verified with mocks. Live requests reached the placeholder. No integrated delivery, remote CI or deployment was verified.

**Phase 3B** passed **182/182** PostgreSQL tests. The 34 new tests cover lifecycle actions, bounded expiry, rollback, nine independent-connection races and a three-user HTTP flow through handover after abort. Focus with `manage.py test tests.test_lifecycle tests.test_lifecycle_races tests.test_workflow_http`. Notification interface calls were tested separately from the live comms placeholder.

`manage.py check --database default`, `makemigrations --check --dry-run`, `migrate --check`, `spectacular --validate --fail-on-warn` (20 operations on 19 paths) and both contract checks passed. Development counts were unchanged and Django removed the disposable test database. No remote CI, scheduling, deployment or notification delivery was tested.

**Phase 3A** passed **148/148** PostgreSQL tests after a clean **117/117** baseline. The 31 new tests include nine independent-connection races and three-user loopback HTTP through completion. Focus with `manage.py test tests.test_custody tests.test_workflow_races tests.test_workflow_http`. Tests cover custody, visibility, exact deadlines, duplicate intents, contention, failure rollback and immediate invalidation. The live test reached the comms placeholder. Mocked interface tests verified recipients and rollback separately.

Local migration 0004 preserved development record counts. Django removed the disposable test database. `manage.py check --database default`, `makemigrations --check --dry-run`, `migrate --check`, `spectacular --validate --fail-on-warn` (16 operations on 15 paths) and both contract checks passed. No remote CI, deployment or delivery verification.

**Phase 2B** passed **117/117** PostgreSQL tests, including 38 new tests. Focus with `manage.py test tests.test_workflows tests.test_workflow_races tests.test_workflow_http`. Eight new races used separate connections. The three-user live HTTP test used isolated cookies and disposable data for open and targeted requests, acceptance, privacy, replay and logout. Django removed the test database. Local migration 0003 preserved development row counts.

`manage.py check --database default`, `makemigrations --check --dry-run`, `migrate --check`, `spectacular --validate --fail-on-warn` (13 operations on 12 paths) and both contract checks passed. The real comms placeholder emitted warnings during HTTP testing. No Notice delivery, remote CI or deployment was tested.

**Phase 2A** used the existing PostgreSQL installation. `manage.py test` passed **79/79** including 35 new tests. Run `manage.py test tests.test_mutations tests.test_mutation_races` to focus on them. Eleven race tests use separate connections. Identical concurrent requests committed once, different bodies gave one 409 and a rollback released the key to a waiter. Tests also covered permission changes during lock waits. Test-only views use an isolated URL configuration. Django removed `test_pingo`.

`manage.py check --database default`, `makemigrations --check --dry-run`, `migrate --check`, strict OpenAPI validation and both contract checks passed. Applying the additive replay migration preserved four profiles, three locations and zero workflow rows. No Phase 2A remote CI run.

### Phase 1 baseline

From `backend/` with `.venv/bin/python` as the interpreter

- `manage.py check --database default`, `manage.py makemigrations --check --dry-run`, `manage.py migrate --check` and `manage.py showmigrations` passed with no pending changes. `manage.py seed_demo` created four students and three locations, then zero and zero on repeat.
- `manage.py test` passed **44/44** on disposable PostgreSQL `test_pingo`, which Django removed. This includes six concurrent login attempts with five allowed, one limited. The local role needs CREATEDB. Never authorize replacement of an existing test database containing work.
- `manage.py spectacular --validate --fail-on-warn --file /dev/null` passed. Both `python3 check_contract.py` and `python3.11 check_contract.py` from the root verified three JSON examples. `-m pip check` found no broken requirements.
- With the development server running, `.venv/bin/python tests/smoke_http.py` passed with two independent cookie jars, including CSRF rejection, login, session, locations, logout, re-login and revocation. Allow 60 seconds between repeated runs for the shared login limit. Swagger HTML, four local assets and the five-path schema returned 200. Generated JavaScript syntax and CSRF interception were checked separately. The browser automation host was unavailable for interactive rendering.
- The first GitHub Actions run exposed a missing admin CSS manifest on clean checkouts. Development and CI use Django static file finders. Production uses WhiteNoise and requires `collectstatic` during the build.
- Local `bash build.sh` with the pinned environment and production flags completed. `manage.py check --deploy` reported only `security.W021` with preload intentionally off. With temporary independent secrets and preload enabled for the check, `check --deploy --fail-level WARNING` passed. Loopback Gunicorn verified proxy headers, secure cookies, protected docs, WhiteNoise and direct 200/503 probes with a valid and an absent database socket. No public TLS or hosting test. Render YAML was checked locally only.

## Next owner and limits

Next apply the teammate's Notice migration in a disposable integration database. Verify the targeted Ask insert, replay and rollback using [the handoff](TEAMMATE_HANDOFF.md#pickup-integration). Then verify the four comms routes and rehearse the browser flow with the frontend team. Keep chat and notifications unavailable in the UI even when `canChat` signals eligibility. Staff provisioning, scheduling, backups and hosting remain operator work. See [DEPLOYMENT.md](DEPLOYMENT.md).
