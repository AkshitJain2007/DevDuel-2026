"""Create a private local configuration once, without logging credentials."""

import os
import secrets
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    lines = (root / ".env.example").read_text().splitlines()
    try:
        fd = os.open(root / ".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit("Keeping existing backend/.env unchanged.")
    with os.fdopen(fd, "w") as output:
        for line in lines:
            if line.endswith(("_KEY=", "_SECRET=", "_PASSWORD=")):
                line += secrets.token_urlsafe(48 if not line.endswith("_PASSWORD=") else 20)
            print(line, file=output)
    print("Created private backend/.env. Use seed_demo after migrating.")


if __name__ == "__main__":
    main()
