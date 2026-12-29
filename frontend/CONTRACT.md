# Pingo API v1 • integration baseline • 28 Dec 2026

Proposed implementation target. No endpoint is claimed live. Backend owns this file. Copy byte for byte to frontend/CONTRACT.md. Change both in one reviewed PR. A breaking change needs v2 or coordinated replacement before launch.

## Vocabulary and transport

Pickr = runner (Ping / At Gate). Pingr = requester (Ask). The earlier prototype labels are reversed. Use action labels “Collect for others” and “Request pickup” until the team aligns. One account can do either. Never send a role or actor ID to authorize an action.

Same origin /api/v1, no trailing slash. JSON, camelCase, UUID strings for IDs, UTC ISO 8601 Z timestamps, integer counts. Include credentials on every fetch. GET auth/session first, including when anonymous. Send returned csrfToken as X-CSRFToken on every POST including login. Replace token after login/logout. No localStorage credentials. Cache-Control: no-store. Never cache API responses in a service worker.

GET and POST actions return 200, creations marked + return 201. All successes wrap the stated result in data and include serverTime. [] means an array. Keys shown are required unless marked ?. T|null means required but nullable. Empty POST body is {}. Reject unknown fields. Use Idempotency-Key (fresh UUID per intent, identical across retries) on every POST except auth. Scope to user, method and path. Same key and different body returns 409 KEY_REUSED. Preserve successful effect for 24h. Re-authorize before replay. Never replay a secret. Code issuance replay returns 409 CODE_ALREADY_ISSUED. A failed verification retry with the same key counts once.

```json
{"data":{"id":"a101a101-1234-4134-9123-000000000001","name":"Main Gate","openRuns":1,"openSlots":2},"serverTime":"2026-12-28T12:00:00Z"}
```
Above is one Location shown in isolation. GET /locations wraps an array.
```json
{"error":{"code":"FULL","message":"Last slot taken. Choose another run or post an open request.","fields":{}},"serverTime":"2026-12-28T12:00:01Z"}
```

400 INVALID (fields maps field to string), 401 LOGIN_REQUIRED, 403 CSRF / FORBIDDEN / SELF, 404 NOT_FOUND for unknown or invisible objects, 409 FULL / TAKEN / DUPLICATE / RUN_EXISTS / CLOSED / INVALID_STATE / KEY_REUSED / CODE_ALREADY_ISSUED / CODE_INVALID / ON_HOLD, 410 EXPIRED / CODE_EXPIRED, 429 LIMITED with Retry-After seconds, 503 UNAVAILABLE. Refresh session on CSRF. On 409/410 refetch before offering a new action. Retry timeouts with original key. Show offline/stale banner and disable writes when offline.

## Exact shapes

```text
User = {id,alias}
Session = {user:User|null,csrfToken:string}
Location = {id,name,openRuns:int,openSlots:int}
Run = {id,runner:User,locationId,capacity:int,available:int,status:OPEN|LOCKED|EXPIRED|ABORTED|CLOSED,expiresAt}
Quest = {id,requester:User,locationId,size:SMALL|MEDIUM,status:PENDING|HELD|ACCEPTED|COLLECTED|COMPLETED|CANCELLED|EXPIRED,runId:id|null,runner:User|null,expiresAt,holdUntil:timestamp|null,assignmentId:id|null,onHold:bool,updatedAt}
Detail = {quest:Quest,parcelRef:string|null,canChat:bool}
Message = {id,assignmentId,sender:User,body:string,createdAt}
Notice = {id,questId:id|null,kind:HELD|RELEASED|ACCEPTED|COLLECTED|COMPLETED|CANCELLED|EXPIRED|MESSAGE|REPORTED|RESOLVED|RUN_ENDED,createdAt,read:bool}
Page<T> = {items:T[],next:string|null}
```

All unspecified scalar values are strings. Alias is synthetic. Run and Quest contain no contact or order details. parcelRef is a synthetic lookup label, visible only to requester and current accepted/collected runner. Never expose a courier code. assignmentId is present from acceptance through completion. holdUntil only applies while HELD. runId and runner are null when unassigned. expiresAt is the deadline to find a runner, ignored after acceptance.

## Routes relative to /api/v1

|Method and path|Body or filter|Result and access|
|---|---|---|
|GET /health|none|{ok:true} public, DB readiness, 503 on failure|
|GET /auth/session|none|Session public|
|POST /auth/login|{username,password}|Session, seeded demo students only|
|POST /auth/logout|{}|Session with null user|
|GET /locations|none|Location[] all enabled, including zero|
|GET /runs|?locationId=UUID|Run[] open, unexpired, available, excluding own|
|GET /runs/mine|none|Run[] current and recent|
|POST /runs +|{locationId,capacity,durationMinutes}|Run, capacity 1–5, duration 5, 10 or 15|
|GET /runs/{r}/candidates|none|Quest[] owner only, own holds first then eligible open requests|
|POST /runs/{r}/lock|{}|Run, owner, close intake and release holds|
|POST /runs/{r}/abort|{}|Run, owner, release uncollected work, preserve custody|
|POST /quests +|{locationId,size,parcelRef,prepaid:true,authorized:true,runId?:UUID}|Quest, target run creates HELD, omit for PENDING|
|GET /quests/mine|?as=requester or ?as=runner|Quest[] own requests or linked work incl. holds|
|GET /quests/{q}|none|Detail, participants only, candidates use list preview|
|POST /quests/{q}/accept|{runId,expectedStatus}|Quest, expectedStatus is HELD or PENDING as seen, run owner, Add from PENDING or own HELD|
|POST /quests/{q}/skip|{runId}|Quest, eligible runner dismisses for this run and releases own hold|
|POST /quests/{q}/cancel|{}|Quest, requester before collection|
|POST /quests/{q}/collect|{assignmentId,authorized:true}|Quest, assigned runner confirms actual authorized pickup|
|POST /quests/{q}/code|{}|{code:string,expiresAt}, requester after collection only|
|POST /quests/{q}/verify|{assignmentId,code:string}|Quest, runner, six digits including leading zeros|
|GET /quests/{q}/messages|?assignmentId=UUID&before=cursor|Page<Message>, before optional|
|POST /quests/{q}/messages +|{assignmentId,body}|Message, current participants only|
|GET /notifications|?before=cursor|Page<Notice>, own, before optional|
|POST /notifications/{n}/read|{}|Notice, owner only|
|POST /quests/{q}/report +|{reason:UNRESPONSIVE or UNSAFE or WRONG_PARCEL}|{id,status:"OPEN"}, participants|

Admin uses staff-only Django admin actions with reason, no public override API. Lists except pages capped at 100 newest, holds first on candidates. Pages return newest 30 in descending (createdAt,id), next is opaque older-page cursor. Reverse for chat display, dedupe by id. Read latest on reconnect. Messages available only while ACCEPTED or COLLECTED and no dispute. End chat closes UI. Show generic notice if linked detail becomes inaccessible.

## Frontend handoff

Ask form takes one synthetic reference matching ^PKG-[A-Z0-9]{4,12}$, size, location, prepaid and permission checks. No COD, free text notes, phone, email, courier PIN or call button. Message body trimmed 1–300 plain text characters. Render as text. Warn against posting secrets. Reject obvious numeric codes and contact links. Demo only.

Pending tab = PENDING and HELD, with a visible reservation countdown. Runner pending separates my runs from candidates. Active = ACCEPTED and COLLECTED. History = COMPLETED, CANCELLED, EXPIRED with exact badges. onHold overrides buttons. Use serverTime offset for display only. Poll visible activity every 5s, chat every 2s, immediately on focus or mutation. No overlapping requests. Back off to 30s on errors. Never mark a request successful before acknowledgement.

### Smoke sequence in separate browser profiles

1. R logs in, GET /locations, POST /runs with {"locationId":"a101a101-1234-4134-9123-000000000001","capacity":1,"durationMinutes":10}. Substitute a real returned location ID.
2. A and B discover R. Each POSTs /quests using a different parcelRef and the same runId. Example A body follows.
```json
{"locationId":"a101a101-1234-4134-9123-000000000001","size":"SMALL","parcelRef":"PKG-DEMO1","prepaid":true,"authorized":true,"runId":"b202b202-1234-4134-9123-000000000002"}
```
3. Expect one 201 HELD and one 409 FULL. Losing request creates nothing. R accepts winning q with expectedStatus HELD, reads its assignmentId, locks run. Winner posts a message. Loser cannot read it.
4. R collects. A (if winner) issues code at physical exchange. R verifies. Both see COMPLETED. Refresh and confirm history. Repeat with no runId and accept via candidates.
