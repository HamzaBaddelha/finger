"""One bounded scheduled invocation processes all connected employees."""
from datetime import datetime, timezone

from agent.errors import UpstreamError
from agent.schedule import decision


def run_scheduled(action, settings, *, now=None, client=None, registry=None):
    now = now or datetime.now(timezone.utc)
    if not settings.enabled:
        return {"status": "skipped", "reason": "disabled"}
    if not settings.dry_run and settings.vercel_env != "production":
        return {"status": "skipped", "reason": "production_only"}
    reason, local = decision(action, now, settings.skip_dates)
    if reason:
        return {"status": "skipped", "reason": reason, "action": action}
    # A fresh deployment without APIs remains a useful offline schedule preview.
    if settings.dry_run and not settings.redis_url:
        return {"status": "dry_run", "action": action, "writes_performed": False, "people": 0}
    settings.validate_storage()
    if registry is None:
        from agent.registry import Registry
        registry = Registry(settings)
    people = registry.list_people()
    if not people:
        return {"status": "skipped", "reason": "no_connected_people", "action": action}
    if settings.dry_run:
        registry.mark_people(people, action, "dry_run", local)
        return {"status": "dry_run", "action": action, "writes_performed": False, "people": len(people)}
    settings.validate_live()
    if client is None:
        from agent.jisr import JisrClient
        client = JisrClient(settings)
    from agent.jisr import profile_matches
    directory = client.list_active_employees()
    valid, mismatched = [], []
    for person in people:
        matches = [record for record in directory if profile_matches(record, person)]
        (valid if len(matches) == 1 else mismatched).append(person)
    if mismatched:
        registry.mark_people(mismatched, action, "identity_mismatch", local)
    if not valid:
        return {"status": "blocked", "reason": "identity_mismatch", "action": action,
                "matched": 0, "blocked": len(mismatched)}
    # Allocate unique source IDs and reserve the full batch atomically.
    events = registry.reserve_punches(valid, action, local)
    if not events:
        return {"status": "duplicate_suppressed", "action": action,
                "blocked": len(mismatched), "submitted": 0}
    try:
        client.submit_punches(events)
    except Exception:
        # A response can be lost after Jisr accepted the batch. Never release locks.
        try:
            registry.mark_results(events, action, "unknown", local)
        except UpstreamError:
            pass
        raise
    registry.mark_results(events, action, "accepted", local)
    return {"status": "accepted", "action": action, "submitted": len(events),
            "blocked": len(mismatched), "occurred_at": local.isoformat(),
            "message": "Queued by Jisr. Final attendance processing must be verified."}
