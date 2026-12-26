"""On-demand, deterministic Home Assistant security state reporting."""

import asyncio
import hashlib
import hmac
import secrets
import time
from datetime import datetime, timezone
import json
import re
from time import monotonic

import requests

from src.agent.capability import MatchingCapability
from src.agent.capability_worker import CapabilityWorker
from src.main import AgentWorker


ENTITY = re.compile(r"[a-z][a-z0-9_]{0,31}\.[a-z0-9_]{1,80}")
ORIGIN = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.ui\.nabu\.casa/?")
LABEL = re.compile(r"[\w][\w '\u2019-]{0,39}")
TOKEN = re.compile(r"[A-Za-z0-9._~-]{16,2048}")
MAX_DEVICES, MAX_BYTES = 24, 65536
CHECK_SECONDS, INPUT_SECONDS, TURN_SECONDS = 9.0, 16.0, 75.0
CLOSEOUT_INPUT_SECONDS, CLOSEOUT_TURN_SECONDS = 38.0, 115.0
HOLD_INPUT_SECONDS, CLOSEOUT_HARD_LIMIT_SECONDS = 70.0, 165.0
ARMED = {"armed_home", "armed_away", "armed_night", "armed_vacation", "armed_custom_bypass"}
KINDS = {"lock", "door", "window", "garage", "gate", "alarm", "camera", "connectivity"}
ENTRY = {"door", "window", "garage", "gate"}
FILTERS = {"locks", "entries", "alarm", "windows", "windows_open", "doors", "doors_open", "offline"}
TRIGGERS = ("home security check", "security rundown", "leaving home check", "bedtime security check", "bedtime closeout",
            "check my house", "is the house secure", "is everything secure")
DEMO_TRIGGERS = {"bedtime security demo", "try bedtime closeout"}
BEDTIME_QUESTIONS = {
    "do i need to get up", "are we ready for bed", "ready for bed", "is the house buttoned up",
    "is everything closed for the night", "are we locked up for the night",
    "is everything locked up for the night", "is everything locked up",
}
DOMAINS = {"lock", "cover", "binary_sensor", "alarm_control_panel", "camera"}
TRANSPORT = {
    "missing": ("could not be found in Home Assistant", 5),
    "not_checked": ("could not be checked", 5),
    "unavailable": ("is unavailable", 5),
    "unknown": ("has an unknown status", 5),
    "stale": ("has stale status data", 5),
    "undated": ("did not report when its reading was recorded", 5),
    "unsupported": ("does not report a supported security status", 5),
}
DEMO = {
    "lock.demo_front": {"state": "locked", "attributes": {}},
    "binary_sensor.demo_kitchen": {"state": "on", "attributes": {"device_class": "window"}},
    "cover.demo_garage": {"state": "open", "attributes": {"device_class": "garage"}},
    "alarm_control_panel.demo_house": {"state": "disarmed", "attributes": {}},
    "camera.demo_driveway": {"state": "unavailable", "attributes": {}},
}
DEMO_LABELS = {
    "lock.demo_front": "Front door lock",
    "binary_sensor.demo_kitchen": "Kitchen window",
    "cover.demo_garage": "Garage door",
    "alarm_control_panel.demo_house": "House alarm",
    "camera.demo_driveway": "Driveway camera",
}
DEMO_RECHECK = {
    "binary_sensor.demo_kitchen": {"state": "off", "attributes": {"device_class": "window"}},
    "camera.demo_driveway": {"state": "idle", "attributes": {}},
}


def label(value):
    """Use configured labels, never remote names, markup or unconstrained text."""
    if not isinstance(value, str) or not LABEL.fullmatch(value):
        raise ValueError("invalid device or group label")
    return value


def mode_set(payload, key, default):
    values = payload.get(key, default)
    if not isinstance(values, list) or not values or any(type(v) is not str or v not in ARMED for v in values):
        raise ValueError("invalid alarm modes")
    return frozenset(values)


def config_from_keys(get_key, need_connection=True, *, demo_requested=False):
    """Read named, per-user OpenHome key values; never print or retain them on the worker."""
    demo = "true" if demo_requested else get_key("HomeSecurityDemo")
    if demo not in (None, "", "false", "true"):
        raise ValueError("invalid demo setting")
    cfg = {
        "demo": demo == "true", "url": "", "token": "", "entities": {}, "groups": {}, "skipped": 0,
        "leaving_modes": frozenset(("armed_away", "armed_vacation")),
        "bedtime_modes": frozenset(("armed_home", "armed_night")),
    }
    if cfg["demo"]:
        cfg["entities"] = {key: {"name": name} for key, name in DEMO_LABELS.items()}
        return cfg
    raw = get_key("HomeSecurityDevices")
    if not raw:
        return cfg
    if not isinstance(raw, str) or len(raw) > 12000:
        raise ValueError("invalid device configuration")
    if raw.lstrip().startswith("{"):
        data = json.loads(raw)
    else:
        ids = [s for s in re.split(r"[\s,]+", raw.strip()) if s]
        if not ids or len(ids) > MAX_DEVICES or any(not ENTITY.fullmatch(s) for s in ids):
            raise ValueError("invalid starter entity list")
        data = {"entities": {key: {} for key in ids}}
    if not isinstance(data, dict) or set(data) - {"entities", "exclude", "groups", "leaving_modes", "bedtime_modes"}:
        raise ValueError("invalid device configuration")
    entities, exclusions, groups = data.get("entities", {}), data.get("exclude", []), data.get("groups", {})
    if not isinstance(entities, dict) or len(entities) > MAX_DEVICES:
        raise ValueError("invalid entity list")
    if not isinstance(exclusions, list) or len(exclusions) > MAX_DEVICES or any(
        not isinstance(x, str) or not ENTITY.fullmatch(x) for x in exclusions
    ):
        raise ValueError("invalid exclusion list")
    if not isinstance(groups, dict) or len(groups) > 12:
        raise ValueError("invalid groups")
    for key, spec in entities.items():
        if not ENTITY.fullmatch(key):
            raise ValueError("invalid entity ID")
        if key in exclusions:
            continue
        if key.split(".", 1)[0] not in DOMAINS:
            cfg["skipped"] += 1
            continue
        if isinstance(spec, str):
            spec = {"name": spec}
        if not isinstance(spec, dict) or set(spec) - {"name", "kind", "max_age_seconds"}:
            raise ValueError("invalid device options")
        kind = spec.get("kind")
        if kind is not None and (not isinstance(kind, str) or kind not in KINDS):
            raise ValueError("invalid kind")
        age = spec.get("max_age_seconds")
        if age is not None and (type(age) is not int or not 30 <= age <= 604800):
            raise ValueError("invalid freshness threshold")
        # Exclude before sending any device ID to Home Assistant.
        fallback_name = key.split(".", 1)[1].replace("_", " ").strip()[:40]
        cfg["entities"][key] = {"name": label(spec.get("name", fallback_name or "Unnamed device")),
                                "kind": kind, "max_age_seconds": age}
    for name, members in groups.items():
        name = label(name)
        if not isinstance(members, list) or not members or len(members) > MAX_DEVICES or any(
            not isinstance(x, str) or x not in entities for x in members
        ):
            raise ValueError("invalid group members")
        if normalize(name) in cfg["groups"]:
            raise ValueError("duplicate group name")
        cfg["groups"][normalize(name)] = frozenset(x for x in members if x in cfg["entities"])
    cfg["leaving_modes"] = mode_set(data, "leaving_modes", ["armed_away", "armed_vacation"])
    cfg["bedtime_modes"] = mode_set(data, "bedtime_modes", ["armed_home", "armed_night"])
    return connection_config(cfg, get_key) if cfg["entities"] and need_connection else cfg


def connection_config(cfg, get_key):
    origin, token = get_key("HomeAssistantUrl"), get_key("HomeAssistantToken")
    if not isinstance(origin, str) or not ORIGIN.fullmatch(origin):
        raise ValueError("No devices checked. Add your direct Home Assistant Link address under API Keys in OpenHome settings.")
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("No devices checked. Add your dedicated Home Assistant access token under API Keys in OpenHome settings.")
    return dict(cfg, url=origin.rstrip("/"), token=token)


# Extend transport outcomes while preserving existing membership tests.
TRANSPORT.update({
    "no_auth": ("could not be checked because Home Assistant rejected the access token", 5),
    "forbidden": ("could not be read by the configured Home Assistant account", 5),
    "rate_limited": ("could not be checked because Home Assistant is limiting requests", 5),
    "redirected": ("could not be checked because the configured endpoint redirected", 5),
    "endpoint_error": ("could not be checked because the Home Assistant endpoint did not respond as expected", 5),
    "timed_out": ("could not be verified before the check timed out", 5),
    "network_error": ("could not be verified because the connection failed", 5),
    "bridge_unavailable": ("could not be verified through the paired companion", 5),
    "native_bridge_unavailable": ("could not be verified through paired Home Assistant", 5),
    "invalid_response": ("returned a reading I could not validate", 5),
})


def read_configured_home_assistant(config, stop, order, partial):
    with HomeSecurityCheck.HomeAssistantHttpSession() as client:
        # Ignore environment proxies, injected CA bundles and .netrc credentials.
        client.trust_env = False
        return read_home_assistant(config, client.get, stop, order, partial)


def read_home_assistant(config, get, stop=None, order=None, partial=None):
    """Read selected entities by priority, followed by the remaining allowlist."""
    entities = config["entities"]
    url, token = config.get("url"), config.get("token")
    if (config.get("demo") or not isinstance(url, str) or not ORIGIN.fullmatch(url)
            or not isinstance(token, str) or not TOKEN.fullmatch(token)):
        return dict.fromkeys(entities, "not_checked")
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json",
               "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
    ordered = list(dict.fromkeys([key for key in (order or ()) if key in entities] + list(entities)))
    deadline = monotonic() + CHECK_SECONDS
    states = dict.fromkeys(entities, "not_checked") if partial is None else partial
    for index, key in enumerate(ordered):
        if stop is not None and stop.is_set():
            break
        if not ENTITY.fullmatch(key) or key.split(".", 1)[0] not in DOMAINS:
            continue
        remaining = deadline - monotonic()
        if remaining <= 0.15:
            states.update(dict.fromkeys(ordered[index:], "timed_out"))
            break
        per_operation = min(1.35, remaining / 2)
        try:
            with get(
                url + "/api/states/" + key, headers=headers, timeout=(per_operation, per_operation),
                allow_redirects=False, stream=True, verify=True,
            ) as response:
                status = response.status_code
                global_failure = {401: "no_auth", 429: "rate_limited"}.get(status)
                if 300 <= status < 400:
                    global_failure = "redirected"
                if global_failure:
                    states.update(dict.fromkeys(ordered[index:], global_failure))
                    break
                if status != 200:
                    states[key] = {403: "forbidden", 404: "missing", 408: "timed_out",
                                   504: "timed_out"}.get(status, "endpoint_error")
                    continue
                states[key] = "invalid_response"
                content = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                encoding = response.headers.get("Content-Encoding", "").strip().lower()
                if content != "application/json" or encoding not in ("", "identity"):
                    continue
                raw = bytearray()
                for chunk in response.iter_content(chunk_size=2048):
                    if ((stop is not None and stop.is_set()) or monotonic() >= deadline
                            or len(raw) + len(chunk) > MAX_BYTES):
                        raw.clear()
                        break
                    raw.extend(chunk)
                if monotonic() >= deadline:
                    states[key] = "timed_out"
                    continue
                if not raw:
                    continue
                obj = json.loads(raw)
                if (isinstance(obj, dict) and obj.get("entity_id") == key
                        and isinstance(obj.get("state"), str) and len(obj["state"]) <= 40):
                    attrs = obj.get("attributes")
                    device_class = attrs.get("device_class") if isinstance(attrs, dict) else None
                    if not isinstance(device_class, str) or len(device_class) > 30:
                        device_class = None
                    states[key] = {
                        "state": obj["state"],
                        "attributes": {"device_class": device_class},
                        "last_reported": obj.get("last_reported"),
                        "last_updated": obj.get("last_updated"),
                    }
        except (ValueError, UnicodeError, RecursionError):
            states[key] = "invalid_response"
        except (TimeoutError, requests.exceptions.Timeout):
            states[key] = "timed_out"
        except Exception:
            # Provider messages may contain private data: never log or speak them.
            states[key] = "network_error"

    return states


COVER_ENTRY_CLASSES = {"garage", "door", "gate"}
CONTACT_CLASSES = {"door": "door", "window": "window", "garage_door": "garage",
                   "connectivity": "connectivity"}


def kind_for(key, spec, attrs):
    domain = key.split(".", 1)[0]
    fixed = {"lock": "lock", "alarm_control_panel": "alarm", "camera": "camera"}.get(domain)
    hint = spec.get("kind")
    if fixed:
        return fixed if hint in (None, fixed) else "unsupported"
    cls = attrs.get("device_class")
    if not isinstance(cls, str):
        cls = ""
    if domain == "cover":
        if cls in COVER_ENTRY_CLASSES and hint in (None, cls):
            return cls
        return "unsupported"
    if domain == "binary_sensor":
        actual = CONTACT_CLASSES.get(cls)
        if actual:
            return (hint or actual) if hint in (None, actual) or (actual == "door" and hint == "gate") else "unsupported"
        if cls == "opening" and hint in ENTRY:
            return hint
    return "unsupported"


def old_timestamp(obj, seconds, now):
    if not seconds:
        return False
    value = obj.get("last_reported") or obj.get("last_updated")
    if not isinstance(value, str) or len(value) > 40:
        return True
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return timestamp.tzinfo is None or not -30 <= (now - timestamp).total_seconds() <= seconds
    except (ValueError, OverflowError):
        return True


def classify(kind, state, mode, config, domain=None):
    if state in TRANSPORT:
        condition, priority = TRANSPORT[state]
        if state == "stale":
            condition = "has no recent Home Assistant report"
        return state, condition, priority, True
    if kind == "lock":
        facts = {"locked": ("is locked", 9), "unlocked": ("is unlocked", 3), "jammed": ("is jammed", 2),
                 "locking": ("is still locking", 4), "unlocking": ("is unlocking", 3),
                 "open": ("latch is open", 3), "opening": ("is releasing its latch", 3)}
    elif kind in ENTRY:
        if domain == "binary_sensor":
            state = {"on": "open", "off": "closed"}.get(state)
            facts = {"open": ("is open", 3), "closed": ("is closed", 9)}
        else:
            facts = {"closed": ("is closed", 9), "open": ("is open", 3),
                     "opening": ("is opening", 3), "closing": ("is still closing", 4)}
    elif kind == "alarm":
        if state in ARMED:
            expected = config.get(mode + "_modes", ARMED)
            mismatch = state not in expected
            if state == "armed_custom_bypass":
                spoken = "is armed with one or more zones or sensors bypassed"
                return state, spoken + (", not in an expected mode" if mismatch else ""), 2, False
            spoken = "is armed in " + state.removeprefix("armed_").replace("_", " ") + " mode"
            return state, spoken + (", not in an expected mode" if mismatch else ""), 4 if mismatch else 9, False
        facts = {"triggered": ("is triggered", 0), "pending": ("is pending and may trigger", 1),
                 "disarmed": ("is disarmed", 3), "arming": ("is still arming", 4),
                 "disarming": ("is disarming", 3)}
    elif kind == "camera":
        state = "available" if state in {"on", "idle", "streaming", "recording"} else state
        facts = {"available": ("is showing as available in Home Assistant", 9), "off": ("is switched off", 4)}
    elif kind == "connectivity":
        state = {"off": "disconnected", "on": "connected"}.get(state)
        facts = {"connected": ("is showing as connected in Home Assistant", 9),
                 "disconnected": ("is disconnected", 4)}
    else:
        return "unsupported", *TRANSPORT["unsupported"], True
    condition, priority = facts.get(state, TRANSPORT["unknown"])
    return (state if state in facts else "unknown"), condition, priority, state not in facts


def assess(config, mapping, mode="general", now=None):
    """Interpret only allowlisted states; a report timestamp is not a hardware heartbeat."""
    now = now or datetime.now(timezone.utc)
    rows = []
    for key, spec in config["entities"].items():
        obj = mapping.get(key, "missing")
        attrs = obj.get("attributes") if isinstance(obj, dict) else None
        kind = kind_for(key, spec, attrs if isinstance(attrs, dict) else {})
        state = obj.get("state", "unknown") if isinstance(obj, dict) else obj
        reported_state = state
        if not isinstance(state, str):
            state = "unknown"
        if state in TRANSPORT and kind == "unsupported" and spec.get("kind") in KINDS:
            # A hint may group an unavailable item, never make it a valid observation.
            kind = spec["kind"]
        if kind == "unsupported" and state not in TRANSPORT:
            state = "unsupported"
        if isinstance(obj, dict) and state not in TRANSPORT:
            age_limit = spec.get("max_age_seconds")
            has_time = bool(obj.get("last_reported") or obj.get("last_updated"))
            if not config.get("demo") and not has_time:
                state = "undated"
            elif old_timestamp(obj, age_limit if age_limit is not None else (7 * 86400 if has_time else None), now):
                state = "stale"
        state, condition, priority, uncertain = classify(kind, state, mode, config, key.split(".", 1)[0])
        if kind == "alarm" and reported_state == "triggered" and state in {"stale", "undated"}:
            condition = ("reported a triggered alarm without a timestamp, but I can't verify its current state"
                         if state == "undated" else
                         "last reported a triggered alarm, but I can't verify its current state")
            priority = 1
        rows.append({"id": key, "name": spec["name"], "kind": kind, "state": state,
                     "condition": condition, "priority": priority, "uncertain": uncertain})
    return sorted(number_aliases(rows), key=lambda row: (row["priority"], row["name"].casefold(), row["id"]))


def number_aliases(rows):
    aliases = {}
    for row in rows:
        k = normalize(row["name"])
        aliases[k] = aliases.get(k, 0) + 1
    counts = {}
    for row in sorted(rows, key=lambda row: row["id"]):
        alias = normalize(row["name"])
        if aliases[alias] > 1:
            counts[alias] = counts.get(alias, 0) + 1
            row["spoken_name"] = f"{row['name']} option {counts[alias]}"
    return rows


def display_name(row):
    return row.get("spoken_name", row["name"])


def say_rows(rows, limit):
    sentences = [f'{display_name(r)} {r["condition"]}.' for r in rows[:limit]]
    if len(rows) > limit:
        sentences.append(f"{len(rows) - limit} more to report. Say next for more.")
    return " ".join(sentences)


def coverage_notice(rows):
    count = sum(r["uncertain"] for r in rows)
    if not count:
        return ""
    if count == len(rows):
        return "I could not verify any selected device from Home Assistant."
    return f"Partial check: {count} of {len(rows)} selected devices had no usable current report."


GLOBAL_FAILURE_MESSAGES = {
    "no_auth": "Home Assistant rejected the token. Check the token in OpenHome before trying again.",
    "rate_limited": "Home Assistant is limiting reads. Wait briefly before trying again.",
    "redirected": "The address redirected. Use the direct Home Assistant Cloud HTTPS address.",
    "timed_out": "Home Assistant did not respond in time. Check the connection and try again.",
    "network_error": "I couldn't reach Home Assistant. Verify that your existing Cloud endpoint is reachable.",
    "endpoint_error": "Home Assistant returned an error. Try again when the integration is available.",
    "bridge_unavailable": "I couldn't get a current reading. Make sure the Bedtime Closeout companion is running and its device selections match. Then say check again.",
    "native_bridge_unavailable": "I couldn't read paired Home Assistant. Check the relay connection and pairing in Home Assistant. Then say check again.",
    "invalid_response": "The endpoint did not return a valid Home Assistant device reading.",
}


def failure_summary(rows):
    states = {r["state"] for r in rows}
    if len(states) == 1:
        issue = GLOBAL_FAILURE_MESSAGES.get(next(iter(states)))
        if issue:
            return issue + " I couldn't verify any selected devices."
    return ""


def alarm_gap(rows):
    return "" if any(r["kind"] == "alarm" and not r["uncertain"] for r in rows) else " No alarm was verified."


def format_report(rows, mode="general", full=False):
    if not rows:
        return "No supported devices are configured for that check."
    coverage = coverage_notice(rows)
    global_msg = failure_summary(rows)
    if global_msg:
        return global_msg
    alarm = alarm_gap(rows) if mode != "general" else ""
    if full:
        return " ".join(filter(None, (say_rows(rows, 6), coverage))) + alarm
    issues = [r for r in rows if r["priority"] < 9]
    if not issues:
        if not any(r["kind"] in ENTRY or r["kind"] in {"lock", "alarm"} for r in rows):
            return say_rows(rows, 2) + " This check didn't verify any doors, windows, locks or alarms."
        device_count = "one selected device" if len(rows) == 1 else f"{len(rows)} selected devices"
        return f"Home Assistant reported no issues for the {device_count} checked." + alarm
    return " ".join(filter(None, (say_rows(issues, 3), coverage))) + alarm


def compare(previous, current, confirmed=None):
    """Compare latest coverage separately from last confirmed per-entity state, if supplied."""
    if not previous and not confirmed:
        return "There is no earlier check in this session. " + format_report(current)
    failure = failure_summary(current)
    if failure:
        return failure
    old = {r["id"]: r for r in (previous or [])}
    known = ({r["id"]: r for r in old.values() if not r["uncertain"]} if confirmed is None else confirmed)
    def was(r):
        return old.get(r["id"])

    facts = [r for r in current if not r["uncertain"]]
    changes = [r for r in facts if r["id"] not in known or
               (r["state"], r["condition"]) != (known[r["id"]]["state"], known[r["id"]]["condition"])]
    restored = [r for r in facts if was(r) and was(r)["uncertain"]]
    gone = [r for r in current if r["uncertain"] and (not was(r) or
            (r["state"], r["condition"]) != (was(r)["state"], was(r)["condition"]))]
    vanished = len(old.keys() - {r["id"] for r in current})
    items = []
    changed_ids = {r["id"] for r in changes}
    for row in current:
        eid, name, condition = row["id"], display_name(row), row["condition"]
        if row in restored:
            before = known.get(eid)
            earlier = (f" Earlier it {before['condition'].replace('is ', 'was ', 1)}."
                       if before and before["state"] != row["state"] else "")
            items.append(f"{name} is reporting again and {condition}.{earlier}")
        elif row in changes or row in gone:
            items.append(f"{name} {condition}.")
        elif row["state"] == "triggered":
            items.append(f"{name} is still triggered.")
    if vanished:
        items.append(f"{vanished} previously selected devices were not in this check.")
    tail = [f'Still an issue: {display_name(r)} {r["condition"]}.' for r in facts if
            r["priority"] < 9 and r["state"] != "triggered" and r["id"] not in changed_ids and r not in restored]
    parts = items[:3]
    if len(items) > 3:
        parts.append(f"{len(items) - 3} more updates. Ask for the full report.")
    if not parts:
        parts.append("No confirmed changes." if any(r["uncertain"] for r in current)
                     else "No changes since the last check.")
    if tail:
        available = max(1, 4 - len(parts))
        parts += tail[:available]
        if len(tail) > available:
            parts.append(f"{len(tail) - available} other issues remain.")
    coverage = coverage_notice(current)
    if coverage:
        parts.append(coverage)
    return " ".join(parts)


def closeout(rows, previous=None, skipped=0):
    """Say what needs a trip, what cleared, and what still wasn't verified."""
    old = {r["id"]: r for r in (previous or [])}
    pending = [r for r in rows if r["priority"] < 9 and not r["uncertain"]]
    gaps = [r for r in rows if r["uncertain"]]
    if not rows:
        return "I couldn't verify any selected devices.", []
    failure = failure_summary(rows)
    if failure:
        return failure, pending + gaps
    recovered = [r for r in rows if not r["uncertain"] and r["id"] in old and old[r["id"]]["uncertain"]]
    fixed = [r for r in rows if r["priority"] == 9 and not r["uncertain"]
             and r["id"] in old and old[r["id"]]["priority"] < 9
             and not old[r["id"]]["uncertain"]]
    lost = set(old) - {r["id"] for r in rows}
    status = []
    newly_reported = {r["id"] for r in pending if r["id"] in old
                      and not old[r["id"]]["uncertain"] and old[r["id"]]["priority"] == 9}

    def issue_sentence(row):
        condition = row["condition"]
        still = row["id"] in old and old[row["id"]]["state"] == row["state"]
        if row in recovered:
            return f"{display_name(row)} is reporting again and {condition}."
        if row["id"] in newly_reported and row["priority"] > 1:
            return f"New issue: {display_name(row)} {condition}."
        if still and condition.startswith("is ") and not condition.startswith("is still "):
            condition = "is still " + condition[3:]
        return f'{display_name(row)} {condition}.'

    urgent_count = 0
    # A new problem wins ties within normal-priority issues, never ahead of an alarm.
    pending.sort(key=lambda row: (row["priority"], row["id"] not in newly_reported))
    # Name a newly missing reading before one already called out.
    gaps.sort(key=lambda row: (row["priority"], not (
        row["id"] in old and not old[row["id"]]["uncertain"])))
    ordered = pending + gaps
    for row in pending[:2]:
        if row["priority"] <= 1:
            status.append(issue_sentence(row))
            urgent_count += 1
    historical_alarm = next((r for r in gaps if r["kind"] == "alarm" and r["priority"] == 1), None)
    if historical_alarm:
        status.append(f'{display_name(historical_alarm)} {historical_alarm["condition"]}.')
    if fixed:
        row = fixed[0]
        name, condition = display_name(row), row["condition"]
        status.append(f"{name} now reports {row['state']}." if row["state"] in {"closed", "locked"}
                      else f"{name} {condition} now.")
        if len(fixed) > 1:
            status.append(f"{len(fixed) - 1} other earlier issues cleared.")
    status.extend(issue_sentence(row) for row in pending[urgent_count:2])
    if previous is not None and len(pending) == 1 and not gaps and not skipped and not lost and fixed and pending[0]["priority"] > 1:
        status[-1] = "One selected issue remains: " + status[-1]
    if len(pending) > 2:
        count = len(pending) - 2
        status.append(f"{count} other {'issue needs' if count == 1 else 'issues need'} attention. Say next for the rest.")
    recovered = sorted((r for r in recovered if r not in pending[:2]),
                       key=lambda r: (r["kind"] not in ENTRY and r["kind"] not in {"lock", "alarm"}, r["name"].casefold()))
    if recovered:
        item = recovered[0]
        restored_detail = f' and reports {item["state"]}' if item["state"] in {"closed", "open", "locked", "unlocked"} else ""
        status.append(f"{display_name(item)} is reporting again{restored_detail}.")
        if len(recovered) > 1:
            count = len(recovered) - 1
            status.append(f"{count} other {'reading' if count == 1 else 'readings'} returned.")
    regular_gaps = [r for r in gaps if r is not historical_alarm]
    if regular_gaps:
        first = display_name(regular_gaps[0])
        still = regular_gaps[0]["id"] in old and old[regular_gaps[0]["id"]]["uncertain"]
        rest = f" and {len(regular_gaps) - 1} more" if len(regular_gaps) > 1 else ""
        status.append(("I still couldn't verify " if still else "I couldn't verify ") + first + rest + ".")
        if len(regular_gaps) > 1:
            status.append("Say which checks failed to hear the unverified devices.")
    if lost or skipped:
        status.append(f"{len(lost) + skipped} selected checks weren't covered.")
    if not pending and not gaps and not skipped and not lost:
        if not any(r["kind"] in ENTRY or r["kind"] in {"lock", "alarm"} for r in rows):
            if not recovered:
                status.append(say_rows(rows, 2))
            status.append("This check didn't verify any doors, windows, locks or alarms.")
        else:
            count = len(rows)
            unchanged_clear = len(old) == count and all(
                r["id"] in old and (r["state"], r["condition"]) == (old[r["id"]]["state"], old[r["id"]]["condition"])
                for r in rows)
            prefix = "Still no" if unchanged_clear else "No"
            if len(fixed) == 1:
                status.append("That was the last item on this check.")
            status.append(f"{prefix} {'issue' if count == 1 else 'issues'} reported across the {count} selected {'check' if count == 1 else 'checks'}.")
    return " ".join(status), ordered


def closeout_report(rows, previous=None, skipped=0):
    speech, ordered = closeout(rows, previous, skipped)
    if not failure_summary(rows):
        speech += alarm_gap(rows)
    return speech, ordered


def announced_closeout(ordered):
    pending = [r["id"] for r in ordered if not r["uncertain"]][:2]
    gaps = [r for r in ordered if r["uncertain"]]
    historical = [r for r in gaps if r["kind"] == "alarm" and r["priority"] == 1][:1]
    other = [r for r in gaps if r not in historical][:1]
    return set(pending + [r["id"] for r in historical + other])


VOICE_FILTERS = FILTERS | {"locks_unlocked", "entries_open", "doors_windows", "doors_windows_open"}


def normalize(text):
    return " ".join(re.findall(r"[^\W_]+", text[:220].casefold())) if isinstance(text, str) else ""


def contextual(query):
    if re.search(r"\b(?:not|never|no)\b.*\b(?:leave|leaving|bed|bedtime)\b", query):
        return "general"
    if query in BEDTIME_QUESTIONS or re.fullmatch(r"(?:can|should) (?:i|we) go to bed", query):
        return "bedtime"
    if re.search(r"\b(leaving|leave|heading out|going out|away check)\b", query):
        return "leaving"
    if re.search(r"\b(bedtime|going to bed|before bed|good night|night check)\b", query):
        return "bedtime"
    return "general"


def _unpad(q):
    return re.sub(r" (?:please|thanks|thank you)$", "", re.sub(
        r"^(?:(?:hey openhome|openhome|thanks|thank you|okay|ok|please) )+", "", q))


def _core(q):
    return re.sub(r"^(?:(?:can|could|would|will) you |i want you to )(?:please )?", "", q)


# The routine keeps three concepts separate: which target the speaker means,
# whether they want a fresh reading, and whether they want a comparison.
def turn_core(text):
    q = _core(_unpad(normalize(text)))
    q = re.sub(r"^(?:(?:no|sorry)(?: i meant| i mean| not that| actually)|actually) ", "", q)
    q = re.sub(r"^(?:i m back|i am back|back now) (?:so )?", "", q)
    q = re.sub(r"^(?:look to see|make sure|confirm) (?:(?:that|if|whether) )?|^check (?:that|if|whether) ", "", q)
    return re.sub(r" (?:real quick|really quickly|for a second|for me|would you|if you could)$", "", q)


def pause_request(text):
    q = re.sub(r"^(?:so |and )", "", text)
    return bool(re.fullmatch(r"(?:give (?:me|us) (?:a|one|another) (?:sec|second|minute|moment)|"
                    r"(?:hang|hold) (?:on|tight)(?: (?:a|one) (?:sec|second|minute|moment))?|"
                    r"(?:wait|one moment|one sec|just a moment|just a sec)(?: (?:a|one) (?:sec|second|minute|moment))?|"
                    r"i m (?:going|walking) to (?:close|shut|lock) .+)", q))


def routine_turn(text):
    # Cancellation and device-control checks run before this classifier.
    q = re.sub(r"^(?:so |and )", "", text)
    inquiry = re.sub(r"^(?:just )?(?:tell|show) (?:me|us) ", "", q)
    if pause_request(q):
        return "hold"
    # Elliptical followups inside an active routine, not device commands.
    if re.fullmatch(r"(?:what|anything) else", q):
        return "more_issues"
    if re.fullmatch(r"did (?:i|we) (?:miss|forget|overlook) (?:anything|something)", q):
        return "recheck"
    if re.fullmatch(r"(?:try (?:it|that|the check)|(?:take|have) (?:one|a) more look)"
                    r"(?: (?:again|now|this time))?", q):
        return "recheck"
    if re.fullmatch(r"i (?:m|am) back|back now|i m here again", q):
        return "returned"
    if re.fullmatch(r"(?:sorry )?(?:what was that|what did you (?:just )?say|say that again|pardon(?: me)?|come again)", q):
        return "repeat"
    recall = re.fullmatch(r"what (?:did you say|did you report) (?:is |was )?(open|unlocked|left)", q)
    if recall:
        return {"open": "entries_open", "unlocked": "locks_unlocked", "left": "remaining"}[recall.group(1)]
    if re.fullmatch(r"(?:what|which ones) (?:are|is|s) (?:still )?(?:outstanding|unresolved)|"
                    r"(?:what|which ones) (?:do (?:i|we)|should (?:i|we)) "
                    r"(?:still )?(?:need to )?(?:worry about|handle|take care of|deal with)", q):
        return "remaining"
    if re.match(r"^what (?:has |s )?changed (?:after|since|when) ", inquiry):
        # Describing an action is not evidence that a device changed; read again.
        tail = re.sub(r"^what (?:has |s )?changed (?:after|since|when) ", "", inquiry)
        return "changes" if re.match(r"^(?:the |your |we )(?:last |previous )?check|^you (?:last )?checked", tail) else "recheck"
    if re.fullmatch(r"(?:better|any better|now|how about this time|did (?:that|it) (?:fix it|work|help)|"
                    r"all (?:good|set|sorted)|is everything (?:all right|alright|sorted|shut|closed)|"
                    r"(?:is|are) (?:it|things|we) (?:better|sorted|all set))(?: now| yet)?", q):
        return "recheck"
    if re.fullmatch(r"(?:is (?:my |the |our )?(?:(?:whole )?house|home|everything|it) (?:safe|secure|fine)|"
                    r"(?:can|should) (?:i|we) (?:go to bed|go to sleep|turn in|call it a night)|"
                    r"(?:(?:is|there|there s|is there) )?(?:anything|something) (?:else )?(?:i need |to )?(?:to )?worry about)"
                    r"(?: (?:right )?now| yet)?", inquiry):
        # Preserve recall for the established bare 'is the whole house safe?'
        # wording inside an active check; actionable/timed questions read live.
        if inquiry in {"is the whole house safe", "is the house safe", "is it fine"}:
            return "remaining"
        return "recheck"
    if re.fullmatch(r"(?:just )?(?:check|recheck|re check|double check|look at) "
                    r"(?:(?:the |my |our )?(?:whole )?(?:house|home)|all (?:of )?(?:it|that|the selected devices)|everything)"
                    r"(?: again| now| once more| one more time)?", q):
        return "recheck"
    return ""


def routine_intent(text):
    """Interpret the purpose of a routine turn separately from device lookup."""
    q = re.sub(r"^(?:i m (?:heading|going|walking) (?:upstairs|downstairs|back|away)|i m back) ", "", text)
    if re.fullmatch(r"(?:which(?: one| ones)?|what|where) (?:first|next)|(?:what should (?:i|we) (?:check|do|deal with) first|which one first|where should (?:i|we) start)", q):
        return "first_issue"
    if re.fullmatch(r"(?:which (?:one|ones|things|issues)|what(?: else)? (?:do (?:i|we) need to (?:close|lock|check|fix)|needs attention|remains|is open)|(?:what(?: s| is)|anything) (?:(?:still|actually) )?left)", q):
        return "remaining"
    if re.fullmatch(r"(?:(?:tell|show) (?:me|us) )?(?:what (?:has |s )?changed|what did you notice|what s different)(?: (?:on|in|since) (?:the |your )?last check)?", q):
        return "changes"
    if re.fullmatch(r"(?:can|should) (?:i|we) go to (?:bed|sleep)(?: now)?|(?:okay )?is (?:the (?:whole )?house safe|it fine)", q):
        return "remaining"
    if re.fullmatch(r"(?:(?:just |please )?(?:check|recheck|re check|double check)|(?:take|have) (?:another|a fresh) look)(?: (?:it |that |the check )?(?:again|one more time|once more|now|for me))?|(?:can you )?(?:look|check) (?:once more|again)|(?:how (?:s|is) it looking|is everything (?:good|fine|okay)|did that do it)(?: now)?", q):
        return "recheck"
    # A report of an action followed by a request to check is always a full recheck,
    # not permission to operate a device and not only a report on the named device.
    if re.fullmatch(r"i(?: ve| have)? (?:just )?(?:closed|shut|locked|fixed) .{1,110}? (?:(?:can you )?(?:check|look|recheck|double check)(?: again| once more| one more time)?)", q):
        return "recheck"
    return ""


def command(text):
    q = _unpad(normalize(text))
    s = _core(q)
    corrected = bool(re.match(r"^(?:no|sorry) (?:i mean|i meant|not that|actually) .+", s))
    if corrected:
        s = turn_core(s)
    if s == "and no":
        if normalize(text).endswith(("no thanks", "no thank you")):
            return "exit", q
        return "voice_ambiguity", q
    if s in {"no", "no thanks", "done", "that s all", "never mind", "nevermind", "thanks", "thank you", "and no thanks"} or re.fullmatch(
        r"(?:stop|cancel|exit|end|quit)(?: (?:the )?(?:check|security check|home security check|report|now))?", s
    ) or re.match(r"^(?:don t|do not|no need to) (?:ask |tell me )?(?:is (?:the )?house secure|is everything secure)\b", s) or re.match(r"^(?:don t|do not|no need to|stop) (?:do |run |start |give me )?(?:a |the )?(?:check|security check|home security check)\b", s):
        return "exit", q
    if (not corrected and re.match(r"^(?:no |don t|do not|no need to|i don t (?:want|need) you to)\b", s)) or re.search(
        r"\b(?:don t|do not|no need to|no more) (?:do |run |need |a |the )?(?:check|checks|recheck|re check|double check|scan|look)\b", s
    ):
        return "exit", q
    if re.fullmatch(r"(?:all done|we re done|i m done|nothing else|that s (?:all|enough) (?:for tonight|for now)|no more checks|(?:thanks |thank you )?(?:you too )?good ?night)", s):
        return "exit", q
    if re.fullmatch(r"i(?: ve| have)? (?:just )?(?:closed|shut|locked|fixed) (?:it|that|the [\w ]{2,42})(?: can you)?(?: check again)?", s):
        return "recheck", q
    if re.search(r"\b(?:footage|recording|recordings|live feed|camera feed|video stream|camera stream|snapshot|record)\b", s):
        return "media", q
    if (re.match(r"^(?:unlock|lock|open|close|arm|disarm|turn on|turn off|activate|disable|enable|set)\b", s)
            and not re.match(r"^lock (?:status|state)\b", s)
            or re.search(r"\b(?:and|then|says|said|to) (?:unlock|lock|open|close|arm|disarm|turn on|turn off) (?:my|the|that|it)\b", s)):
        return "control", q
    if re.search(r"\b(?:tomorrow|next week|later tonight|every night|remind me)\b", s) and re.search(r"\b(?:check|bedtime|closeout|security)\b", s):
        return "schedule", q
    clauses = [part.strip() for part in re.split(r"[.!?;,]+", text[:220]) if normalize(part)] if isinstance(text, str) else []
    if len(clauses) > 1 and not corrected:
        # Speech recognition often punctuates a pause as two independent clauses.
        # Obey explicit safety/exit clauses before holding or doing a fresh read.
        actions = [command(part)[0] for part in clauses]
        for guarded in ("exit", "media", "control", "schedule"):
            if guarded in actions:
                return guarded, q
        if all(action == "hold" for action in actions):
            return "hold", q
        if len(clauses) == 2 and re.fullmatch(
            r"i(?: ve| have)? (?:just )?(?:closed|shut|locked|fixed) .{1,100}",
            turn_core(clauses[0]),
        ) and actions[-1] == "recheck":
            return "recheck", q
    if action := routine_turn(turn_core(s)):
        return action, q
    if s in BEDTIME_QUESTIONS:
        return "mode", q
    if action := routine_intent(s):
        return action, q
    if re.fullmatch(r"(?:what should (?:i|we) (?:check|do) first|which one first|where should (?:i|we) start)", s):
        return "first_issue", q
    if re.fullmatch(r"(?:what (?:s|is) (?:(?:still|actually) )?left|what still needs attention|what remains)", s):
        return "remaining", q
    if re.fullmatch(r"(?:what (?:did you|have you)(?: actually| just)? check|what was checked|what did you look at|which devices did you check)", s):
        return "coverage", q
    if re.fullmatch(r"(?:(?:tell me )?(?:what|which(?: devices| ones)?) (?:(?:couldn t|can t) you|could you not|you (?:couldn t|could not|can t)) (?:check|verify)|which checks failed|what s unverified)", s):
        return "gaps", q
    if re.fullmatch(r"(?:did you (?:actually )?check|have you (?:actually )?checked) .+", s):
        return "coverage_one", q
    if re.fullmatch(r"(?:check again|recheck|re check|check now|refresh|run (?:the |that )?check again|and now|how about now|what about now|are we good now|are we good|is everything okay now|is it fixed now|is it fixed|can you check again|done check|done recheck|done check again|i fixed it|i took care of it|i closed it|i locked it)(?: now| for me)?", s):
        return "recheck", q
    if re.fullmatch(r"(?:what (?:has |s )?changed|what did you notice|what s different)(?: (?:on|in|since) (?:the |your )?last check)?", s):
        return "changes", q
    if re.fullmatch(r"(?:anything change(?:d)?|any changes|what(?: has| s)? changed|what s different|any better)(?: (?:yet|now|right now|this time))?", s):
        return "recheck", q
    if re.fullmatch(r"(?:repeat(?: that| the last (?:answer|report))?|say (?:that|it) again|what did you say|come again)", s):
        return "repeat", q
    if s in {"more details", "give me details", "details", "tell me more", "elaborate"}:
        return "detail", q
    if s in {"next", "next page", "more", "continue", "keep going", "read the rest"}:
        return "next", q
    if re.search(r"\b(?:previous|earlier|last check)\b.*\b(?:issues?|problems?)\b|\b(?:issues?|problems?)\b.*\b(?:previous|earlier|last check)\b", s):
        return "previous_issues", q
    if s in {"what was wrong before", "what was open before", "what was the earlier issue"}:
        return "previous_issues", q
    if s in {"not done", "i m not done", "anything else", "any other issues", "other issues", "any other problems", "what else needs attention"}:
        return "more_issues", q
    if re.search(r"\b(?:full report|all devices|all statuses)\b", s) or s in {"everything", "tell me everything", "give me everything"}:
        return "full", q
    if re.search(r"\b(?:offline|availability|unavailable|disconnected|not responding)\b", s):
        return "offline", q
    if re.fullmatch(r"(?:is|are) (?:everything|(?:all )?(?:the )?doors|all locks) locked", s):
        return "locks_unlocked", q
    if re.search(r"\bdoors\b.*\bunlocked\b", s):
        return "locks_unlocked", q
    if re.search(r"\b(?:locks|what s unlocked|anything unlocked)\b", s):
        return ("locks_unlocked" if re.search(r"\b(?:unlocked|not locked)\b", s) else "locks"), q
    if re.fullmatch(r"(?:is anything (?:still )?open|anything (?:still )?open|what (?:is|s) (?:still )?open|have (?:i|we) left anything open|did (?:i|we) leave anything open)(?: (?:now|right now|currently))?", s):
        return "entries_open", q
    suffix = "_open" if re.search(r"\b(?:open|not closed)\b", s) else ""
    windows, doors = bool(re.search(r"\bwindows\b", s)), bool(re.search(r"\bdoors\b", s))
    if windows or doors:
        if re.search(r"\bnot open\b", s):
            suffix = ""
        return ("doors_windows" if windows and doors else "windows" if windows else "doors") + suffix, q
    if re.search(r"\b(?:entries|entry points|openings)\b", s):
        return "entries" + suffix, q
    if s in {"alarm", "alarm status", "check the alarm", "is the alarm armed", "is alarm armed", "is the alarm disarmed"}:
        return "alarm", q
    return "match", q


def device_kind(row):
    # Preflight has only an entity ID and an optional hint; do not overrule a live classification.
    return row["kind"] or {"lock": "lock", "alarm_control_panel": "alarm",
                            "camera": "camera"}.get(row["id"].split(".", 1)[0], "")


def answer_scope(part):
    if (re.search(r"\b(?:locked|unlocked|locking|unlocking)\b", part) or
            re.fullmatch(r"did .+ (?:lock|unlock)(?: (?:yet|now|just now))?", part) or
            part in {"did i lock up", "are we locked up"}):
        return "lock"
    if re.search(r"\b(?:open|closed|close|opening|closing)\b", part) and not re.search(r"\b(?:lock|latch)\b", part):
        return "contact"
    if re.search(r"\b(?:armed|disarmed|triggered)\b", part):
        return "alarm"
    return ""


def supports_scope(row, scope):
    kind = device_kind(row)
    if not scope:
        return True
    if scope == "contact":
        # Unclassified preflight covers/contacts must be read before they can be identified.
        return kind in ENTRY or (not kind and row["id"].split(".", 1)[0] in {"cover", "binary_sensor"})
    return kind == scope


def _peer_stem(row):
    return re.sub(r" (?:lock|contact|sensor)$", "", normalize(row["name"]))


def focus_status(rows, q, focus, prefix):
    if not re.match(r"^(?:is|are|was|were|did|has|have|check|what about) (?:it|they|that|them|those)\b", q):
        return None
    if not re.fullmatch(r"(?:is|are|was|were|did|has|have|check|what about) (?:it|they|that|them|those)"
                        r"(?: (?:still|now|currently|right|just|only|or|and|open|close|closed|lock|locked|unlock|unlocked|armed|disarmed|triggered|again|yet))*", q):
        return None
    focused = [r for r in rows if r["id"] in focus]
    if not focused:
        return "which_device", q, []
    singular = bool(re.search(r"\b(?:it|that)\b", q))
    stems = {_peer_stem(r) for r in focused}
    if singular and len(stems) > 1:
        return prefix + "ambiguous", q, focused
    scopes = list(dict.fromkeys(filter(None, (answer_scope(part) for part in re.split(r" (?:or|and) ", q)))))
    if not scopes:
        return prefix + "match", q, focused
    peers = focused
    if len(stems) == 1:
        peers = focused + [r for r in rows if r not in focused and _peer_stem(r) in stems]
    chosen, missing = [], []
    for scope in scopes:
        matches = [row for row in peers if supports_scope(row, scope)]
        if not matches:
            missing.append(scope)
        elif singular and len(matches) > 1:
            return prefix + "ambiguous", q, matches
        else:
            chosen += [row for row in matches if row not in chosen]
    if not chosen:
        return missing[0] + "_required", q, []
    if missing:
        return prefix + "scope_partial", ",".join(missing), chosen
    return prefix + "match", q, chosen


def _targets(rows, query, enforce_scope=False, unsupported=None):
    ignored = set("a the that my our is are was were has have and what about tell me check status state open close closed locked unlocked locking unlocking again for of now there it which can could would will you still armed disarmed how look see if just right currently whether give on did do i leave left yet real quick actually think sure confirm verify only already".split())

    def candidates(part):
        choices = [r for r in rows if r.get("spoken_name")
                   and f' {normalize(r["spoken_name"])} ' in f" {part} "]
        if choices:
            return choices
        exact = [r for r in rows if normalize(r["name"]) and f' {normalize(r["name"])} ' in f" {part} "]
        if exact:
            size = max(len(normalize(r["name"]).split()) for r in exact)
            exact = [r for r in exact if len(normalize(r["name"]).split()) == size]
            if enforce_scope:
                # "Front door" and "Front door lock" may name the same doorway,
                # but each predicate still requires its own device class.
                stems = {normalize(r["name"]) for r in exact if supports_scope(r, "contact")}
                paired = [r for r in rows if device_kind(r) == "lock" and
                          normalize(r["name"]).endswith(" lock") and
                          normalize(r["name"]).removesuffix(" lock") in stems]
                exact += [r for r in paired if r not in exact]
            return exact
        words = set(part.split()) - ignored
        return [r for r in rows if words and words <= (set(normalize(r["name"]).split()) | {r["kind"]})]

    def protect(label):
        return re.sub(r"\b(and|or|plus)\b", r"_\1_", label)

    for r in rows:
        name = normalize(r["name"])
        protected = protect(name)
        if name != protected:
            query = re.sub(rf"\b{re.escape(name)}\b", protected, query)
    result, ambiguous, unanswered = {}, False, False
    antecedent = []
    for part in re.split(r"\b(?:and|or|plus)\b", query):
        part = re.sub(r"_(and|or|plus)_", r"\1", part)
        matches = candidates(part)
        if enforce_scope and answer_scope(part) and not matches and antecedent and re.fullmatch(
            r" *(?:(?:is|was) )?(?:it )?(?:(?:still|also|actually) )?(?:open|close|closed|locked|unlocked|armed|disarmed)(?: now| right now)? *", part
        ):
            matches = antecedent
        if matches:
            antecedent = matches
        if enforce_scope and matches:
            scope = answer_scope(part)
            eligible = [row for row in matches if supports_scope(row, scope)]
            if not eligible and unsupported is not None:
                unsupported.add(scope)
            matches = eligible
        ambiguous |= len(matches) > 1
        unanswered |= bool(part.strip()) and not matches
        result.update((r["id"], r) for r in matches)
    return list(result.values()), ambiguous, unanswered


def find_devices(rows, query):
    return _targets(rows, query)[0]


def selection(action, rows):
    if action == "offline":
        return [r for r in rows if (r["state"] in TRANSPORT and r["state"] != "unsupported")
                or r["state"] in {"disconnected", "off"}]
    base = action.removesuffix("_open").removesuffix("_unlocked")
    kinds = {"locks": {"lock"}, "entries": ENTRY, "alarm": {"alarm"}, "windows": {"window"},
             "doors": {"door", "garage", "gate"}, "doors_windows": ENTRY}.get(base, set())
    subset = [r for r in rows if r["kind"] in kinds]
    if action.endswith("_open"):
        return [r for r in subset if r["state"] != "closed"]
    if action == "locks_unlocked":
        return [r for r in subset if r["state"] != "locked"]
    return subset


def group_query(query):
    query = re.sub(r"^(?:what about|check|report on|status of|how about|anything (?:open |wrong )?(?:in |at )?) ", "", _core(query))
    return re.sub(r" (?:right now|now|currently)$", "", query.removeprefix("the "))


def intent(text, rows, config, focus=()):
    """Return (action, normalized query, selected rows). fresh: scopes require a new snapshot."""
    whole = _unpad(normalize(text))
    q = re.sub(r"^(?:do|run|start|give me|perform) (?:a |the )?", "", turn_core(whole))
    action, _ = command(text)
    if action in {"exit", "media", "control", "schedule"}:
        return action, whole, []
    if not whole:
        return "unclear", whole, []
    trigger = next((p for p in TRIGGERS if q == p or q.startswith(p + " ")), "")
    if trigger:
        q = re.sub(r"^(?:and|for) ", "", q[len(trigger):].strip())
        if not q or re.fullmatch(r"(?:before (?:i|we) leave|before bed|me|now|right now)", q):
            return "summary", whole, []
        action, _ = command(q)
    if action in {"repeat", "detail", "previous_issues", "recheck", "changes", "next", "more_issues", "exit", "media", "control", "remaining", "coverage", "gaps", "mode", "first_issue", "voice_ambiguity", "hold", "returned"}:
        return action, q, []
    timed = bool(re.search(r"\b(?:now|yet|currently|fresh reading|latest reading|again)\b", q))
    direct_check = bool(re.search(r"\b(?:check|confirm|make sure|verify)\b", _core(whole))) and not re.match(
        r"^(?:what|which|did you|have you)\b", whole)
    completion_question = bool(re.fullmatch(r"did .+ (?:close|shut|open|lock|unlock)(?: (?:yet|now|just now))?", q))
    prefix = "fresh:" if timed or direct_check or completion_question or q.startswith("did it ") else ""
    q = re.sub(r"\bshut\b", "closed", q)
    if re.search(r"\b(?:are|were) (?:all|both)(?: of)? (?:the |my )?(?:doors|windows|openings)\b", q) and answer_scope(q) == "contact":
        return prefix + ("windows" if "windows" in q else "doors" if "doors" in q else "entries"), q, []
    if action == "full":
        return prefix + action, q, []
    group = group_query(q.removeprefix("and "))
    if group in config.get("groups", {}):
        return prefix + "group", group, [r for r in rows if r["id"] in config["groups"][group]]
    if group in {"upstairs", "downstairs", "basement", "outside", "first floor", "second floor"}:
        return "room_not_selected", group, []
    if re.search(r"\b(?:weather|temperature forecast|time is it|play music|tell me a joke)\b", q):
        return "handoff", q, []
    if action == "coverage_one":
        target = re.sub(r"^(?:did you (?:actually )?check|have you (?:actually )?checked) ", "", q)
        matches, ambiguous, unanswered = _targets(rows, target)
        if unanswered and matches:
            return "coverage_partial", target, matches
        return ("ambiguous" if ambiguous else "coverage_one"), target, matches
    if q in {"did i lock up", "are we locked up"}:
        return "fresh:locks_unlocked", q, []
    rejected = set()
    matches, ambiguous, unanswered = _targets(rows, q.removeprefix("and "), enforce_scope=True, unsupported=rejected)
    reference = focus_status(rows, q, focus, prefix)
    if reference:
        return reference
    if not matches and rejected:
        scope = next(iter(sorted(rejected)))
        return scope + "_required", q, []
    if action in VOICE_FILTERS and (not matches or action in {"doors_windows", "doors_windows_open"}):
        return prefix + action, q, []
    if matches:
        if ambiguous:
            return prefix + "ambiguous", q, matches
        if rejected:
            return prefix + "scope_partial", ",".join(sorted(rejected)), matches
        return prefix + ("partial_match" if unanswered else "match"), q, matches
    if re.fullmatch(r"(?:can|should) (?:i|we) go to bed", whole):
        return "mode", whole, []
    if contextual(whole) != "general" and (
        trigger or re.fullmatch(r"(?:i m |we re )?(?:leaving(?: home)?|heading out|going out|going to bed|before bed|bedtime|night check)|check before (?:bed|leaving)", q)
    ):
        return "mode", whole, []
    if trigger or re.search(r"\b(?:home security|configured device|door|window|alarm|lock|garage|gate|camera|closed|locked|unlocked|armed|disarmed|upstairs|downstairs|outside|basement)\b", q) or re.fullmatch(r"(?:which|what about|and (?:that|them|this)|is that it|is that all)(?: (?:one|ones|again))?", q):
        return "unclear", q, []
    return "handoff", q, []


def initial_request(text, config):
    whole = _unpad(normalize(text))
    kinds = {"lock": "lock", "alarm_control_panel": "alarm", "camera": "camera"}
    rows = [{"id": k, "name": v["name"], "kind": v.get("kind") or kinds.get(k.split(".", 1)[0], "")}
            for k, v in config["entities"].items()]
    action, query, _ = intent(text, number_aliases(rows), config)
    if action in {"next", "more_issues", "previous_issues", "repeat", "detail", "remaining", "coverage", "coverage_one", "gaps", "first_issue", "voice_ambiguity", "which_device", "hold", "returned"}:
        action = "unclear"
    return action, query, contextual(whole)


def format_selection(action, rows, limit):
    page = selection(action, rows)
    seen_type = any(r["kind"] == "unsupported" for r in rows)
    if action == "offline":
        if page:
            return say_rows(page, limit), page
        qualifier = " Some selected devices could not be classified." if seen_type else ""
        return "None reported being offline." + qualifier, page
    if action.endswith("_open") or action == "locks_unlocked":
        positive_state = "unlocked" if action == "locks_unlocked" else "open"
        actual = [r for r in page if r["state"] == positive_state]
        other = [r for r in page if r["state"] != positive_state]
        if actual:
            message = " ".join(f'{display_name(r)} {r["condition"]}.' for r in actual[:limit])
        else:
            base = "locks" if action == "locks_unlocked" else action.removesuffix("_open")
            if not selection(base, rows) and not seen_type:
                return "None of those device types are selected.", []
            message = f"None of those devices reported {positive_state}."
        if other:
            shown = min(max(limit - len(actual), 0), len(other))
            if shown:
                message += " Still to verify: " + " ".join(
                    f'{display_name(r)} {r["condition"]}.' for r in other[:shown]
                )
            if len(other) > shown:
                message += f" {len(other) - shown} more could not be confirmed."
        if seen_type:
            message += " Some selected devices could not be classified."
        if action == "locks_unlocked":
            message += " This covers only selected lock devices, not whether the doors or garage are closed."
        ordered = actual + other
        if len(ordered) > limit:
            message += " Say next for the rest."
        return message, ordered
    if page:
        message = say_rows(page, limit)
        if action in {"doors", "windows", "entries", "doors_windows"}:
            message += " This covers only selected opening sensors, not every opening. A lock alone can't verify whether a door is closed."
        if seen_type:
            message += " Some selected devices could not be classified."
        return message, page
    if seen_type:
        return "I couldn't verify any devices of that type. Some selected devices could not be classified.", page
    return "None of those devices are selected.", page


SCOPE_GAP = {
    "contact": "I can check a lock, but that doesn't tell me whether the door is physically open. I need a selected contact to check that.",
    "lock": "Open or closed doesn't tell me whether it is locked. I didn't verify a matching lock.",
    "alarm": "I didn't verify a matching alarm. I can't infer its mode from other devices.",
}


def disambiguation_choice(phrase, choices):
    q = _unpad(normalize(phrase))
    match = re.fullmatch(r"(?:the )?(?:option )?(first|second|third|one|two|three|1|2|3)(?: one| option)?", q)
    if not match:
        return []
    n = {"first": 0, "one": 0, "1": 0, "second": 1, "two": 1, "2": 1,
         "third": 2, "three": 2, "3": 2}[match.group(1)]
    return choices[n:n+1]


def disambiguation(rows):
    labels = [display_name(r) for r in rows[:3]]
    return "I found more than one match: " + ", ".join(labels) + ". Which one should I check?"


def demo_snapshot(cycle, guided=False):
    data = DEMO | (DEMO_RECHECK if cycle else {})
    if guided:
        data = data | {"alarm_control_panel.demo_house": {"state": "armed_home", "attributes": {}}}
        if cycle >= 2:
            data["cover.demo_garage"] = {"state": "closed", "attributes": {"device_class": "garage"}}
    return {key: value.copy() for key, value in data.items()}


_bc_TARGET = "bedtime-closeout-v1"
_bc_MAX_PACKET = 16_384
_bc_ENTITY = re.compile(r"(?:alarm_control_panel|binary_sensor|camera|cover|lock)\.[a-z0-9_]{1,80}")
_bc_PAIR = re.compile(r"[0-9a-f]{64}")
_bc_CLIENT = re.compile(r"bedtime-[0-9a-f]{16}")
_bc_MISSING = frozenset({"missing", "not_checked", "not_authorized", "network_error", "timed_out"})

def _bc_unique_pairs(pairs):
    checked = {}
    for key, value in pairs:
        if key in checked:
            raise ValueError("Repeated message field")
        checked[key] = value
    return checked

def _bc_unpack(raw, limit=_bc_MAX_PACKET):
    if not isinstance(raw, str) or len(raw) > limit:
        raise ValueError("Invalid message")
    value = json.loads(raw, object_pairs_hook=_bc_unique_pairs)
    if not isinstance(value, dict):
        raise ValueError("Invalid message")
    return value

def _bc_compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, sort_keys=True, allow_nan=False)

def _bc_mac(pair, direction, payload):
    if not isinstance(pair, str) or not _bc_PAIR.fullmatch(pair):
        raise ValueError("Invalid pairing key")
    return hmac.new(bytes.fromhex(pair), (direction+"\n"+_bc_compact(payload)).encode("ascii"), hashlib.sha256).hexdigest()

def _bc_seal(pair, direction, payload):
    return {"payload": payload, "mac": _bc_mac(pair, direction, payload)}

def _bc_unseal(pair, direction, message):
    if set(message) != {"payload", "mac"} or not isinstance(message["payload"], dict):
        raise ValueError("Invalid paired message")
    signature = message["mac"]
    if not isinstance(signature, str) or not _bc_PAIR.fullmatch(signature):
        raise ValueError("Invalid paired message")
    payload = message["payload"]
    if not hmac.compare_digest(_bc_mac(pair, direction, payload), signature):
        raise ValueError("Invalid paired message")
    return payload

def _bc_checked_entities(entities):
    if (not isinstance(entities, list) or not 1 <= len(entities) <= 24 or
            any(not isinstance(s, str) or not _bc_ENTITY.fullmatch(s) for s in entities) or
            len(set(entities)) != len(entities)):
        raise ValueError("Invalid entity selection")
    return entities

def _bc_make_command(pair, client, entities, now=None, *, selected=False):
    request = {"v": 1, "op": "selected_snapshot" if selected else "snapshot",
               "client": client, "nonce": secrets.token_hex(16),
               "at": int(time.time()) if now is None else int(now),
               "entities": [] if selected else _bc_checked_entities(entities)}
    if not isinstance(client, str) or not _bc_CLIENT.fullmatch(client):
        raise ValueError("Invalid paired companion ID")
    return request, _bc_compact({"type": "command", "target": _bc_TARGET,
                             "data": _bc_compact(_bc_seal(pair, "request", request))})


def _bc_checked_observations(values, keys):
    if not isinstance(values, dict) or set(values) != set(keys):
        raise ValueError("Incomplete snapshot")
    for key, row in values.items():
        if isinstance(row, str):
            if row not in _bc_MISSING:
                raise ValueError("Unknown observation")
            continue
        if (not isinstance(row, dict) or set(row) != {"entity_id", "state", "attributes", "last_reported", "last_updated"} or
                row["entity_id"] != key or not isinstance(row["state"], str) or len(row["state"]) > 40):
            raise ValueError("Unexpected observation")
        attrs = row["attributes"]
        if (not isinstance(attrs, dict) or set(attrs) != {"device_class"} or
                (attrs["device_class"] is not None
                 and (not isinstance(attrs["device_class"], str) or len(attrs["device_class"]) > 30))):
            raise ValueError("Unexpected device class")
        for field in ("last_reported", "last_updated"):
            if row[field] is not None and (not isinstance(row[field], str) or len(row[field]) > 40):
                raise ValueError("Invalid timestamp")
    return values


def _bc_read_response(pair, request, raw):
    if isinstance(raw, str):
        raw = _bc_unpack(raw)
    if not isinstance(raw, dict):
        raise ValueError("No paired snapshot")
    if raw.get("type") == "response":
        raw = raw.get("data")
    if not isinstance(raw, dict) or raw.get("status") != "ok" or raw.get("target") != _bc_TARGET:
        raise ValueError("No paired snapshot")
    payload = _bc_unseal(pair, "response", _bc_unpack(raw.get("data")))
    if (set(payload) != {"v", "client", "nonce", "values"} or
            type(payload["v"]) is not int or payload["v"] != 1 or
            payload["client"] != request["client"] or payload["nonce"] != request["nonce"]):
        raise ValueError("Wrong companion or stale snapshot")
    values = payload["values"]
    keys = request["entities"]
    if request["op"] == "selected_snapshot":
        if not isinstance(values, dict):
            raise ValueError("Invalid selected-device snapshot")
        keys = _bc_checked_entities(list(values))
    return _bc_checked_observations(values, keys)

def bridge_settings(get_key):
    raw = get_key("HomeSecurityBridge")
    if raw in (None, ""):
        return None
    if isinstance(raw, str) and raw.startswith("ha:"):
        raw = raw[3:]
    if not isinstance(raw, str) or len(raw) != 89:
        raise ValueError("Check the Bedtime Closeout pairing code in OpenHome.")
    client, separator, pair = raw.partition(":")
    if separator != ":" or not _bc_CLIENT.fullmatch(client) or not _bc_PAIR.fullmatch(pair):
        raise ValueError("Check the Bedtime Closeout pairing code in OpenHome.")
    return client, pair


def native_selection(get_key):
    raw = get_key("HomeSecurityBridge")
    return isinstance(raw, str) and raw.startswith("ha:")


def apply_native_selection(cfg, mapping):
    # Display only sanitized labels derived from the names the owner selected.
    # Do not carry stale scope/groups forward or expand the local selection.
    cfg["entities"] = {
        entity: {"name": label(entity.split(".", 1)[1].strip("_").replace("_", " ")[:40] or "Unnamed device"),
                 "kind": None, "max_age_seconds": None}
        for entity in mapping
    }
    cfg["groups"] = {}
    cfg["skipped"] = 0


async def bridge_snapshot(sdk, settings, entities, *, selected=False):
    client, pair = settings
    request, payload = _bc_make_command(pair, client, entities, selected=selected)
    raw = await asyncio.wait_for(sdk.exec_local_command(payload, target_id=client, timeout=8.0), timeout=9.0)
    results = _bc_read_response(pair, request, raw)
    return {key: ("forbidden" if value == "not_authorized" else value) for key, value in results.items()}


class HomeSecurityCheck(MatchingCapability):
    worker: AgentWorker = None
    capability_worker: CapabilityWorker = None

    class HomeAssistantHttpSession(requests.Session):
        """Never prepare redirects or consume their bodies, including when disabled."""

        def resolve_redirects(self, *args, **kwargs):
            return iter(())


    class StopFlag:
        """Cooperative stop flag for bounded blocking reads."""

        def __init__(self):
            self.stopped = False

        def set(self):
            self.stopped = True

        def is_set(self):
            return self.stopped

    # {{register capability}}
    def call(self, worker: AgentWorker):
        self.worker = worker
        self.capability_worker = CapabilityWorker(self.worker)
        sdk = self.capability_worker
        pending = self.run(self.worker, sdk)
        try:
            worker.session_tasks.create(pending)
        except Exception:
            pending.close()
            sdk.resume_normal_flow()
            raise

    async def run(self, worker, sdk):
        opened_at = monotonic()
        deadline = opened_at + TURN_SECONDS
        rows, earlier, last_check, confirmed = [], [], [], {}
        last_delta = ""
        focus, page, mentioned = (), [], set()
        checked_at = 0.0
        cycle = 0
        last_spoken = ""
        repair_used = False
        try:
            try:
                phrase = await asyncio.wait_for(sdk.wait_for_complete_transcription(), timeout=2.5)
            except asyncio.TimeoutError:
                phrase = ""
            demo_requested = _unpad(normalize(phrase)) in DEMO_TRIGGERS
            if demo_requested:
                phrase = "bedtime security check"
            native = False
            try:
                native = not demo_requested and sdk.get_api_keys("HomeSecurityDemo") != "true" and native_selection(sdk.get_api_keys)
                # In native mode the HA selection is authoritative, not a stale duplicated editor list.
                get_config = sdk.get_api_keys
                if native:
                    def get_native_config(name):
                        return None if name == "HomeSecurityDevices" else sdk.get_api_keys(name)

                    get_config = get_native_config
                cfg = config_from_keys(get_config, need_connection=False, demo_requested=demo_requested)
                native_pair = bridge_settings(sdk.get_api_keys) if native else None
            except (ValueError, TypeError):
                await asyncio.wait_for(sdk.speak(
                    "The Bedtime Closeout pairing code is invalid. Copy it again from Home Assistant and paste it into HomeSecurityBridge in OpenHome."
                    if native else
                    "I couldn't read the selected device list. In OpenHome, enter one Home Assistant entity ID to get started."
                ), timeout=8)
                return
            demo = cfg["demo"]
            guided = False

            async def say(words, *, cached=False, repeat=False):
                nonlocal last_spoken
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                if repeat:
                    words = last_spoken or "I haven't given a report in this check."
                    if last_spoken and not demo:
                        words = "Repeating the earlier wording, not checking again. " + words
                else:
                    if cached and not demo:
                        words = "From the last check: " + words
                    if demo:
                        words = ("Fictional demo. " if guided and not last_spoken else "Demo only. " if not guided else "") + words
                    last_spoken = words
                await asyncio.wait_for(sdk.speak(words), timeout=min(remaining, 16.0))

            mode = "bedtime" if native else "general"

            async def listen(*, hold=False):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return ""
                try:
                    wait = HOLD_INPUT_SECONDS if hold else CLOSEOUT_INPUT_SECONDS if mode == "bedtime" else INPUT_SECONDS
                    return await asyncio.wait_for(sdk.user_response(), timeout=min(remaining, wait))
                except asyncio.TimeoutError:
                    return ""

            first_native = None
            if native:
                # Refuse device actions/footage before reading any home data.
                preview_action, _, _ = initial_request(phrase, cfg)
                if preview_action not in {"exit", "handoff", "schedule", "control", "media"}:
                    for attempt in range(2):
                        try:
                            first_native = await bridge_snapshot(sdk, native_pair, [], selected=True)
                            apply_native_selection(cfg, first_native)
                            break
                        except Exception:
                            await say("I couldn't reach the paired Home Assistant. Nothing was checked."
                                      + (" Say check again to retry." if not attempt else ""))
                            if attempt:
                                return
                            retry = await listen()
                            retry_action, _ = command(retry)
                            if retry_action != "recheck" and _core(_unpad(normalize(retry))) != "try again":
                                return

            configured = [{"id": key, "name": spec["name"], "kind": spec.get("kind") or "",
                           "state": "not_checked", "uncertain": True, "priority": 5}
                          for key, spec in cfg["entities"].items()]
            number_aliases(configured)
            action, query, mode = initial_request(phrase, cfg)
            guided = mode in {"bedtime", "leaving"}
            if action == "unclear":
                await say("Say home security check for a rundown, or name a device you want me to check.")
                phrase = await listen()
                action, query, mode = initial_request(phrase, cfg)
                guided = mode in {"bedtime", "leaving"}
            if action in {"exit", "handoff", "unclear"}:
                return
            if mode == "bedtime":
                deadline = monotonic() + CLOSEOUT_TURN_SECONDS
            if action.endswith("_required") and action.removesuffix("_required") in SCOPE_GAP:
                await say(SCOPE_GAP[action.removesuffix("_required")])
                return
            if action == "schedule":
                await say("I only check on request; I didn't schedule anything.")
                return
            if action == "control":
                await say("I can report device status, but I can't change devices.")
                return
            if action == "media":
                await say("I don't check footage or whether cameras are recording. I can check camera availability.")
                return
            if not configured:
                await say("I didn't check any devices. In OpenHome settings, select one Home Assistant device, or start a new conversation and say bedtime security demo.")
                return

            initial_action, _, initial_hits = intent(phrase, configured, cfg)
            if initial_action.removeprefix("fresh:") == "ambiguous":
                await say(disambiguation(initial_hits))
                answer = await listen()
                a, _, hits = intent(answer, configured, cfg)
                ordinal = disambiguation_choice(answer, initial_hits)
                if ordinal:
                    a, hits = "match", ordinal
                    answer = display_name(ordinal[0])
                if a == "exit" or not hits or a.removeprefix("fresh:") == "ambiguous":
                    return
                phrase, initial_action, initial_hits = answer, a, hits

            async def refresh(preferred=()):
                nonlocal first_native
                if native:
                    if first_native is not None:
                        mapping, first_native = first_native, None
                        return mapping
                    try:
                        mapping = await asyncio.wait_for(
                            bridge_snapshot(sdk, native_pair, [], selected=True),
                            timeout=min(9.0, max(0.1, deadline - monotonic())),
                        )
                        apply_native_selection(cfg, mapping)
                        return mapping
                    except Exception:
                        return dict.fromkeys(cfg["entities"], "native_bridge_unavailable")
                if demo:
                    return demo_snapshot(cycle, guided=mode == "bedtime")
                try:
                    paired = bridge_settings(sdk.get_api_keys)
                    live = None if paired else connection_config(cfg, sdk.get_api_keys)
                except ValueError as err:
                    await say(str(err))
                    return None
                remaining = deadline - monotonic()
                if paired:
                    if remaining <= 0:
                        return None
                    try:
                        return await asyncio.wait_for(bridge_snapshot(sdk, paired, list(cfg["entities"])),
                                                      timeout=min(remaining, 9.0))
                    except Exception:
                        return dict.fromkeys(cfg["entities"], "bridge_unavailable")
                if remaining <= 0:
                    return None
                alarm_ids = [key for key in cfg["entities"] if key.startswith("alarm_control_panel.")]
                needs_retry = [r["id"] for r in rows if r["uncertain"]]
                ordered = list(dict.fromkeys(alarm_ids[:1] + list(preferred) + alarm_ids[1:] + needs_retry))
                stop = self.StopFlag()
                # Reuse the same result mapping on a turn timeout: preserve completed observations.
                partial = dict.fromkeys(cfg["entities"], "not_checked")
                try:
                    return await asyncio.wait_for(
                        asyncio.to_thread(read_configured_home_assistant, live, stop, ordered, partial),
                        timeout=min(remaining, CHECK_SECONDS + 1.0),
                    )
                except asyncio.TimeoutError:
                    stop.set()
                    return partial.copy()
                finally:
                    stop.set()

            clarification = []
            clarification_scope, clarification_fresh = "", False
            async def report_current(action, query, selected, cached=False, fresh=False):
                nonlocal focus, page, clarification, clarification_scope, clarification_fresh
                if action == "room_not_selected":
                    await say("I don't have a selected group for that area. Which device should I check?")
                    return
                if action in {"match", "partial_match", "scope_partial", "group"}:
                    if not selected:
                        await say("I couldn't identify a selected device with that name.")
                        return
                    focus = tuple(r["id"] for r in selected[:3])
                    page = selected[3:]
                    message = say_rows(selected, 3)
                    if len(selected) == 2 and normalize(selected[0]["name"]) == normalize(selected[1]["name"]):
                        lock = next((r for r in selected if device_kind(r) == "lock"), None)
                        contact = next((r for r in selected if supports_scope(r, "contact")), None)
                        if lock and contact:
                            message = (f'{contact["name"]} position {contact["condition"]}. '
                                       f'{lock["name"]} lock {lock["condition"]}.')
                    if action == "partial_match":
                        message += " I couldn't identify the other device you mentioned."
                    if action == "scope_partial":
                        message += " " + " ".join(SCOPE_GAP[k] for k in query.split(",") if k in SCOPE_GAP)
                elif action == "ambiguous":
                    clarification = selected[:3]
                    clarification_scope = answer_scope(query)
                    clarification_fresh = fresh
                    await say(disambiguation(clarification))
                    return
                elif action == "full":
                    focus = ()
                    page = rows[3:]
                    message = say_rows(rows, 3)
                elif action == "filter" or action in VOICE_FILTERS:
                    focus = ()
                    message, matches = format_selection(query if action == "filter" else action, rows, 3)
                    page = matches[3:]
                    if len(matches) == 1:
                        focus = (matches[0]["id"],)
                else:
                    focus = ()
                    issues = [r for r in rows if r["priority"] < 9]
                    if issues and (len(issues) == 1 or issues[0]["state"] == "triggered"):
                        focus = (issues[0]["id"],)
                    page = issues[3:]
                    if mode != "bedtime":
                        mentioned.update(r["id"] for r in issues[:3])
                    message = format_report(rows, mode)
                    if mode == "bedtime":
                        message, ordered = closeout_report(rows, skipped=cfg["skipped"])
                        voiced = announced_closeout(ordered)
                        mentioned.update(voiced)
                        page = [r for r in ordered if r["id"] not in voiced]
                        focus = tuple(r["id"] for r in ordered if r["id"] in voiced)
                    if cfg["skipped"] and mode != "bedtime":
                        message += f" {cfg['skipped']} configured items use unsupported device types and were skipped."
                if action not in {"summary", "mode"}:
                    already_named = {r["id"] for r in selected} if action in {"match", "partial_match", "scope_partial", "group"} else set()
                    alarm = next((r for r in rows if r["state"] == "triggered" and r["id"] not in already_named), None)
                    if alarm and alarm["condition"] not in message:
                        message = f"{display_name(alarm)} {alarm['condition']}. " + message
                await say(message, cached=cached)

            mapping = await refresh([r["id"] for r in initial_hits])
            if mapping is None:
                return
            rows = last_check = assess(cfg, mapping, mode)
            checked_at = monotonic()
            confirmed.update({r["id"]: r for r in rows if not r["uncertain"]})
            action, query, selected = intent(phrase, rows, cfg)
            action = action.removeprefix("fresh:")
            await report_current(action if action not in {"recheck", "changes"} else "summary", query, selected)

            hold_next, hold_used = False, False
            for _ in range(12):
                phrase = await listen(hold=hold_next)
                hold_next = False
                if not normalize(phrase):
                    return
                # Reassess cached rows using current time, so opted-in freshness can expire mid-turn.
                rows = assess(cfg, mapping, mode)
                action, query, selected = intent(phrase, rows, cfg, focus)
                was_clarifying = bool(clarification)
                chosen_ids = set()
                if clarification:
                    choice = disambiguation_choice(phrase, clarification)
                    if not choice and action.removeprefix("fresh:") == "match" and len(selected) == 1:
                        choice = [row for row in selected if row["id"] in {item["id"] for item in clarification}]
                    if choice:
                        ids = {r["id"] for r in choice}
                        selected = [r for r in rows if r["id"] in ids]
                        action = ("match" if all(supports_scope(r, clarification_scope) for r in selected)
                                  else clarification_scope + "_required")
                        if action == "match" and clarification_fresh:
                            action = "fresh:match"
                            chosen_ids = ids
                    clarification, clarification_scope, clarification_fresh = [], "", False
                fresh = action.startswith("fresh:")
                action = action.removeprefix("fresh:")
                if action == "exit":
                    return
                if action == "voice_ambiguity":
                    # The transcript may genuinely be negative. Never turn it into a check.
                    if mode != "bedtime" or was_clarifying or repair_used:
                        return
                    repair_used = True
                    await say("If you want a fresh reading, say check again.")
                    continue
                if action == "handoff":
                    await say("I'll hand you back to OpenHome.")
                    return
                if action in {"unclear", "which_device"}:
                    if repair_used:
                        await say("I'll end the security check here.")
                        return
                    repair_used = True
                    if action == "which_device":
                        await say("Which device do you mean?")
                    elif focus:
                        await say("Did you mean one of those devices, or should I check everything again?")
                    else:
                        await say("I didn't catch that. Name a device or say check again.")
                    continue
                repair_used = False
                if action == "hold":
                    # Explicit pause opts into one larger listening window, not
                    # an indefinitely open microphone or saved home-state history.
                    if not hold_used:
                        deadline = min(max(deadline, monotonic() + HOLD_INPUT_SECONDS + 8),
                                       opened_at + CLOSEOUT_HARD_LIMIT_SECONDS)
                        hold_next, hold_used = True, True
                        await say("Sure. Say check again when you're back. If this check ends, start a new one.")
                    else:
                        await say("If this check ends while you're away, say bedtime security check to start fresh.")
                    continue
                if action == "returned":
                    await say("Ready. Say check again when you want a fresh reading.")
                    continue
                if action.endswith("_required") and action.removesuffix("_required") in SCOPE_GAP:
                    await say(SCOPE_GAP[action.removesuffix("_required")])
                    continue
                if action == "schedule":
                    await say("I only check on request; I didn't schedule anything.")
                    continue
                if action == "control":
                    await say("I can report device status, but I can't change devices.")
                    continue
                if action == "media":
                    await say("I don't check footage or whether cameras are recording. I can check camera availability.")
                    continue
                if action == "repeat":
                    await say("", repeat=True)
                    continue
                if action == "ambiguous":
                    await report_current(action, query, selected, fresh=fresh)
                    continue
                if action == "remaining" and page and turn_core(phrase) in {"which one", "which ones"}:
                    action = "next"
                if action == "changes":
                    focus = ()
                    await say(last_delta or "There is no earlier check in this conversation. Say check again to compare.",
                              cached=bool(last_delta))
                    continue
                if action == "previous_issues":
                    focus = ()
                    old_issues = [r for r in earlier if r["priority"] < 9]
                    await say("Before this check: " + say_rows(old_issues, 3) if old_issues
                              else "I haven't recorded any issues from an earlier check in this conversation.")
                    continue
                if action == "next":
                    current_by_id = {r["id"]: r for r in rows}
                    next_rows = [current_by_id[r["id"]] for r in page[:3] if r["id"] in current_by_id]
                    page_text = say_rows(next_rows, 3) if next_rows else "That's the end of this report."
                    if len(page) > 3:
                        page_text += f" {len(page) - 3} more to report. Say next for more."
                    await say(page_text, cached=bool(next_rows))
                    if next_rows:
                        focus = tuple(r["id"] for r in next_rows)
                    page = page[3:]
                    continue
                if action in {"remaining", "first_issue", "coverage", "gaps", "coverage_one", "coverage_partial"}:
                    focus = ()
                    if (mode == "bedtime" and action == "remaining" and
                            (cfg["skipped"] or any(r["uncertain"] for r in rows))):
                        result, ordered = closeout_report(rows, skipped=cfg["skipped"])
                        voiced = announced_closeout(ordered)
                        focus = tuple(r["id"] for r in ordered if r["id"] in voiced)
                        page = [r for r in ordered if r["id"] not in voiced]
                        mentioned.update(voiced)
                    elif action in {"remaining", "first_issue"}:
                        residual = [r for r in rows if r["priority"] < 9]
                        if mode == "bedtime" and action == "first_issue":
                            urgent = [r for r in residual if not r["uncertain"] or
                                      (r["kind"] == "alarm" and r["priority"] == 1)]
                            if urgent:
                                selected_first = min(urgent, key=lambda row: row["priority"])
                                residual = [selected_first] + [r for r in residual if r is not selected_first]
                        if residual:
                            limit = 1 if action == "first_issue" else 3
                            result = say_rows(residual, limit)
                            page = residual[limit:]
                            focus = tuple(r["id"] for r in residual[:limit])
                            mentioned.update(r["id"] for r in residual[:limit])
                            if mode == "bedtime" and action == "first_issue":
                                gaps = sum(r["uncertain"] for r in residual[1:])
                                if gaps:
                                    result += f" I couldn't verify {gaps} other selected {'device' if gaps == 1 else 'devices'}. Say which checks failed."
                                if cfg["skipped"]:
                                    result += f" {cfg['skipped']} selected checks weren't covered."
                        else:
                            result, _ = closeout_report(rows, skipped=cfg["skipped"])
                            page = []
                    elif action == "coverage":
                        listed = [display_name(x) for x in rows[:4]]
                        result = "This check covers " + ", ".join(listed) + "."
                        if len(rows) > 4:
                            result += f" And {len(rows)-4} more selected devices. Ask for the full report."
                        note = coverage_notice(rows)
                        if note:
                            result += " " + note
                    elif action == "gaps":
                        bad = [r for r in rows if r["uncertain"]]
                        page = bad[3:]
                        focus = tuple(r["id"] for r in bad[:3])
                        result = say_rows(bad, 3) if bad else "No selected device was marked unavailable on the last check."
                        if page:
                            result += " Say next for more unverified devices."
                    else:
                        focus = tuple(r["id"] for r in selected[:3])
                        result = (say_rows(selected, 3) if selected else
                                  "I didn't verify that device. It isn't one I can identify in your selected checks.")
                        if action == "coverage_partial":
                            result += " I couldn't verify the other device you mentioned."
                    await say(result, cached=True)
                    continue
                if action in {"detail", "more_issues"}:
                    focus = ()
                    issues = [r for r in rows if r["priority"] < 9 and r["id"] not in mentioned]
                    if issues:
                        mentioned.update(r["id"] for r in issues[:3])
                        page = issues[3:]
                        focus = tuple(r["id"] for r in issues[:3])
                    note = coverage_notice(rows)
                    await say(say_rows(issues, 3) if issues else
                              "No other issues were reported for the selected devices." + (" " + note if note else ""),
                              cached=True)
                    continue
                scoped_mode = contextual(query) if action in {"summary", "mode"} else "general"
                if action == "mode" or scoped_mode != "general" or fresh or action == "recheck":
                    old_mode = mode
                    if scoped_mode != "general":
                        mode = scoped_mode
                        guided = mode in {"bedtime", "leaving"}
                    if action == "recheck" and demo and normalize(phrase).startswith(("i closed", "i locked", "i shut", "i fixed", "i just ", "i ve ", "i have ")):
                        await say("This is a scripted demo. Say check again to see its next step.")
                        continue
                    if action == "recheck":
                        cycle += 1
                    before = last_check
                    next_mapping = await refresh([r["id"] for r in selected] or focus)
                    if next_mapping is None:
                        return
                    earlier, mapping = before, next_mapping
                    rows = last_check = assess(cfg, mapping, mode)
                    checked_at = monotonic()
                    removed = {r["id"] for r in earlier} - set(mapping) if native else set()
                    added = set(mapping) - {r["id"] for r in earlier} if native else set()
                    selection_note = "Your Home Assistant selection changed. " if removed or added else ""
                    if removed:
                        earlier = [r for r in earlier if r["id"] not in removed]
                        focus, page, mentioned = (), [], set()
                        last_spoken = ""
                        for entity in removed:
                            confirmed.pop(entity, None)
                    last_delta = selection_note + compare(earlier, last_check, confirmed) if old_mode == mode else ""
                    if action == "recheck":
                        if mode == "bedtime":
                            message, ordered = closeout_report(rows, earlier, cfg["skipped"])
                            await say(selection_note + message)
                            voiced = announced_closeout(ordered)
                            focus = tuple(r["id"] for r in ordered if r["id"] in voiced)
                            mentioned = voiced
                            page = [r for r in ordered if r["id"] not in voiced]
                        else:
                            await say(last_delta)
                            focus, page = (), []
                            mentioned = {r["id"] for r in rows if r["state"] == "triggered"}
                    else:
                        a, q, hits = (("match", query, [r for r in rows if r["id"] in chosen_ids])
                                      if chosen_ids else intent(phrase, rows, cfg, focus))
                        await report_current(a.removeprefix("fresh:"), q, hits)
                    confirmed.update({r["id"]: r for r in rows if not r["uncertain"]})
                    continue
                await report_current(action, query, selected, cached=bool(checked_at))
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            pass
        except Exception:
            worker.editor_logging_handler.error("Home Security Check: unexpected Ability failure.")
            try:
                await asyncio.wait_for(sdk.speak("I couldn't complete the security check. No devices were changed."), timeout=6)
            except Exception:
                pass
        finally:
            sdk.resume_normal_flow()
