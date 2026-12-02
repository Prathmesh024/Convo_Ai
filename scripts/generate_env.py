"""
Create backend/.env from .env.example with freshly generated secrets.

    python scripts/generate_env.py            # refuses to overwrite an existing .env
    python scripts/generate_env.py --force    # regenerate (invalidates all tokens!)

Every value set to __GENERATE__ in .env.example is replaced with a new random
secret: 64-hex-char strings for HMAC secrets, a Fernet key for FERNET_KEY.
"""

import argparse
import secrets
import sys
from pathlib import Path

from cryptography.fernet import Fernet

BACKEND_DIR = Path(__file__).resolve().parent.parent
EXAMPLE = BACKEND_DIR / ".env.example"
TARGET = BACKEND_DIR / ".env"
PLACEHOLDER = "__GENERATE__"


def generate_value(key: str) -> str:
    if key == "FERNET_KEY":
        return Fernet.generate_key().decode()
    return secrets.token_hex(32)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--force", action="store_true", help="Overwrite an existing .env")
    args = parser.parse_args()
    if TARGET.exists() and not args.force:
        sys.exit(f"{TARGET} already exists. Use --force to regenerate it (this signs everyone out).")

    lines_out: list[str] = []
    generated: list[str] = []
    for line in EXAMPLE.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith("#") and value.strip() == PLACEHOLDER:
            lines_out.append(f"{key}={generate_value(key.strip())}")
            generated.append(key.strip())
        else:
            lines_out.append(line)
    TARGET.write_text("\n".join(lines_out) + "\n", encoding="utf-8")
    print(f"Wrote {TARGET}")
    print("Generated: " + ", ".join(generated))


if __name__ == "__main__":
    main()
