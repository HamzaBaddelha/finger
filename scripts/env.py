import json
import os
from pathlib import Path


def load_local_env(path=Path(".env.local")):
    """Load this project's simple .env format without evaluating shell code."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip().isidentifier():
            raise ValueError("Invalid .env.local line")
        value = value.strip()
        if value.startswith('"'):
            value = json.loads(value)
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1]
        if not isinstance(value, str):
            raise ValueError("Environment values must be strings")
        os.environ.setdefault(key.strip(), value)
