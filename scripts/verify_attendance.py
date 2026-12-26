"""Read Jisr processing results using a connected person's stored source IDs."""
import argparse
from datetime import date, datetime, time, timedelta
import json
import time as clock

from agent.config import Settings
from agent.errors import ConfigurationError, UpstreamError
from agent.jisr import JisrClient, profile_matches
from agent.registry import Registry
from agent.schedule import RIYADH, source_event_id
from scripts.env import load_local_env


def verify(client, code, day, terminal_sn=None, event_ids=None):
    start = datetime.combine(day, time.min, RIYADH)
    end = start + timedelta(days=1) - timedelta(seconds=1)
    expected = ({source_event_id(action, start): action for action in ("check_in", "check_out")}
                if event_ids is None else event_ids)
    outcomes = {action: ("not_found_or_pending" if action in expected.values() else "not_submitted")
                for action in ("check_in", "check_out")}
    if not expected:
        return outcomes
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
    parser.add_argument("--employee-code", help="Required when more than one person is connected.")
    args = parser.parse_args()
    load_local_env()
    settings = Settings.from_env()
    settings.validate_jisr()
    settings.validate_storage()
    registry = Registry(settings)
    people = registry.list_people()
    selected = [person for person in people if person["employee_code"] == args.employee_code] if args.employee_code else people
    if len(selected) != 1:
        raise ConfigurationError("Choose one connected person with --employee-code.")
    person = selected[0]
    client = JisrClient(settings)
    if sum(profile_matches(record, person) for record in client.list_active_employees()) != 1:
        raise ConfigurationError("The saved person no longer matches an active Jisr employee.")
    code = person["employee_code"]
    events = {action: registry.get_event(code, action, args.date) for action in ("check_in", "check_out")}
    expected = {str(event["punch_id"]): action for action, event in events.items() if event and "punch_id" in event}
    result = verify(client, code, args.date, settings.jisr_terminal_sn, event_ids=expected)
    print(json.dumps({"date": args.date.isoformat(), "processing": result}, indent=2))
    print("These are import results. Check Jisr's attendance screen for final shift classification.")


if __name__ == "__main__":
    try:
        main()
    except (ConfigurationError, UpstreamError) as error:
        raise SystemExit(str(error)) from None
