"""Validate this project's local Vercel configuration without deploying anything."""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
from http.server import BaseHTTPRequestHandler
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tomllib


EXPECTED_CRONS = {
    "/api/check_in": "30 6 * * 0-4,6",
    "/api/check_out": "0 15 * * 0-4,6",
}


def _check_config(root: Path, failures: list[str]) -> None:
    try:
        config = json.loads((root / "vercel.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        failures.append(f"Cannot read vercel.json: {exc}")
        return
    if not isinstance(config, dict):
        failures.append("vercel.json must contain a JSON object.")
        return
    if "framework" not in config or config["framework"] is not None:
        failures.append("vercel.json must set framework to null (Other).")
    if config.get("outputDirectory") != "public":
        failures.append("outputDirectory must be public so shared Python source is not served statically.")
    if not (root / "public" / "index.html").is_file():
        failures.append("public/index.html must exist as the public static entrypoint.")
    if "builds" in config:
        failures.append("Remove legacy builds configuration; use functions instead.")
    functions = config.get("functions")
    function_config = functions.get("api/*.py") if isinstance(functions, dict) else None
    if not isinstance(function_config, dict) or function_config.get("maxDuration") != 60:
        failures.append("functions['api/*.py'].maxDuration must be 60 seconds.")
    if isinstance(function_config, dict) and "runtime" in function_config:
        failures.append("Omit the runtime override; Vercel detects Python from the API files.")

    crons = config.get("crons")
    if not isinstance(crons, list) or len(crons) != len(EXPECTED_CRONS):
        failures.append("vercel.json must define exactly the two attendance cron jobs.")
    else:
        actual = {}
        for entry in crons:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                failures.append("Every cron job must have a string path and schedule.")
                break
            actual[entry["path"]] = entry.get("schedule")
        if actual != EXPECTED_CRONS:
            failures.append(
                "Cron routes/schedules must be /api/check_in: 30 6 * * 0-4,6 and "
                "/api/check_out: 0 15 * * 0-4,6 (UTC; Friday excluded)."
            )


def _check_python(root: Path, failures: list[str]) -> None:
    try:
        version = (root / ".python-version").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        failures.append(".python-version is missing or unreadable; it must contain 3.12.")
    else:
        if version != "3.12":
            failures.append(".python-version must contain 3.12.")

    project_file = root / "pyproject.toml"
    if project_file.exists():
        try:
            project = tomllib.loads(project_file.read_text(encoding="utf-8"))
            requirement = project.get("project", {}).get("requires-python", "")
            if not isinstance(requirement, str) or requirement.replace(" ", "") != ">=3.12,<3.13":
                failures.append("pyproject.toml project.requires-python must be >=3.12,<3.13.")
        except (OSError, UnicodeError, tomllib.TOMLDecodeError, AttributeError) as exc:
            failures.append(f"Cannot read pyproject.toml: {exc}")


def _check_handlers(root: Path, failures: list[str]) -> None:
    # Import the actual entrypoints so an alias or a shared handler base works too.
    old_path = sys.path[:]
    sys.path.insert(0, str(root))
    try:
        for route in EXPECTED_CRONS:
            source = root / (route.lstrip("/") + ".py")
            if not source.is_file():
                failures.append(f"Missing Vercel entrypoint: {source.relative_to(root)}.")
                continue
            module_name = f"_deployment_check_{source.stem}"
            try:
                spec = importlib.util.spec_from_file_location(module_name, source)
                if spec is None or spec.loader is None:
                    raise ImportError("Cannot create an import specification")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                handler = getattr(module, "handler", None)
                if not inspect.isclass(handler) or not issubclass(handler, BaseHTTPRequestHandler):
                    failures.append(f"{source.relative_to(root)} must expose a BaseHTTPRequestHandler subclass named handler.")
                elif not callable(getattr(handler, "do_GET", None)):
                    failures.append(f"{source.relative_to(root)} handler must implement do_GET for Vercel Cron.")
            except Exception as exc:
                failures.append(f"Cannot import {source.relative_to(root)}: {type(exc).__name__}: {exc}")
            finally:
                sys.modules.pop(module_name, None)
    finally:
        sys.path[:] = old_path


def _check_tracked_secrets(root: Path, failures: list[str]) -> None:
    if not (root / ".git").exists():
        return
    try:
        result = subprocess.run(
            ["git", "ls-files", "--cached", "-z"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        failures.append("Could not inspect Git's tracked files for private .env files.")
        return
    for filename in result.stdout.split("\0"):
        name = PurePosixPath(filename).name
        is_environment_file = name == ".env" or name.startswith(".env.")
        is_template = name.endswith((".example", ".sample", ".template"))
        if is_environment_file and not is_template:
            failures.append(f"Private environment file is tracked by Git: {filename}. Remove it from the index.")


def _check_live_settings(root: Path, failures: list[str]) -> None:
    old_path = sys.path[:]
    sys.path.insert(0, str(root))
    try:
        from agent.config import Settings
        from scripts.env import load_local_env

        load_local_env(root / ".env.local")
        settings = Settings.from_env()
        settings.validate_live()
        settings.validate_admin_secret()
    except Exception as exc:
        failures.append(f"Live settings are not ready: {type(exc).__name__}: {exc}")
    finally:
        sys.path[:] = old_path


def check_deployment(root: Path, *, live: bool = False) -> list[str]:
    """Return local configuration failures; no remote API requests are performed."""
    root = root.resolve()
    failures: list[str] = []
    _check_config(root, failures)
    _check_python(root, failures)
    _check_handlers(root, failures)
    _check_tracked_secrets(root, failures)
    if live:
        _check_live_settings(root, failures)
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[1],
        help="Project directory (defaults to the parent of this script).",
    )
    parser.add_argument(
        "--live", action="store_true",
        help="Also validate live-mode environment settings; does not contact Jisr.",
    )
    args = parser.parse_args(argv)
    failures = check_deployment(args.root, live=args.live)
    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        print(f"Local deployment checks failed ({len(failures)} issue(s)).", file=sys.stderr)
        return 1
    print("Local deployment checks passed.")
    print("This does not run a Vercel build, deploy, or verify live Jisr access.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
