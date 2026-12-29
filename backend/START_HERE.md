# PINGO backend entry point

Read [AGENTS.md](../AGENTS.md) and [CURRENT_STATE.md](CURRENT_STATE.md) first. Inspect the working tree before editing. The 21 core operations are implemented locally. The two message and two notification operations remain with comms. Deployment is pending.

- **Frontend** — Follow [setup](CURRENT_STATE.md#setup-and-startup) with a dedicated local database. Use the [same-origin proxy and pickup example](CURRENT_STATE.md#frontend-integration) in separate browser profiles. The repeatable seed creates students and locations only. For a scenario that leaves development rows untouched, run `.venv/bin/python manage.py test tests.test_workflow_http tests.test_report_http` in `backend/` against disposable PostgreSQL.
- **Karthikk** — Review the teammate’s Notice migration and transactional insert first. Follow [the integration sequence](TEAMMATE_HANDOFF.md#pickup-integration) and [release checks](DEPLOYMENT.md). Keep the two [contract](CONTRACT.md) copies identical.

## Teammate → coding assistant

Read AGENTS.md and Bible §7. Only edit backend/comms, backend/qa and backend/docs/demo.md. Confirm the shared foundation exists. If absent, prepare synthetic fixtures and manual test scripts only. Build messages, notices, pagination and read acknowledgements per CONTRACT.md. Use shared helpers. Write tests for outsider, reassignment, blocked chat, repeated send and private notices. Do not edit core, settings, URL root, dependencies or contracts. Report missing interfaces to Karthikk. Include commands and actual test results in PR.

## Antigravity or Gemini → independent reviewer

Read only. Compare actual diff with contract and Bible. Trace two simultaneous claims, stale holds, cancellation racing collection, old chat after requeue, CSRF and failed verification persistence. Return at most five release blockers with exact file, reproduction, expected result and smallest corrective test. Do not modify files or access secrets.

## Copilot → small scoped tasks

Use inline help for one serializer, fixture or test at a time. Review suggestions manually. Disable autonomous changes where Codex is writing. Use separate branches and working directories for simultaneous writers. No tool needs an API key for Pingo itself.

## When changing accounts

Save files, inspect git diff and git status, commit only reviewed changes, record next action in CURRENT_STATE.md. Sign in to your own eligible account, reopen the same checkout and start with AGENTS.md. Never depend on previous chat history. Keep GitHub authentication separate.
