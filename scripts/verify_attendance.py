"""Read Jisr processing results for this agent's two daily source IDs."""
import argparse
from datetime import date, datetime, time, timedelta
import json
import time as clock

from agent.config import Settings
from agent.errors import ConfigurationError, UpstreamError
from agent.jisr import JisrClient
from agent.schedule import RIYADH, source_event_id
from scripts.env import load_local_env


def verify(client, code, day, terminal_sn=None):
    start = datetime.combine(day, time.min, RIYADH)
    end = start + timedelta(days=1) - timedelta(seconds=1)
    expected = {source_event_id(action, start): action for action in ("check_in", "check_out")}
    outcomes = {action: "not_found_or_pending" for action in expected.values()}
    started = clock.monotonic()
    for status in ("success", "failed"):
        page = 1
        while True:
            if page > 100 or clock.monotonic() - started > 45:
                raise UpstreamError("Verification exceeded its limit; inspect Jisr directly.")
            data = client.list_punches(status=status, from_time=start, to_time=end, page=page)
            for punch in data["punches"]:
                if not isinstance(punch, dict):
                    raise UpstreamError("Invalid punch result from Jisr.")
                action = expected.get(str(punch.get("clocking_id")))
                if action and str(punch.get("employee_code")) == code:
                    actual_terminal = punch.get("terminal_sn")
                    if terminal_sn and actual_terminal and actual_terminal != terminal_sn:
                        continue
                    verified_source = bool(terminal_sn and actual_terminal == terminal_sn)
                    result = status if verified_source else status + "_source_unverified"
                    previous = outcomes[action]
                    outcomes[action] = result if previous in ("not_found_or_pending", result) else "conflicting_results"
            pagination = data["pagination"]
            total = pagination.get("total_pages")
            current = pagination.get("current_page")
            if (not isinstance(current, int) or isinstance(current, bool)
                    or not isinstance(total, int) or isinstance(total, bool) or total < 0
                    or current != page or (total < page and not (total == 0 and page == 1))):
                raise UpstreamError("Invalid verification pagination from Jisr.")
            if page >= total:
                if pagination.get("next_page") not in (None, ""):
                    raise UpstreamError("Inconsistent verification pagination from Jisr.")
                break
            if not data["punches"]:
                raise UpstreamError("Incomplete verification results from Jisr.")
            page += 1
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=datetime.now(RIYADH).date())
    args = parser.parse_args()
    load_local_env()
    settings = Settings.from_env()
    settings.validate_jisr()
    settings.validate_identity()
    client = JisrClient(settings)
    code = client.resolve_employee(settings.full_name, settings.employee_code)
    result = verify(client, code, args.date, settings.jisr_terminal_sn)
    print(json.dumps({"date": args.date.isoformat(), "processing": result}, indent=2))
    print("These are import results. Check Jisr's attendance screen for final shift classification.")


if __name__ == "__main__":
    try:
        main()
    except (ConfigurationError, UpstreamError) as error:
        raise SystemExit(str(error)) from None
