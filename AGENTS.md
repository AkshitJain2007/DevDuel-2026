# Pingo • agent entry point

Read backend/CURRENT_STATE.md, backend/BACKEND_BIBLE.md and backend/CONTRACT.md before editing. Inspect git status and actual repo layout. Preserve teammate work. Ask for your lane if unknown. One writer per file. No deployment secrets, personal data, courier OTPs or staff passwords in commits, prompts or logs.

Karthikk owns foundation, core, integration and both contracts. Teammate owns comms, QA and demo notes. Frontend owns UI. Use runner and requester internally. Keep server authority, PostgreSQL transactions and assignment privacy intact. Avoid new services without a concrete blocker.

Run python3 check_contract.py plus relevant tests. Report commands, actual results, remaining risks and next action. Only integration owner edits CURRENT_STATE.md. Others provide handoff in their PR. Never claim a deployment or passing test without evidence.
