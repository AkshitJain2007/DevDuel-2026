# Pingo • backend engineering guide

**Decision baseline 1.0 | 28 December 2026 | Phase 1 implemented locally • see CURRENT_STATE.md**

A student is already at Main Gate with room for one parcel. Two hostel residents ask at once. Pingo must tell exactly one person that the slot is reserved, tell the other what to do next, and keep a record of who actually took the parcel. That is the demonstration to build around.

## 1. Product decisions

|WhatsApp failure|Replacement|Observable proof|
|---|---|---|
|Old “at gate” messages look current|Server expiry plus current availability|Expired run disappears even with worker paused|
|Private requests compete silently|Short reservation followed by explicit Add|Second phone receives a conflict immediately|
|Nobody volunteers yet|Ask without a target, expires automatically|Later runner sees a pending quest|
|Stranger sees sensitive details|Alias, size and location preview, private assignment thread|Third account sees no reference or chat|
|“Picked up” mistaken for “delivered”|Separate collection and recipient confirmation|Collected parcel survives expiry|
|Student closes app|Persistent notices and status on return|Reload restores state|

Follow the user brief for role names. The supplied v0.1 swaps them. Use runner/requester in code and action verbs in UI. Keep Ask, Ping, Add, Skip, lock, abort, chat and history. Defer edit (cancel and recreate before acceptance), calling, maps, payments, production registration, delivery integrations and push. Provide a shareable link to the app home with no private data so existing groups can recruit users. A student can still collect independently after cancelling an uncollected request. Show that explicitly.

**Operating boundary.** Synthetic accounts and simulated prepaid parcels only. Require permission at Ask and collection. If the courier requires the recipient or any delivery OTP, refuse proxy collection and cancel or abort. Pingo cannot grant permission, verify physical presence or protect against colluding users. An app code records confirmation, never authorizes courier release. A campus pilot requires written gate/courier rules, verified student identity, consent, incident handling and retention review. Do not claim those in the demo.

## 2. Architecture and build order

Choose Python 3.11, Django 5.2 LTS on a patched release, Django REST Framework, psycopg 3, managed PostgreSQL, Gunicorn and WhiteNoise for a static frontend build. Pin tested dependencies in the repo. Django supplies migrations, sessions, password handling and a staff interface. One transactional database owns capacity, chat and notices. Keep secrets and business decisions on the server.

```mermaid
flowchart TD
  A[Mobile browser] --> B[Same origin HTTPS]
  B --> C[Frontend build]
  B --> D[Django REST API]
  B --> E[Staff admin]
  D --> F[Workflow services]
  E --> F
  G[Expiry command] --> F
  F --> H[(PostgreSQL)]
  D --> I[Chat and notices]
  I --> H
```

**External services.** Use Render web service and managed PostgreSQL in the same region as the deployment target, subject to account availability. A scheduled management command reconciles deadlines every minute where scheduling is available. No chat vendor, SMS gateway, separate auth provider, LLM API, Redis or WebSocket service needed. Chat history fits a small table. Polling is near-live with up to one polling interval of normal delay. Closed browsers receive nothing until reopened. If the frontend needs SSR, keep its runtime and proxy /api and /admin to Django under the same public host. Confirm the frontend build command and output directory before configuring hosting.

**First working slice.** Create the deployment and DB immediately. Deploy health, CSRF bootstrap, seeded login and one location. Have the frontend call these from a phone before styling the rest. Next implement open Ask → Ping → Add → collect → verify. Add targeted holds, races, abort and expiry. Connect the teammate modules. Finish with staff resolution and rehearsal. Never leave a fake success button enabled.

## 3. Data model

Use Django User internally, a one-to-one Profile with public UUID and alias, and standard staff permissions. Expose only public UUIDs. All domain tables use UUID PKs and timezone-aware timestamps. Protect custody records from cascade deletes. Use check constraints on enum domains and bounds.

|Table|Fields and integrity|
|---|---|
|Location|name unique, enabled. Disabling stops new work, preserves handover|
|Run|runner FK, location FK, capacity 1–5, status, created_at, expires_at, ended_at. Partial unique runner while OPEN or LOCKED|
|Quest|requester FK, location FK, parcel_ref, size, prepaid, authorized, status, run nullable FK, hold_until nullable, expires_at, updated_at, on_hold. Partial unique per requester for live states. Unique live parcel_ref for synthetic globally unique labels|
|Assignment|quest FK, run FK, accepted_at, collected_at, completed_at, released_at, release_reason. Unique quest where released_at and completed_at are null. Keep prior attempts|
|Skip|unique (run,quest), no global mutation|
|Handover|assignment unique FK, keyed digest, generation UUID, expires_at, failed_count, blocked_until, used_at|
|Message|assignment FK, sender FK, body, created_at. Index assignment, created_at, id|
|Notice|recipient FK, quest nullable FK, kind, created_at, read_at. Index recipient, created_at, id|
|Report|quest FK, reporter FK, reason enum, opened_at, resolved_by, resolution, resolved_at. One open per quest|
|Event|actor nullable for system, quest/run, action, old/new status, reason, request_id, time. Append only, no chat, code or input dump|
|Replay|actor, path, method, key unique together, keyed request fingerprint, outcome, resource ID, expires_at. No raw payload or code|

Index Quest(location,status,expires_at), Quest(run,status), Quest(requester,updated_at), Run(location,status,expires_at), Assignment(run,released_at). Keep assignment.run equal to quest.run while active. A HELD quest needs a run and hold deadline. PENDING has neither. ACCEPTED and COLLECTED require a live assignment. COMPLETED retains historical linkage. Released work clears current linkage. Cancelled assigned work stays visible in runner history via Assignment, with no renewed private access.

**Capacity** = total minus HELD, ACCEPTED and COLLECTED for that run after reconciling due holds. Display zero available unless OPEN and before cutoff. Compute from rows under the run lock for writes. No independent decrement counter to drift. Slots measure simultaneous load. Limit one live request per student and one live run. Also reject new runs while an earlier unresolved assignment exists. A student can help others while asking someone else.

## 4. Transitions and clocks

|Trigger|Guard|Commit together|
|---|---|---|
|Ask|Enabled location, valid synthetic label, prepaid, permission|PENDING for 30 min, or reserve targeted run for up to 60 s as HELD|
|Ping|Eligible runner|OPEN for 5/10/15 min, default 10 and capacity 2 in UI|
|Add|Owner of matching OPEN run, no self, no skip, unexpired, free slot or own valid hold|ACCEPTED, attach fresh assignment, clear hold, notify requester|
|Skip|Owner, eligible candidate|Save skip, release own hold only, return PENDING if still timely|
|Hold timeout|At earliest of hold, quest and run deadline|Release to open pool or EXPIRED. UI explains fallback before Ask|
|Lock|OPEN owner|LOCKED, release holds, keep accepted work. Collection allowed until original deadline|
|Cancel|Requester, before collection|CANCELLED, close active assignment, release once, notify|
|Abort or run timeout|OPEN or LOCKED|ABORTED or EXPIRED, release holds and uncollected assignments to PENDING if quest time remains, otherwise EXPIRED. Keep collected work linked|
|Collect|Current runner before run deadline, OPEN or LOCKED, authorized|COLLECTED with timestamp. Quest deadline no longer matters|
|Verify|Current runner, COLLECTED, valid app code|COMPLETED, mark used, close assignment and chat, notify both|
|Finish|LOCKED and no remaining work|CLOSED. Preserve ABORTED/EXPIRED status for historical runs|

Run expiry ends intake even when a report is open. Freeze reported work against automatic reassignment. Staff handles it explicitly. Once 30 min past collection without completion, flag overdue in staff filters and show report action. Never automatically transfer custody. If a runner physically collected just as a network failure or cancellation occurred, stop further pickup, report immediately and reconcile manually. A database cannot observe the physical exchange.

## 5. Transaction recipe for Karthikk

1. Authenticate, validate shape, check throttle. Begin transaction.atomic. Claim Replay via unique constraint and savepoint. Serialize concurrent retries. Recheck permissions before returning a prior outcome.
2. For creates lock actor if needed for quota. For workflow writes lock affected Run rows in UUID order, then Quest rows in UUID order, then Assignment and Handover. Discover IDs first and reread after locking. If linkage changed, roll back and retry from discovery. Never acquire a run lock while holding a quest lock. For two contenders on different runs the shared quest lock decides.
3. Read current server time **after** waiting for locks. Reconcile due rows under lock. Deadline equality means expired. Recheck owner, location, self, state, report, current assignment ID and capacity. Own hold converts in place even when available is zero. Never steal another run’s hold. Reject a stale held acceptance after expiry and require refresh before a fresh Add.
4. Persist changes, Event, Notice and replay outcome in one transaction. Map known unique violations to stable conflicts after rollback. Commit housekeeping and failed-code counters even when returning a client error. Raising an exception inside atomic can undo them. Retry transient deadlocks at most twice with jitter. Return 503 if unresolved.
5. Expiry command scans due IDs in small batches and invokes the same services. On reads exclude stale availability immediately and reconcile relevant state before serialization. Scheduler delay cannot grant access. Run the command twice in tests. Never put a sleep timer inside a request.

**Proof to show judges.** Use Django TransactionTestCase against PostgreSQL, separate DB connections and a thread barrier. Race two distinct students against capacity one. Assert one 201, one FULL, one live hold, one free-slot loss. Then race two runs on one PENDING quest. Assert one acceptance and one TAKEN, with losing run unchanged. SQLite cannot validate this locking design.

## 6. Authentication, trust and recovery

- Seed at least four synthetic students (two runners, two requesters) and a separate private staff operator. Use Django password hashing, unique usernames and a management command reading credentials from deployment secrets. Supply demo student logins privately in submission instructions. Shared credentials permit impersonation within that demo. Give judges a dedicated set. Never share staff credentials or reuse real passwords.
- Enforce CSRF explicitly on anonymous login as well as authenticated mutations. Use Django login/logout, HttpOnly secure session cookie, SameSite=Lax, HTTPS, explicit hosts and trusted origins. Configure proxy headers only behind a trusted proxy. Disable DEBUG, use environment secrets, redact credentials, bodies, cookies and codes from logs. No wildcard CORS. Keep the dev frontend on a proxy to Django.
- Centralize visibility and command guards. Filter querysets before lookup. A UUID is no permission. Staff cannot browse private chat through generic model admin. Disable raw lifecycle edits and deletion. No client-supplied user, status, staff flag or capacity balance.
- Issue a cryptographically random six-digit app code using Python secrets, allow leading zeros, expire after 5 minutes. Store only HMAC-SHA256 with a dedicated secret over assignment ID, generation and code. Compare with compare_digest. Replace generation on reissue after a 30s cooldown. Five failed checks block for 10 minutes across reissues. Lock row and commit failures. Invalidate on success, dispute or assignment change. Show only to recipient at exchange. Recipient checks parcel then tells runner in person. Never send via chat. This is receipt acknowledgement, not proof of identity.
- Initial abuse limits per account, plus login IP and username limits. Start with 5 login attempts/minute, 5 Ask or Ping attempts/minute each, 20 chat sends/minute and 3 reports/hour. Use shared DB-backed counters with atomic updates for strict limits. Do not trust arbitrary forwarded IP headers. Provide Retry-After. Render plain text only. Block obvious codes, URLs and phone numbers. Filtering cannot detect every secret.
- Report accepted, collected or completed work. Freeze actions, invalidate code, notify staff via filtered admin list. Staff action requires permission, actor, timestamp and reason. Dismiss restores prior state with fresh expiry reconciliation. Cancel only verified uncollected work. For collected work require documented return or delivery evidence before manual closure, record explicit STAFF_RESOLVED event and show resolution in notices. Never silently mark a disputed parcel delivered. For already completed work retain completion history. Disable abusive accounts without dropping assignments.
- Purge demo chat and expired replay records after 24 hours via command, reset synthetic data between rehearsals only. Do not reset during judging. No screenshots containing credentials. Retain audit until demo teardown.

## 7. Two backend owners

|Karthikk • core and release|Teammate • communication and QA|
|---|---|
|backend/config, core, manage.py, dependency lock, deployment, CI, seeds|backend/comms including its own migrations, backend/qa, backend/docs/demo.md|
|Auth, locations, runs, quests, expiry, handover, reports, staff, replay, throttles|Message and Notice models, serializers, routes, polling pagination, read state, synthetic test data examples|
|Core migrations, transaction tests, access helpers and final merge|Comms tests, phone rehearsal, document results and demo script|
|Both contracts, root URL includes and app registration|Never edit root settings, core models, dependencies, contracts or frontend|

**First shared commit.** Karthikk creates apps, initial core migration, installs comms, mounts comms.urls before generic quest routes and provides the following Python interfaces. Teammate branches from this commit. Until then she can prepare response examples and test cases. No parallel edits to shared files.

```python
# core/access.py supplied by Karthikk
chat_assignment(*, user, quest_id, assignment_id, for_write=False)  # returns Assignment or API error
public_user(user)  # returns {id, alias}
# core/api.py supplied by Karthikk
ok(data, status=200)  # response envelope
mutation(scope)  # decorator, transaction, replay and throttling
# comms/services.py supplied by teammate
notify(*, recipient_id, kind, quest_id=None)  # insert Notice in caller transaction
```

Assignment exposes quest.requester_id and run.runner_id (internal Django user PKs). Use settings.AUTH_USER_MODEL. Core never has an FK to comms. Import notify inside core service functions. Comms migration depends on core initial migration only. For sends call chat_assignment with for_write=True inside mutation. Helper locks and rechecks assignment membership and dispute status. Derive recipient from the other participant. Never trust a sender ID from JSON. Notify with kind MESSAGE and no body. For reads filter by exact assignment so a replacement runner cannot see prior history.

**Branch practice.** Fork origin is karthikksabari/DevDuel-2026, upstream AdrikaJaiswal/DevDuel-2026. Verify actual default branch and folder case. Use feature/pingo-foundation then feature/pingo-core and feature/pingo-comms from shared baseline. Open focused PRs to the agreed team repository. Only Karthikk resolves shared wiring. No force pushes. Run python check_contract.py from root on every PR.

## 8. Release plan • IST

|Target|Exit condition|
|---|---|
|Dec 28 first 45 min|Agree role mapping and contract. Confirm submission cutoff, public repo creation date after release, frontend stack and hosting access|
|Next 90 min|Live health, seeded two-browser login, locations and initial migrations. Share actual base URL|
|Tonight|One complete happy path on staging. Teammate delivers chat and notice PR|
|Dec 29 by noon|Merge modules, verify mobile session and race tests, abort and dispute flows|
|By 15:00|Feature freeze. Fix critical bugs only. Test clean deployment and judge accounts|
|By 17:00|Rehearse and record. README, diagrams, links and limitations ready|
|By 19:00|Submit and reopen each link incognito. Keep buffer before estimated 21:00–22:00 cutoff|

**Deployment runbook.** Hosting dashboard needs DATABASE_URL, SECRET_KEY, HANDOVER_SECRET, ALLOWED_HOSTS, CSRF_TRUSTED_ORIGINS, DEBUG=false, DEMO_MODE=true and seed credentials. Keep .env ignored. Build frontend with its checked-in lockfile, point Django templates and static settings at its actual build, run collectstatic --noinput. Serve SPA fallback last, exclude /api, /admin and static assets. From backend run python manage.py check --deploy with production settings, python manage.py migrate --noinput once per release, python manage.py seed_demo once, gunicorn config.wsgi:application --bind 0.0.0.0:$PORT. Schedule python manage.py reconcile_expiry. Commands assume planned modules exist. Check host sleep, DB lifetime and connection limits before relying on them. Test deep links, HTTPS cookies and refresh after restart. Keep previous release and backup, use additive migrations, restore previous application only against compatible schema.

**Release gates.** Run python manage.py makemigrations --check --dry-run and python manage.py test against disposable Postgres. CI must also check contract copies. Record actual pass/fail and commit in CURRENT_STATE.md.

|Test|Expected evidence|
|---|---|
|Login/logout, forged actor, missing CSRF, outsider ID|Revoked session fails, 400/403/404, no private data|
|Replay after timeout, different payload same key|Single mutation, KEY_REUSED on mismatch|
|Self, wrong gate, disabled gate, COD, duplicate label|No assignment or capacity change|
|Two race cases in §5, Add after lock, stale expectedStatus|Exactly one winner, stale action cannot silently reassign|
|Skip, expiry, abort twice, cancel versus collect|Single release, no cancelled and collected combination|
|Chat after reassignment, history cursor, notice ownership|Old messages invisible, no duplicate pages, private read state|
|Incorrect, expired, reissued, replayed code|Counters persist, no duplicate completion|
|Report then staff intervention|Frozen work, reason and actor in audit, no public override|
|Offline, mobile refresh, closed tab, worker paused|No false success, notices on return, expired runs unavailable|

**At 10×.** 100 visible chat screens polling every 2s produce about 50 reads/s before other traffic. Measure p95 latency, DB connections, slow queries and lock wait first. Reduce idle polls, use cursor deltas and indexed joins, then consider SSE for invalidation. Keep writes transactional. Never cache authoritative capacity.

**Video, about 3 minutes.** 0:00 show a buried gate message and explain the wasted walk. 0:20 open one slot. 0:40 show two phones competing and loser fallback. 1:10 Add, chat, lock. 1:40 collect and show that abort preserves custody. 2:05 recipient checks parcel and shares app code. 2:30 verify both histories. 2:45 explain row locks, synthetic identities and lack of background push. Record only working behavior.

**README checklist.** Problem and switching reason, role glossary, diagram, local setup, environment names, seed and test commands, live link, judge access instructions, video link, architecture trade-offs, observed test results, exact AI tools actually used and who reviewed their output. No real student information. Confirm public repository and 2–5 minute video access in a signed-out browser.
