from pathlib import Path
import json
import re

root = Path(__file__).resolve().parent
source = (root / "backend/CONTRACT.md").read_bytes()
if source != (root / "frontend/CONTRACT.md").read_bytes():
    raise SystemExit("Contract drift. Review the backend contract and sync both copies.")
examples = re.findall(r"```json\n(.*?)\n```", source.decode(), re.S)
if not examples:
    raise SystemExit("Missing JSON examples")
for example in examples:
    json.loads(example)
print(f"Contracts identical. {len(examples)} JSON examples parse. API behavior untested.")
