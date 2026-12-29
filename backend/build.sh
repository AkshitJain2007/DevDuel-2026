#!/usr/bin/env bash
# Render build from backend/. Run migrations once, separately, before starting workers.
set -euo pipefail
python -m pip install -r requirements.txt
python -m pip check
python manage.py check --deploy
python manage.py collectstatic --noinput
