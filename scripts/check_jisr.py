"""Check Jisr authentication and employee-list access without submitting attendance."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

from agent.config import Settings
from agent.errors import ConfigurationError, UpstreamError
from agent.jisr import JisrClient
from scripts.env import load_local_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file", type=Path, default=Path(".env.local"),
        help="Local configuration file; existing shell variables take precedence.",
    )
    args = parser.parse_args(argv)
    try:
        load_local_env(args.env_file)
    except (OSError, UnicodeError, ValueError):
        # A parser exception can contain a private line or value from the file.
        print("FAIL: Cannot load the environment file. Check its access and KEY=value format.", file=sys.stderr)
        return 1

    try:
        settings = Settings.from_env()
        settings.validate_jisr()
    except ConfigurationError as error:
        # ConfigurationError messages are defined by the app, without values.
        print(f"FAIL: {error}", file=sys.stderr)
        return 1

    try:
        employees = JisrClient(settings).list_active_employees()
    except UpstreamError as error:
        # Report a transport status only when it matches the known safe format.
        # Never echo arbitrary provider responses, tokens or employee records.
        match = re.fullmatch(r"Upstream HTTP ([1-5][0-9]{2}); inspect the provider before retrying\.", str(error))
        status = f" (HTTP {match.group(1)})" if match else ""
        print(f"FAIL: Jisr authentication or employee-list access failed{status}.", file=sys.stderr)
        print("Check JISR_BASE_URL, JISR_SLUG, the API credentials and employee-list permission.", file=sys.stderr)
        return 1

    print(f"PASS: Jisr authentication and employee-list access succeeded ({len(employees)} active employees).")
    if not employees:
        print("No active employees were returned; verify the API key's employee scope before connecting people.")
    print("Read-only check: no attendance was submitted; attendance-write permission and processing are untested.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
