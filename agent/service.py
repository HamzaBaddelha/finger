from datetime import datetime, timezone

from agent.errors import ConfigurationError
from agent.schedule import decision, source_event_id


def run(action, settings, *, now=None, client=None, store=None):
    now = now or datetime.now(timezone.utc)
    if not settings.enabled:
        return {"status": "skipped", "reason": "disabled"}
    if not settings.dry_run and settings.vercel_env != "production":
        return {"status": "skipped", "reason": "production_only"}
    reason, local = decision(action, now, settings.skip_dates)
    if reason:
        return {"status": "skipped", "reason": reason, "action": action}
    if settings.dry_run:
        return {"status": "dry_run", "action": action,
                "occurred_at": local.isoformat(), "writes_performed": False}
    settings.validate_identity()
    settings.validate_live()
    if client is None:
        from agent.jisr import JisrClient
        client = JisrClient(settings)
    if store is None:
        from agent.storage import RedisStore
        store = RedisStore(settings)
    code = client.resolve_employee(settings.full_name, settings.employee_code)
    if not isinstance(code, str) or code != settings.employee_code:
        raise ConfigurationError("The full name and employee number could not be verified together.")
    event_id = source_event_id(action, local)
    key = store.claim(code, event_id)
    if key is None:
        return {"status": "duplicate_suppressed", "action": action,
                "message": "An attempt already exists; this does not prove Jisr processed it."}
    client.submit_punch(code, local, event_id)
    store.mark_accepted(key, local)
    return {"status": "accepted", "action": action, "occurred_at": local.isoformat(),
            "message": "Queued by Jisr; final attendance processing must be verified."}
