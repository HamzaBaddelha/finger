"""Private employee registry, opaque sessions, and atomic batch reservations."""
from datetime import date, datetime, timezone
import json
import re

from agent.errors import ConfigurationError, UpstreamError
from agent.schedule import source_event_id
from agent.storage import RedisStore

MAX_PEOPLE = 100
SESSION_TTL = 28_800
EVENT_TTL = 604_800
STATUSES = {"accepted", "failed", "unknown", "identity_mismatch", "dry_run", "skipped"}
HEX_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


CONNECT = """
local person = cjson.decode(ARGV[1])
local existing = redis.call('HGET', KEYS[1], person.id)
local created = 1
if existing then
    local ok, old = pcall(cjson.decode, existing)
    if not ok or type(old) ~= 'table' then return {-2, ''} end
    if old.employee_uuid ~= person.employee_uuid then return {-3, ''} end
    person.connected_at = old.connected_at
    person.last_check_in = old.last_check_in
    person.last_check_out = old.last_check_out
    created = 0
elseif redis.call('HLEN', KEYS[1]) >= tonumber(ARGV[2]) then
    return {-1, ''}
end
local encoded = cjson.encode(person)
redis.call('HSET', KEYS[1], person.id, encoded)
return {created, encoded}
"""

RESERVE = """
local people = cjson.decode(ARGV[1])
local eligible = {}
for i, person in ipairs(people) do
    local raw = redis.call('HGET', KEYS[1], person.id)
    if raw then
        local ok, current = pcall(cjson.decode, raw)
        if not ok or type(current) ~= 'table' then return {'registry_error'} end
        if current.employee_code == person.employee_code and
           current.employee_uuid == person.employee_uuid and
           current.full_name == person.full_name and current.email == person.email and
           current.iqama_last4 == person.iqama_last4 and
           redis.call('EXISTS', KEYS[i + 2]) == 0 then
            table.insert(eligible, {index = i, person = person})
        end
    end
end
local reserved = {}
for _, item in ipairs(eligible) do
    local punch_id = redis.call('INCR', KEYS[2])
    local event = {person_id = item.person.id, employee_code = item.person.employee_code,
        punch_id = punch_id, occurred_at = ARGV[2]}
    local record = {status = 'reserved', punch_id = punch_id,
        person_id = item.person.id, employee_code = item.person.employee_code,
        employee_uuid = item.person.employee_uuid,
        occurred_at = ARGV[2]}
    redis.call('SET', KEYS[item.index + 2], cjson.encode(record), 'EX', ARGV[3])
    table.insert(reserved, cjson.encode(event))
end
return reserved
"""

MARK_RESULTS = """
local events = cjson.decode(ARGV[1])
local records = {}
local people = {}
for i, event in ipairs(events) do
    local raw = redis.call('GET', KEYS[i + 1])
    if not raw then return -1 end
    local ok, record = pcall(cjson.decode, raw)
    if not ok or type(record) ~= 'table' or record.punch_id ~= event.punch_id or
       record.person_id ~= event.person_id or record.employee_code ~= event.employee_code then
        return -1
    end
    records[i] = record
    local person_raw = redis.call('HGET', KEYS[1], event.person_id)
    if person_raw then
        local person_ok, person = pcall(cjson.decode, person_raw)
        if not person_ok or type(person) ~= 'table' then return -1 end
        if person.employee_uuid == record.employee_uuid then people[i] = person end
    end
end
for i, event in ipairs(events) do
    records[i].status = ARGV[3]
    records[i].updated_at = ARGV[4]
    redis.call('SET', KEYS[i + 1], cjson.encode(records[i]), 'XX', 'KEEPTTL')
    if people[i] then
        people[i]['last_' .. ARGV[2]] = {status = ARGV[3], at = ARGV[4], punch_id = event.punch_id}
        redis.call('HSET', KEYS[1], event.person_id, cjson.encode(people[i]))
    end
end
return #events
"""

MARK_PEOPLE = """
local requested = cjson.decode(ARGV[1])
local people = {}
for _, expected in ipairs(requested) do
    local raw = redis.call('HGET', KEYS[1], expected.id)
    if raw then
        local ok, person = pcall(cjson.decode, raw)
        if not ok or type(person) ~= 'table' then return -1 end
        if person.employee_uuid == expected.employee_uuid and person.employee_code == expected.employee_code and
           person.full_name == expected.full_name and person.email == expected.email and
           person.iqama_last4 == expected.iqama_last4 then
            table.insert(people, person)
        end
    end
end
for _, person in ipairs(people) do
    person['last_' .. ARGV[2]] = {status = ARGV[3], at = ARGV[4]}
    redis.call('HSET', KEYS[1], person.id, cjson.encode(person))
end
return #people
"""


def _timestamp(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ConfigurationError("An aware timestamp is required.")
    return value.isoformat(timespec="seconds")


def _valid_timestamp(value):
    try:
        return isinstance(value, str) and datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def _identifier(value):
    if not isinstance(value, str) or not HEX_DIGEST.fullmatch(value):
        raise ConfigurationError("Invalid record identifier.")
    return value


def _identity(profile):
    if not isinstance(profile, dict):
        raise ConfigurationError("Invalid verified employee profile.")
    clean = {}
    for key, limit in (("full_name", 200), ("email", 254), ("employee_code", 128), ("employee_uuid", 128)):
        value = profile.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
            raise ConfigurationError("Invalid verified employee profile.")
        clean[key] = value.strip()
    suffix = profile.get("iqama_last4")
    if not isinstance(suffix, str) or not re.fullmatch(r"[0-9]{4}", suffix):
        raise ConfigurationError("Invalid verified identity suffix.")
    clean["iqama_last4"] = suffix
    return clean


def _stored_person(value, expected_id=None):
    try:
        person = _identity(value)
        person["id"] = _identifier(value.get("id"))
        if expected_id is not None and person["id"] != expected_id:
            raise ConfigurationError("Invalid record identifier.")
        if not _valid_timestamp(value.get("connected_at")):
            raise ConfigurationError("Invalid connection timestamp.")
        person["connected_at"] = value["connected_at"]
        for field in ("last_check_in", "last_check_out"):
            last = value.get(field)
            if last is None:
                continue
            if not isinstance(last, dict) or last.get("status") not in STATUSES or not _valid_timestamp(last.get("at")):
                raise ConfigurationError("Invalid attendance result.")
            person[field] = {"status": last["status"], "at": last["at"]}
            if "punch_id" in last:
                if type(last["punch_id"]) is not int or not 0 < last["punch_id"] < 2 ** 53:
                    raise ConfigurationError("Invalid attendance result identifier.")
                person[field]["punch_id"] = last["punch_id"]
        return person
    except (ConfigurationError, AttributeError, TypeError):
        raise UpstreamError("Stored employee profile is invalid.") from None


class Registry(RedisStore):
    @property
    def people_key(self):
        return self.key("people", "registry")

    def person_id(self, employee_code):
        return self.key("person", employee_code).rsplit(":", 1)[1]

    def list_people(self):
        result = self.command("HGETALL", self.people_key)
        if not isinstance(result, list) or len(result) % 2 or len(result) > MAX_PEOPLE * 2:
            raise UpstreamError("Employee registry returned invalid data.")
        people = []
        for field, encoded in zip(result[::2], result[1::2]):
            try:
                value = json.loads(encoded)
            except (ValueError, TypeError):
                raise UpstreamError("Stored employee profile is invalid.") from None
            people.append(_stored_person(value, field))
        if len({person["id"] for person in people}) != len(people):
            raise UpstreamError("Employee registry returned duplicate records.")
        return sorted(people, key=lambda p: (p["connected_at"], p["id"]))

    def connect(self, profile):
        person = _identity(profile)
        person.update(id=self.person_id(person["employee_code"]), connected_at=_timestamp(datetime.now(timezone.utc)))
        result = self.command("EVAL", CONNECT, 1, self.people_key, json.dumps(person), MAX_PEOPLE)
        if isinstance(result, list) and len(result) == 2 and result[0] == -1:
            raise ConfigurationError("This workspace supports up to 100 connected people.")
        if isinstance(result, list) and len(result) == 2 and result[0] == -3:
            raise ConfigurationError("Disconnect the previous employee record before connecting the replacement.")
        if (not isinstance(result, list) or len(result) != 2 or type(result[0]) is not int
                or result[0] not in (0, 1) or not isinstance(result[1], str)):
            raise UpstreamError("Could not save the verified employee.")
        try:
            saved = _stored_person(json.loads(result[1]), person["id"])
        except (ValueError, TypeError):
            raise UpstreamError("Could not read the saved employee.") from None
        if any(saved[key] != person[key] for key in _identity(person)):
            raise UpstreamError("The saved employee did not match the verified details.")
        return saved, bool(result[0])

    def disconnect(self, person_id):
        result = self.command("HDEL", self.people_key, _identifier(person_id))
        if type(result) is not int or result not in (0, 1):
            raise UpstreamError("Could not disconnect the employee.")
        return result == 1

    def create_session(self, token_digest):
        result = self.command("SET", self.key("session", _identifier(token_digest)), "1", "EX", SESSION_TTL)
        if result != "OK":
            raise UpstreamError("Could not create a workspace session.")

    def has_session(self, token_digest):
        result = self.command("GET", self.key("session", _identifier(token_digest)))
        if result not in (None, "1"):
            raise UpstreamError("Invalid workspace session state.")
        return result == "1"

    def delete_session(self, token_digest):
        result = self.command("DEL", self.key("session", _identifier(token_digest)))
        if type(result) is not int or result not in (0, 1):
            raise UpstreamError("Could not close the workspace session.")

    def get_event(self, employee_code, action, local_date):
        self._action(action)
        if (not isinstance(employee_code, str) or not employee_code
                or not isinstance(local_date, date) or isinstance(local_date, datetime)):
            raise ConfigurationError("Use an employee code and a local calendar date.")
        event_id = source_event_id(action, local_date)
        result = self.command("GET", self.key("event", f"{employee_code}|{event_id}"))
        if result is None:
            return None
        # Earlier single-person versions reserved plain strings and used the
        # date/action integer as the source ID. Preserve that reconciliation path.
        if result in ("reserved", "accepted"):
            return {"status": result, "punch_id": int(event_id)}
        try:
            record = json.loads(result)
            if not isinstance(record, dict) or record.get("status") not in STATUSES | {"reserved"}:
                raise ValueError
            punch_id = record.get("punch_id", int(event_id))
            if type(punch_id) is not int or not 0 < punch_id < 2 ** 53:
                raise ValueError
            safe = {"status": record["status"], "punch_id": punch_id}
            if "occurred_at" in record:
                if not _valid_timestamp(record["occurred_at"]):
                    raise ValueError
                safe["occurred_at"] = record["occurred_at"]
            return safe
        except (ValueError, TypeError):
            raise UpstreamError("Stored attendance event is invalid.") from None

    @staticmethod
    def _people_batch(people):
        if not isinstance(people, list) or len(people) > MAX_PEOPLE:
            raise ConfigurationError("A batch must contain at most 100 people.")
        clean = [_stored_person(person) for person in people]
        if len({p["id"] for p in clean}) != len(clean) or len({p["employee_code"] for p in clean}) != len(clean):
            raise ConfigurationError("Duplicate people in attendance batch.")
        return clean

    @staticmethod
    def _action(action):
        if action not in ("check_in", "check_out"):
            raise ConfigurationError("Invalid attendance action.")
        return action

    def reserve_punches(self, people, action, local):
        self._action(action)
        timestamp = _timestamp(local)
        people = self._people_batch(people)
        if not people:
            return []
        event_id = source_event_id(action, local)
        event_keys = [self.key("event", f"{p['employee_code']}|{event_id}") for p in people]
        result = self.command("EVAL", RESERVE, len(people) + 2, self.people_key,
            self.key("source_counter", self.settings.jisr_terminal_sn), *event_keys,
            json.dumps(people), timestamp, EVENT_TTL)
        if not isinstance(result, list) or len(result) > len(people):
            raise UpstreamError("Invalid attendance reservation result.")
        expected = {p["id"]: p["employee_code"] for p in people}
        events = []
        for encoded in result:
            try:
                event = json.loads(encoded)
                if (not isinstance(event, dict) or event.get("person_id") not in expected
                        or event.get("employee_code") != expected[event["person_id"]]
                        or type(event.get("punch_id")) is not int or not 0 < event["punch_id"] < 2 ** 53
                        or event.get("occurred_at") != timestamp):
                    raise ValueError
            except (ValueError, TypeError):
                raise UpstreamError("Invalid attendance reservation result; inspect existing attempts before retrying.") from None
            events.append({key: event[key] for key in ("person_id", "employee_code", "punch_id", "occurred_at")})
        if len({event["person_id"] for event in events}) != len(events) or len({event["punch_id"] for event in events}) != len(events):
            raise UpstreamError("Duplicate attendance reservation result.")
        return events

    def mark_results(self, events, action, status, at):
        self._action(action)
        timestamp = _timestamp(at)
        if status not in STATUSES or not isinstance(events, list) or len(events) > MAX_PEOPLE:
            raise ConfigurationError("Invalid attendance result batch.")
        if not events:
            return
        keys = []
        clean = []
        for event in events:
            if (not isinstance(event, dict) or not isinstance(event.get("employee_code"), str)
                    or not event["employee_code"] or type(event.get("punch_id")) is not int
                    or event["punch_id"] < 1 or not _valid_timestamp(event.get("occurred_at"))):
                raise ConfigurationError("Invalid attendance event.")
            _identifier(event.get("person_id"))
            occurred = datetime.fromisoformat(event["occurred_at"])
            keys.append(self.key("event", f"{event['employee_code']}|{source_event_id(action, occurred)}"))
            clean.append({key: event[key] for key in ("person_id", "employee_code", "punch_id", "occurred_at")})
        if len(set(keys)) != len(keys):
            raise ConfigurationError("Duplicate attendance events.")
        result = self.command("EVAL", MARK_RESULTS, len(keys) + 1, self.people_key, *keys,
            json.dumps(clean), action, status, timestamp)
        if type(result) is not int or result != len(events):
            raise UpstreamError("Could not save attendance results; existing attempts remain reserved.")

    def mark_people(self, people, action, status, at):
        self._action(action)
        timestamp = _timestamp(at)
        if status not in STATUSES:
            raise ConfigurationError("Invalid attendance result status.")
        people = self._people_batch(people)
        if not people:
            return
        result = self.command("EVAL", MARK_PEOPLE, 1, self.people_key,
            json.dumps(people), action, status, timestamp)
        if type(result) is not int or not 0 <= result <= len(people):
            raise UpstreamError("Could not save employee attendance status.")
