#!/usr/bin/env python3
"""Fail if .env is missing any key defined in .env.example.

Usage:
    python scripts/check_env_drift.py
    # or in CI: python scripts/check_env_drift.py --ci  (exit 1 on drift)
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = PROJECT_ROOT / ".env.example"
ENV = PROJECT_ROOT / ".env"


def _keys(path: Path) -> set[str]:
    keys = set()
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key = line.split("=", 1)[0].strip()
        if key:
            keys.add(key)
    return keys


example_keys = _keys(EXAMPLE)
env_keys     = _keys(ENV) if ENV.exists() else set()

missing = example_keys - env_keys
optional_commented = {k for k in example_keys if f"# {k}=" in EXAMPLE.read_text()}
required_missing = missing - optional_commented

if required_missing:
    print(f"[drift] .env is missing keys: {', '.join(sorted(required_missing))}")
    sys.exit(1)
print("[ok] .env matches .env.example")