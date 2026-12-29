# Comms handoff • Phase 4

Phase 4 hardening builds on `f128073`. Apply core migrations through `core.0005_reports_and_staff_resolution` for the complete pickup flow. Check with `.venv/bin/python manage.py showmigrations core`.

## Ownership and branch point

|Owner|Paths and changes|
|---|---|
|Karthikk|`backend/config/`, `backend/core/`, `backend/tests/`, management entry point, environment, dependencies, CI, deployment, integration notes and both contract copies|
|Comms teammate|`backend/comms/` including its tests and migrations, `backend/qa/` and `backend/docs/demo.md`|
|Frontend team|UI and development proxy|

Work on `feature/pingo-comms` from the team's agreed baseline. One writer per file. Open a focused PR to the agreed integration branch with migration, test results, pending dependencies and demo notes. Leave settings, parent URLs, contracts and core migrations to Karthikk.

## Setup and checks

From the repository root, use Python 3.11 and an existing local PostgreSQL database. The generated connection assumes Postgres.app on `/tmp` with database `pingo`. Change your private `backend/.env` for another local PostgreSQL connection before migrating.

~~~sh
python3.11 check_contract.py
python3.11 -m venv backend/.venv
cd backend
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python init_local.py
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed_demo
.venv/bin/python manage.py runserver 127.0.0.1:8000
~~~

Run setup once. For accounts and frontend calls see [CURRENT_STATE.md](CURRENT_STATE.md). In another terminal from `backend/`, use `.venv/bin/python manage.py check`, `.venv/bin/python manage.py makemigrations --check --dry-run`, `.venv/bin/python manage.py spectacular --validate --fail-on-warn --file /dev/null` and `.venv/bin/python manage.py test`. Use `test comms` to focus on your suite after adding tests. The local role needs permission to create the disposable test database. Use synthetic fixtures only.

## Model and URL boundary

`comms` is installed. Parent routing includes `comms.urls` at `/api/v1/` before core. Add relative Django paths there, e.g. `quests/<uuid:q>/messages`, `notifications` and `notifications/<uuid:n>/read`. No trailing slash. These routes are **pending**. Keep incomplete operations out of the published schema.

~~~python
from django.conf import settings
from core.models import Profile, Location, Run, RunStatus, Quest, QuestStatus, ParcelSize, Assignment
from core.access import public_user, chat_assignment
from core.api import ApiError, ok, mutation
~~~

- Use `settings.AUTH_USER_MODEL` for sender and recipient FKs. Django user PKs are internal. `user.profile.id` is the public UUID. Domain records use UUID PKs.
- `Assignment.quest.requester_id` and `Assignment.run.runner_id` are the two internal participant IDs. A replacement has a new assignment ID. Keep message history tied to the exact assignment.
- Generate `.venv/bin/python manage.py makemigrations comms` and inspect the result before applying. Depend on `("core", "0001_initial")` and Django's swappable user dependency. No dependency on future core migrations. Core has no FK back to comms.
- Message needs assignment, sender, body and creation time. Index `(assignment, created_at, id)`. Notice needs recipient, optional quest, kind, creation and read timestamps. Index `(recipient, created_at, id)`. Protect custody links and keep private messages out of admin.

## Shared Python interfaces

|Call|Behavior|
|---|---|
|`public_user(user)`|Returns only `{id, alias}` from an authorized student's profile.|
|`chat_assignment(*, user, quest_id, assignment_id, for_write=False)`|Returns the exact current Assignment with quest and run, or raises DRF NotFound for invisible, released, disputed, mismatched or closed access. Uncollected work requires a timely OPEN or LOCKED run. Collected custody can outlive run expiry.|
|`ok(data, status=200)`|Returns a DRF Response with data and serverTime. Use 201 for a new message.|
|`ApiError(code, message, status, fields=None)`|Raise for a contract error with a safe public message. The global handler supplies serverTime.|
|`@mutation(scope, *, status=None)`|Decorate DRF APIView.post. Core validates input, locks and reauthorizes, calls the write handler only for a fresh intent and wraps the public result with `ok`.|
|`comms.services.notify(*, recipient_id, kind, quest_id=None)`|Teammate replaces the explicit NotImplementedError with one Notice insert in the caller's transaction. Use the internal User PK and optional quest UUID. Propagate failures. Core imports inside `core.transitions.record`.|

### Pickup integration

Use the [pickup example](CURRENT_STATE.md#pickup-example) or `tests/test_workflow_http.py` to obtain a real accepted quest and its `assignmentId`. Pass those exact UUIDs to `chat_assignment`. A hold only grants a candidate preview. A released assignment loses access even if the same request is later accepted again.

Core calls `notify` for HELD to the runner, ACCEPTED to the requester, RELEASED or EXPIRED to the requester, and RUN_ENDED to the runner with `quest_id=None`. Write synchronously in the existing transaction. Never send a body or parcel label in a notice. The debug placeholder produces a warning and an audit marker only. There is no delivery or backfill. With debug off, the placeholder rolls back the transaction and a hosted demo fails deployment check `core.E001`.

**First integration action** — Apply the teammate's initial migration to disposable PostgreSQL. Exercise targeted Ask with the real hook and assert one HELD Notice for the runner, none extra on replay, and no committed rows when insertion fails. Replace the temporary `CommsBoundaryTests` with persistence tests, remove the sentinel handling in `core.transitions` and rerun all workflow and HTTP tests. Include the two-recipient failure cases below. Confirm the hosted demo deployment check passes with the real model.

A held skip, lock or abort uses RELEASED for the affected requester, or EXPIRED if the request cutoff has passed. A pending skip sends nothing. Cancellation of held or accepted work sends CANCELLED to the linked runner. Loss of the link revokes details and chat even when a cancelled preview remains in history. Show a generic notice if detail returns 404. Replayed actions and overlapping expiry batches must create no duplicate notices.

### Custody integration

Collect calls `notify` with COLLECTED for the requester. Successful verification calls it with COMPLETED once for each participant. Code issuance and failed checks send nothing. Chat stays assignment-scoped through collection, even after run expiry, and closes on completion or dispute. Never put handover values in messages, notifications, analytics or logs. Test both completion inserts and rollback of the first if the second fails. The core HTTP example is `tests/test_workflow_http.py`.

### Reports and staff decisions

Opening a report calls `notify` with REPORTED for the other participant. The staff queue is the filtered Django Admin list. A successful staff decision sends RESOLVED to both participants. Carry only the quest UUID and notice kind. Keep reasons, reporter identity, evidence and staff details private. Refetch visible details after each notice. Dismissal can also trigger a release or expiry.

Test both chat reads and sends against `chat_assignment` during a hold and after return. Verify one notice per recipient on commit, none on replay or rollback, including failure on the second resolution insert. The four comms operations remain pending.

### Integrating a POST

Keep the default student session authentication and permissions. Send the latest `X-CSRFToken` and a fresh UUID `Idempotency-Key` per intent. Retry with the same JSON and key. See [DECISIONS.md](DECISIONS.md) for replay and lock semantics. Use named URL captures `q` and `n` exactly as above.

`core.api.CoreView` provides the core JSON parser and rejects missing POST bodies, duplicate keys and unexpected query strings. For a combined GET/POST view with filters set `accepts_query = True` and validate each GET parameter explicitly, including duplicates. Use `StrictInputSerializer` for POSTs. Give choice fields safe, fixed validation messages.

The following outlines the **future teammate view methods**. The serializers, models and persistence functions belong to comms. The executable test doubles in `tests/test_mutations.py` demonstrate both interfaces without adding routes to the app.

~~~python
from django.shortcuts import get_object_or_404
from core.api import mutation
from core.serializers import StrictInputSerializer

# Inside the message APIView
serializer_class = SendInput  # StrictInputSerializer with assignmentId (UUID) and body

@mutation("chat")
def post(self, request, q, *, data, access):
    # access is the locked Assignment. Persist the message and notify together.
    return save_message_and_notify(assignment=access, sender=request.user, body=data["body"]).pk

def mutation_data(self, *, user, access, resource_id):
    row = get_object_or_404(Message, pk=resource_id, assignment=access, sender=user)
    return MessageSerializer(row).data

# Inside the read acknowledgement APIView
serializer_class = StrictInputSerializer  # accepts {}
notice_queryset = Notice.objects.all()

@mutation("notice.read")
def post(self, request, n, *, data, access):
    mark_read_once(access)  # access is the recipient's locked Notice
    return access.pk

def mutation_data(self, *, user, access, resource_id):
    return NoticeSerializer(access).data
~~~

- `chat` returns 201. Core calls `chat_assignment(user=request.user, quest_id=q, assignment_id=data["assignmentId"], for_write=True)` on first use **and replay**. Use the provided row directly. Derive the other internal participant from `access.quest.requester_id` and `access.run.runner_id`. Insert a `MESSAGE` Notice with no message text in the same transaction.
- `notice.read` returns 200. Core filters `notice_queryset` by `pk=n, recipient_id=request.user.pk` and locks the match. Unknown and invisible resources return 404. Set the read timestamp only if missing, including across distinct intents.
- Keep serializers and `mutation_data` read-only. Return a public dict containing the exact `id`. Raise `NotFound` or use Django's `get_object_or_404` if a prior resource is gone. The handler returns a UUID, never a Response. Propagate persistence failures. Core owns the outer transaction and lock order. Do not decorate dispatch, add another outer transaction, acquire the same lock set again or send external effects inside a retriable handler.

## Data and test cases

For GET messages require `assignmentId` and filter by the authorized assignment before pagination. Filter notices by recipient before lookup or marking read. Return newest 30 by descending `(created_at, id)` with an opaque older-page `next` cursor. Trim plain text to 1–300 characters, reject obvious codes, contact links and phone numbers, and never log message content. The UI polls visible chat every two seconds. See [CONTRACT.md](CONTRACT.md) for all kinds and response shapes.

Example future message POST body and notice page, both synthetic

~~~json
{"assignmentId":"a101a101-1234-4134-9123-000000000001","body":"I am near the pickup desk."}
~~~

~~~json
{"data":{"items":[{"id":"b202b202-1234-4134-9123-000000000002","questId":"c303c303-1234-4134-9123-000000000003","kind":"MESSAGE","createdAt":"2026-12-28T12:00:00Z","read":false}],"next":null},"serverTime":"2026-12-28T12:00:01Z"}
~~~

Test outsiders, reassignment, disputes, completion, duplicate timestamps, private read state, repeat sends and Notice rollback. Use `Client(enforce_csrf_checks=True)` and demo profiles with configured usernames and `is_demo=True`. Direct database fixtures can supply lifecycle states without API coverage. Record blocked integration cases in your PR.
