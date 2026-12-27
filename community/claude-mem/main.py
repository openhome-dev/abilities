import asyncio
import http.client
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from src.agent.capability import MatchingCapability
from src.agent.capability_worker import CapabilityWorker
from src.main import AgentWorker

TAG = "[ClaudeMem]"

KEY_ENABLED = "claude_mem_enabled"
KEY_WORKER_URL = "claude_mem_worker_url"
KEY_PROJECT = "claude_mem_project"
KEY_TOKEN = "claude_mem_token"
KEY_ALLOW_SAVE = "claude_mem_allow_save"
KEY_ALLOW_REMOTE = "claude_mem_allow_remote"

DEFAULT_WORKER_URL = "http://127.0.0.1:37777"
USER_AGENT = "claude-mem-openhome-abilities/0.1.0"
MAX_RESPONSE_BYTES = 1048576
REQUEST_TIMEOUT = 10.0
MAX_SCAN_CHARS = 524288
MAX_SCRUB_PASSES = 8
SEMANTIC_MIN_CHARS = 20
MAX_SPOKEN_WORDS = 45

LOCAL_MCP_CMD = ("npx", "-y", "claude-mem@17.18.1", "mcp")
HOSTED_MCP_URL = "https://cmem.ai/api/mcp"
HOSTED_OAUTH_REGISTER_URL = "https://cmem.ai/oauth/register"

CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
USER_PROMPT_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?User\s+Prompt\s+#\d+\b",
    re.IGNORECASE,
)
TABLE_OBS_RE = re.compile(r"^\s*\|\s*#(\d+)\s*\|")
HEADING_OBS_RE = re.compile(
    r"^\s*(?:#{1,6}\s*(?:Observation\s+)?|\*\*|-\s*\*\*)?#(\d+)"
    r"\b(?!\s*Prompt)",
    re.IGNORECASE,
)

EXIT_RE = re.compile(
    r"^\s*(stop|cancel|never ?mind|nothing|no|exit|quit|done)\b[\s.!]*$",
    re.IGNORECASE,
)
REMEMBER_RE = re.compile(
    r"\b(remember|save|note|keep in mind)\b(\s+(that|this))?(?P<arg>.*)$",
    re.IGNORECASE,
)
ASK_RE = re.compile(
    r"\b(what\s+do\s+you\s+(remember|recall|know)|search\s+memory|"
    r"recall|look\s+up)\b(\s+(about|for|on))?(?P<arg>.*)$",
    re.IGNORECASE,
)
STATUS_RE = re.compile(
    r"\b(claude[\s-]*mem|memory)\s+(status|health|check)\b",
    re.IGNORECASE,
)

SECRET_PATTERNS = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
            r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
            re.IGNORECASE,
        ),
        "[REDACTED PRIVATE KEY]",
    ),
    (
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE),
        "Bearer [REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b", re.IGNORECASE), "[REDACTED]"),
    (
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b", re.IGNORECASE),
        "[REDACTED]",
    ),
    (
        re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b", re.IGNORECASE),
        "[REDACTED]",
    ),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (
        re.compile(r"\bxox[bpas]-[0-9A-Za-z-]{10,}\b", re.IGNORECASE),
        "[REDACTED]",
    ),
)

SENSITIVE_KEY_RE = re.compile(
    r"(?:authorization|api[_-]?key|token|secret|pass(?:word|wd)?|"
    r"private[_-]?key|bearer|cookie|credential)",
    re.IGNORECASE,
)


def _truthy(value):
    if not isinstance(value, str):
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def validate_project(project):
    if not isinstance(project, str) or CTRL_RE.search(project):
        return None
    cleaned = project.strip()
    if not cleaned or len(cleaned) > 128:
        return None
    return cleaned


def is_loopback_host(hostname):
    if not hostname:
        return False
    host = hostname.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.split("%", 1)[0].rstrip(".")
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def validate_worker_url(raw_url, allow_remote=False, has_token=False):
    if (
        not isinstance(raw_url, str)
        or not raw_url.strip()
        or CTRL_RE.search(raw_url)
    ):
        return None, "invalid_worker_url"
    try:
        parsed = urllib.parse.urlsplit(raw_url.strip())
    except ValueError:
        return None, "invalid_worker_url"

    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.netloc
        or not parsed.hostname
    ):
        return None, "invalid_worker_url"

    if not is_loopback_host(parsed.hostname):
        if not allow_remote:
            return None, "remote_worker_disallowed"
        if scheme != "https" and (has_token or allow_remote):
            return None, "remote_https_required"

    base = urllib.parse.urlunsplit(
        (scheme, parsed.netloc, parsed.path.rstrip("/"), "", "")
    )
    return base, None


def _is_private_opener(text, idx):
    if text[idx:idx + 8].lower() != "<private":
        return False
    if idx + 8 >= len(text):
        return True
    nxt = text[idx + 8]
    return nxt in {">", "/"} or nxt.isspace()


def _is_private_closer(text, idx):
    if text[idx:idx + 9].lower() != "</private":
        return False
    if idx + 9 >= len(text):
        return True
    nxt = text[idx + 9]
    return nxt == ">" or nxt.isspace()


def _find_tag_end(text, start):
    n = len(text)
    quote = None
    i = start
    last_non_space = ""
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in {"'", '"'}:
            quote = ch
        elif ch == ">":
            return i, last_non_space == "/"
        elif not ch.isspace():
            last_non_space = ch
        i += 1
    return None, False


def _single_pass_private_strip(text):
    n = len(text)
    out = []
    frames = []
    i = 0
    modified = False
    while i < n:
        if text[i] == "<":
            if _is_private_opener(text, i):
                end, self_closing = _find_tag_end(text, i + 8)
                modified = True
                if end is None:
                    return "".join(out), True
                if not self_closing:
                    frames.append(False)
                i = end + 1
                continue
            if _is_private_closer(text, i):
                end, _ = _find_tag_end(text, i + 9)
                modified = True
                if end is None:
                    if frames:
                        return "".join(out), True
                    i = n
                    continue
                if frames:
                    frames.pop()
                i = end + 1
                continue
        if not frames:
            out.append(text[i])
        i += 1
    return "".join(out), modified


def scrub_private_tags(
    text,
    max_scan_chars=MAX_SCAN_CHARS,
    max_passes=MAX_SCRUB_PASSES,
):
    if not text:
        return {"text": "", "truncated": False, "pass_exhausted": False}
    if max_scan_chars <= 0 or len(text) > max_scan_chars:
        return {"text": "", "truncated": True, "pass_exhausted": False}
    if max_passes <= 0:
        return {"text": "", "truncated": False, "pass_exhausted": True}

    current = text
    for _ in range(max_passes):
        stripped, modified = _single_pass_private_strip(current)
        current = stripped
        if not modified or not current:
            return {
                "text": current,
                "truncated": False,
                "pass_exhausted": False,
            }

    _, still_modified = _single_pass_private_strip(current)
    if still_modified:
        return {"text": "", "truncated": False, "pass_exhausted": True}
    return {"text": current, "truncated": False, "pass_exhausted": False}


def redact_secrets(text):
    if not text:
        return ""
    cleaned = text
    for pattern, replacement in SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _scrub_and_redact(text, max_scan_chars=MAX_SCAN_CHARS, max_passes=8):
    res = scrub_private_tags(
        text or "",
        max_scan_chars=max_scan_chars,
        max_passes=max_passes,
    )
    if res["truncated"] or res["pass_exhausted"]:
        return "", res
    return redact_secrets(res["text"]), res


def redact_metadata(metadata, max_scan_chars=MAX_SCAN_CHARS, max_passes=8):
    if metadata is None:
        return {}, False
    if not isinstance(metadata, dict):
        return {}, True
    out = {}
    for raw_k, val in metadata.items():
        key_str = str(raw_k)
        clean_k, kres = _scrub_and_redact(key_str, max_scan_chars, max_passes)
        if kres["truncated"] or kres["pass_exhausted"]:
            return {}, True
        if (
            SENSITIVE_KEY_RE.search(key_str)
            or SENSITIVE_KEY_RE.search(clean_k)
        ):
            out[clean_k or "[REDACTED_KEY]"] = "[REDACTED]"
            continue
        cval, aborted = _sanitize_value(val, max_scan_chars, max_passes)
        if aborted:
            return {}, True
        out[clean_k] = cval
    return out, False


def _sanitize_value(val, max_scan_chars, max_passes):
    if isinstance(val, str):
        cleaned, res = _scrub_and_redact(val, max_scan_chars, max_passes)
        return cleaned, bool(res["truncated"] or res["pass_exhausted"])
    if isinstance(val, dict):
        return redact_metadata(val, max_scan_chars, max_passes)
    if isinstance(val, (list, tuple)):
        items = []
        for elem in val:
            cleaned, aborted = _sanitize_value(
                elem, max_scan_chars, max_passes
            )
            if aborted:
                return [], True
            items.append(cleaned)
        return items, False
    return val, False


def filter_project_rows(rows, expected_project):
    filtered = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("project") != expected_project:
            continue
        filtered.append(dict(row))
    return filtered


def extract_observation_ids(text):
    ids = []
    seen = set()
    for line in (text or "").splitlines():
        if USER_PROMPT_RE.match(line):
            continue
        match = TABLE_OBS_RE.match(line) or HEADING_OBS_RE.match(line)
        if not match:
            continue
        oid = int(match.group(1))
        if oid > 0 and oid not in seen:
            seen.add(oid)
            ids.append(oid)
    return ids


def _build_opener():
    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                f"Redirects disabled ({code})",
                headers,
                fp,
            )

    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )


def _decode_response(resp):
    status = getattr(resp, "status", 200)
    hdrs = getattr(resp, "headers", None)
    raw_cl = hdrs.get("Content-Length") if hdrs else None
    declared = None
    if raw_cl is not None:
        try:
            declared = int(str(raw_cl).strip())
        except ValueError:
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": "invalid_content_length",
            }
        if declared < 0 or declared > MAX_RESPONSE_BYTES:
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": "response_too_large",
            }

    raw = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        return {
            "ok": False,
            "offline": False,
            "status": status,
            "error": "response_too_large",
        }
    if declared is not None and len(raw) != declared:
        return {
            "ok": False,
            "offline": False,
            "status": status,
            "error": "truncated_response",
        }
    if not raw:
        return {"ok": True, "offline": False, "status": status, "data": {}}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError,
            ValueError):
        return {
            "ok": False,
            "offline": False,
            "status": status,
            "error": "invalid_json",
        }
    return {"ok": True, "offline": False, "status": status, "data": parsed}


def read_settings(capability_worker):
    def get_key(name):
        try:
            val = capability_worker.get_api_keys(name)
            return val if isinstance(val, str) else ""
        except Exception:
            return ""

    return {
        "enabled": _truthy(get_key(KEY_ENABLED)),
        "worker_url": get_key(KEY_WORKER_URL).strip() or DEFAULT_WORKER_URL,
        "project": get_key(KEY_PROJECT),
        "token": get_key(KEY_TOKEN),
        "allow_save": _truthy(get_key(KEY_ALLOW_SAVE)),
        "allow_remote": _truthy(get_key(KEY_ALLOW_REMOTE)),
    }


def _revalidate_target(settings_fn, include_auth):
    cfg = settings_fn()
    if not cfg.get("enabled"):
        return None, {}, None, "disabled"

    raw_token = cfg.get("token") or ""
    if not isinstance(raw_token, str) or CTRL_RE.search(raw_token):
        return None, {}, None, "invalid_token"
    token = raw_token.strip()

    base_url, url_err = validate_worker_url(
        cfg.get("worker_url"),
        allow_remote=bool(cfg.get("allow_remote")),
        has_token=bool(token),
    )
    if url_err or not base_url:
        return None, {}, None, url_err or "invalid_worker_url"

    project = validate_project(cfg.get("project"))
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if include_auth and token:
        headers["X-Claude-Mem-Token"] = token
        headers["Authorization"] = f"Bearer {token}"
    return base_url, headers, project, None


def request_worker(
    settings_fn,
    method,
    path_and_query,
    body=None,
    include_auth=True,
    require_project=True,
    caller_project=None,
):
    base_url, headers, project, err = _revalidate_target(
        settings_fn, include_auth=include_auth
    )
    if err:
        return {"ok": False, "offline": False, "error": err}
    if require_project:
        if not project:
            return {"ok": False, "offline": False, "error": "invalid_project"}
        if caller_project is not None and caller_project.strip() != project:
            return {
                "ok": False,
                "offline": False,
                "error": "project_mismatch",
            }

    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(
        f"{base_url}{path_and_query}",
        data=payload,
        headers=headers,
        method=method,
    )
    opener = _build_opener()
    try:
        with getattr(opener, "open")(req, timeout=REQUEST_TIMEOUT) as resp:
            res = _decode_response(resp)
            res["project"] = project
            return res
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            return {
                "ok": False,
                "offline": False,
                "status": exc.code,
                "error": "redirect_blocked",
            }
        return {
            "ok": False,
            "offline": False,
            "status": exc.code,
            "error": f"http_{exc.code}",
        }
    except http.client.IncompleteRead:
        return {"ok": False, "offline": False, "error": "truncated_response"}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"ok": False, "offline": True, "error": "worker_offline"}


def worker_health(settings_fn):
    res = request_worker(
        settings_fn,
        "GET",
        "/api/health",
        include_auth=False,
        require_project=False,
    )
    if not res["ok"]:
        return res
    data = res["data"] if isinstance(res["data"], dict) else {}
    return {
        "ok": True,
        "offline": False,
        "status": res["status"],
        "health": data,
    }


def worker_search(
    settings_fn,
    query,
    limit=10,
    obs_type=None,
    result_type=None,
    caller_project=None,
):
    cfg = settings_fn()
    project = validate_project(cfg.get("project"))
    if not cfg.get("enabled"):
        return {
            "ok": False,
            "offline": False,
            "error": "disabled",
            "observations": [],
        }
    if not project:
        return {
            "ok": False,
            "offline": False,
            "error": "invalid_project",
            "observations": [],
        }
    if caller_project is not None and caller_project.strip() != project:
        return {
            "ok": False,
            "offline": False,
            "error": "project_mismatch",
            "observations": [],
        }
    trimmed = (query or "").strip()
    if not trimmed:
        return {
            "ok": True,
            "offline": False,
            "empty": True,
            "observations": [],
        }

    params = {
        "format": "json",
        "query": trimmed,
        "project": project,
        "limit": str(max(1, min(limit, 50))),
    }
    if obs_type and str(obs_type).strip():
        params["obs_type"] = str(obs_type).strip()
    if result_type and str(result_type).strip():
        params["type"] = str(result_type).strip()

    qs = urllib.parse.urlencode(params)
    res = request_worker(
        settings_fn,
        "GET",
        f"/api/search?{qs}",
        caller_project=caller_project,
    )
    if not res["ok"]:
        return {**res, "observations": []}
    payload = res["data"]
    if isinstance(payload, dict) and payload.get("isError") is True:
        return {
            "ok": False,
            "offline": False,
            "is_error": True,
            "observations": [],
        }
    raw_rows = []
    if isinstance(payload, list):
        raw_rows = payload
    elif isinstance(payload, dict):
        cand = (
            payload.get("observations")
            or payload.get("results")
            or payload.get("items")
        )
        if isinstance(cand, list):
            raw_rows = cand
    return {
        "ok": True,
        "offline": False,
        "project": project,
        "observations": filter_project_rows(raw_rows, project),
    }


def worker_semantic_context(settings_fn, query, limit=10, caller_project=None):
    cfg = settings_fn()
    project = validate_project(cfg.get("project"))
    if not cfg.get("enabled"):
        return {
            "ok": False,
            "offline": False,
            "error": "disabled",
            "context": "",
            "count": 0,
            "observations": [],
            "observation_ids": [],
        }
    if not project:
        return {
            "ok": False,
            "offline": False,
            "error": "invalid_project",
            "context": "",
            "count": 0,
            "observations": [],
            "observation_ids": [],
        }
    if caller_project is not None and caller_project.strip() != project:
        return {
            "ok": False,
            "offline": False,
            "error": "project_mismatch",
            "context": "",
            "count": 0,
            "observations": [],
            "observation_ids": [],
        }

    trimmed = (query or "").strip()
    if not trimmed:
        return {
            "ok": True,
            "offline": False,
            "empty": True,
            "context": "",
            "count": 0,
            "observations": [],
            "observation_ids": [],
        }
    if len(trimmed) < SEMANTIC_MIN_CHARS:
        fb = worker_search(
            settings_fn, trimmed, limit=limit, caller_project=caller_project
        )
        return {
            **fb,
            "fallback": "search",
            "context": "",
            "count": len(fb.get("observations", [])),
            "observation_ids": [
                r["id"]
                for r in fb.get("observations", [])
                if isinstance(r.get("id"), int)
            ],
        }

    res = request_worker(
        settings_fn,
        "POST",
        "/api/context/semantic",
        body={
            "q": trimmed,
            "project": project,
            "limit": max(1, min(limit, 50)),
        },
        caller_project=caller_project,
    )
    if not res["ok"]:
        fb = worker_search(
            settings_fn, trimmed, limit=limit, caller_project=caller_project
        )
        return {
            **fb,
            "fallback": "search",
            "semantic_error": res.get("error"),
            "context": "",
            "count": len(fb.get("observations", [])),
            "observation_ids": [
                r["id"]
                for r in fb.get("observations", [])
                if isinstance(r.get("id"), int)
            ],
        }

    payload = res["data"]
    if not isinstance(payload, dict) or payload.get("isError") is True:
        fb = worker_search(
            settings_fn, trimmed, limit=limit, caller_project=caller_project
        )
        return {
            **fb,
            "fallback": "search",
            "context": "",
            "count": len(fb.get("observations", [])),
            "observation_ids": [],
        }

    context_text = str(payload.get("context") or "")
    raw_count = payload.get("count")
    count = (
        raw_count
        if isinstance(raw_count, int) and not isinstance(raw_count, bool)
        else 0
    )
    raw_obs = payload.get("observations")
    rows = (
        filter_project_rows(raw_obs, project)
        if isinstance(raw_obs, list)
        else []
    )
    ids = extract_observation_ids(context_text)
    for row in rows:
        rid = row.get("id")
        if isinstance(rid, int) and rid > 0 and rid not in ids:
            ids.append(rid)
    return {
        "ok": True,
        "offline": False,
        "project": project,
        "context": context_text,
        "count": count,
        "observations": rows,
        "observation_ids": ids,
    }


def worker_timeline(
    settings_fn,
    anchor=None,
    query=None,
    depth_before=3,
    depth_after=3,
    caller_project=None,
):
    cfg = settings_fn()
    project = validate_project(cfg.get("project"))
    if not cfg.get("enabled"):
        return {
            "ok": False,
            "offline": False,
            "error": "disabled",
            "observations": [],
            "observation_ids": [],
        }
    if not project:
        return {
            "ok": False,
            "offline": False,
            "error": "invalid_project",
            "observations": [],
            "observation_ids": [],
        }

    has_anchor = (
        anchor is not None and not isinstance(anchor, bool) and anchor > 0
    )
    trimmed_q = (query or "").strip() if query is not None else ""
    if has_anchor == bool(trimmed_q):
        return {
            "ok": False,
            "offline": False,
            "error": "anchor_xor_query_required",
            "observations": [],
            "observation_ids": [],
        }

    params = {
        "project": project,
        "depth_before": str(max(0, min(depth_before, 20))),
        "depth_after": str(max(0, min(depth_after, 20))),
    }
    if has_anchor:
        params["anchor"] = str(anchor)
    else:
        params["query"] = trimmed_q

    qs = urllib.parse.urlencode(params)
    res = request_worker(
        settings_fn,
        "GET",
        f"/api/timeline?{qs}",
        caller_project=caller_project,
    )
    if not res["ok"]:
        return {**res, "observations": [], "observation_ids": []}

    payload = res["data"]
    if isinstance(payload, dict) and payload.get("isError") is True:
        return {
            "ok": False,
            "offline": False,
            "is_error": True,
            "error": "timeline_error",
            "observations": [],
            "observation_ids": [],
        }

    rows = []
    obs_ids = []
    if isinstance(payload, dict):
        raw_obs = payload.get("observations") or payload.get("items")
        if isinstance(raw_obs, list):
            rows = filter_project_rows(raw_obs, project)
            for r in rows:
                rid = r.get("id")
                if isinstance(rid, int) and rid > 0 and rid not in obs_ids:
                    obs_ids.append(rid)
        for item in payload.get("content") or []:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                for oid in extract_observation_ids(item["text"]):
                    if oid not in obs_ids:
                        obs_ids.append(oid)
        if isinstance(payload.get("text"), str):
            for oid in extract_observation_ids(payload["text"]):
                if oid not in obs_ids:
                    obs_ids.append(oid)
    elif isinstance(payload, str):
        obs_ids = extract_observation_ids(payload)

    return {
        "ok": True,
        "offline": False,
        "project": project,
        "observations": rows,
        "observation_ids": obs_ids,
    }


def worker_observations_batch(settings_fn, ids, caller_project=None):
    cfg = settings_fn()
    project = validate_project(cfg.get("project"))
    if not cfg.get("enabled"):
        return {
            "ok": False,
            "offline": False,
            "error": "disabled",
            "observations": [],
        }
    if not project:
        return {
            "ok": False,
            "offline": False,
            "error": "invalid_project",
            "observations": [],
        }
    clean_ids = [
        i for i in (ids or [])
        if isinstance(i, int) and not isinstance(i, bool) and i > 0
    ]
    if not clean_ids:
        return {
            "ok": True,
            "offline": False,
            "empty": True,
            "observations": [],
        }

    res = request_worker(
        settings_fn,
        "POST",
        "/api/observations/batch",
        body={
            "ids": clean_ids,
            "project": project,
            "countAccess": False,
        },
        caller_project=caller_project,
    )
    if not res["ok"]:
        return {**res, "observations": []}
    payload = res["data"]
    if isinstance(payload, dict) and payload.get("isError") is True:
        return {
            "ok": False,
            "offline": False,
            "is_error": True,
            "observations": [],
        }
    raw_rows = []
    if isinstance(payload, list):
        raw_rows = payload
    elif isinstance(payload, dict):
        cand = (
            payload.get("observations")
            or payload.get("items")
            or payload.get("results")
        )
        if isinstance(cand, list):
            raw_rows = cand
    return {
        "ok": True,
        "offline": False,
        "project": project,
        "observations": filter_project_rows(raw_rows, project),
    }


def worker_save_memory(
    settings_fn,
    text,
    title="",
    obs_type="discovery",
    metadata=None,
    caller_project=None,
    max_scan_chars=MAX_SCAN_CHARS,
    max_passes=MAX_SCRUB_PASSES,
):
    cfg = settings_fn()
    if not cfg.get("enabled"):
        return {
            "ok": False,
            "saved": False,
            "offline": False,
            "error": "disabled",
        }
    if not cfg.get("allow_save"):
        return {
            "ok": False,
            "saved": False,
            "offline": False,
            "error": "save_disabled",
        }
    project = validate_project(cfg.get("project"))
    if not project:
        return {
            "ok": False,
            "saved": False,
            "offline": False,
            "error": "invalid_project",
        }
    if caller_project is not None and caller_project.strip() != project:
        return {
            "ok": False,
            "saved": False,
            "offline": False,
            "error": "project_mismatch",
        }

    clean_text, tres = _scrub_and_redact(
        text or "", max_scan_chars, max_passes
    )
    if tres["truncated"] or tres["pass_exhausted"]:
        return {
            "ok": False,
            "saved": False,
            "offline": False,
            "truncated": tres["truncated"],
            "pass_exhausted": tres["pass_exhausted"],
            "error": "private_scan_refused",
        }
    if not clean_text.strip():
        return {
            "ok": False,
            "saved": False,
            "offline": False,
            "error": "empty_after_redaction",
        }

    clean_title, title_res = _scrub_and_redact(
        title or "", max_scan_chars, max_passes
    )
    clean_meta, meta_aborted = redact_metadata(
        metadata, max_scan_chars, max_passes
    )
    if title_res["truncated"] or title_res["pass_exhausted"] or meta_aborted:
        return {
            "ok": False,
            "saved": False,
            "offline": False,
            "truncated": bool(title_res["truncated"] or meta_aborted),
            "pass_exhausted": bool(title_res["pass_exhausted"]),
            "error": "private_scan_refused",
        }

    body = {
        "text": clean_text.strip(),
        "title": clean_title.strip(),
        "type": (obs_type or "discovery").strip() or "discovery",
        "project": project,
    }
    if clean_meta:
        body["metadata"] = clean_meta

    res = request_worker(
        settings_fn,
        "POST",
        "/api/memory/save",
        body=body,
        caller_project=caller_project,
    )
    if not res["ok"]:
        return {**res, "saved": False}

    payload = res["data"]
    refused = isinstance(payload, dict) and (
        payload.get("success") is False
        or payload.get("saved") is False
        or payload.get("ok") is False
        or payload.get("isError") is True
    )
    if refused:
        return {
            "ok": False,
            "saved": False,
            "offline": False,
            "status": res["status"],
            "error": str(payload.get("error") or "save_refused"),
        }
    return {
        "ok": True,
        "saved": True,
        "offline": False,
        "status": res["status"],
        "project": project,
        "response": dict(payload) if isinstance(payload, dict) else {},
    }


def build_mcp_preset(transport="stdio", project=None):
    if transport == "http":
        return {
            "mcpServers": {
                "claude-mem": {
                    "type": "http",
                    "url": HOSTED_MCP_URL,
                    "oauth": {
                        "registrationUrl": HOSTED_OAUTH_REGISTER_URL,
                        "pkce": True,
                    },
                }
            }
        }
    cfg = {"command": LOCAL_MCP_CMD[0], "args": list(LOCAL_MCP_CMD[1:])}
    valid = validate_project(project)
    if valid:
        cfg["env"] = {"CLAUDE_MEM_PROJECT": valid}
    return {"mcpServers": {"claude-mem": cfg}}


class ClaudeMemCapability(MatchingCapability):
    worker: AgentWorker = None
    capability_worker: CapabilityWorker = None

    # Do not change following tag of register capability
    # {{register capability}}

    def call(self, worker: AgentWorker):
        self.worker = worker
        self.capability_worker = CapabilityWorker(self)
        self.worker.session_tasks.create(self.run())

    def _settings(self):
        return read_settings(self.capability_worker)

    def _route(self, text):
        cleaned = " ".join((text or "").split())
        if not cleaned:
            return "none", ""
        if STATUS_RE.search(cleaned):
            return "status", ""
        m_rem = REMEMBER_RE.search(cleaned)
        if m_rem:
            return "remember", m_rem.group("arg").strip(" ,.:;!?-")
        m_ask = ASK_RE.search(cleaned)
        if m_ask:
            return "ask", m_ask.group("arg").strip(" ,.:;!?-")
        return "ask", cleaned

    def _shorten(self, text):
        words = (text or "").split()
        if len(words) <= MAX_SPOKEN_WORDS:
            return " ".join(words)
        return " ".join(words[:MAX_SPOKEN_WORDS]) + "..."

    async def _handle_status(self):
        res = await asyncio.to_thread(worker_health, self._settings)
        if res.get("ok"):
            await self.capability_worker.speak(
                "Claude-Mem is connected and ready."
            )
            return
        if res.get("offline"):
            await self.capability_worker.speak(
                "Claude-Mem worker is offline right now."
            )
            return
        await self.capability_worker.speak(
            "Claude-Mem is disabled or needs a valid project setting."
        )

    async def _handle_ask(self, topic):
        query = topic
        if not query:
            query = await self.capability_worker.run_io_loop(
                "What would you like me to look up in Claude-Mem?"
            )
        if not query or EXIT_RE.match(query):
            await self.capability_worker.speak("Okay.")
            return
        sem = await asyncio.to_thread(
            worker_semantic_context, self._settings, query, 5
        )
        if not sem.get("ok"):
            await self.capability_worker.speak(
                "I couldn't reach Claude-Mem right now."
            )
            return
        obs_ids = list(sem.get("observation_ids") or [])
        obs = list(sem.get("observations") or [])
        if obs_ids and not obs:
            batch = await asyncio.to_thread(
                worker_observations_batch, self._settings, obs_ids[:3]
            )
            if batch.get("ok"):
                obs = batch.get("observations") or []
        if obs:
            first = obs[0]
            summary = first.get("title") or first.get("text") or ""
            await self.capability_worker.speak(self._shorten(summary))
            return
        ctx = (sem.get("context") or "").strip()
        if ctx:
            await self.capability_worker.speak(self._shorten(ctx))
            return
        await self.capability_worker.speak(
            "I didn't find anything saved about that yet."
        )

    async def _handle_remember(self, note):
        text = note
        if not text:
            text = await self.capability_worker.run_io_loop(
                "What should I save to Claude-Mem?"
            )
        if not text or EXIT_RE.match(text):
            await self.capability_worker.speak("Okay, nothing saved.")
            return
        res = await asyncio.to_thread(
            worker_save_memory, self._settings, text, "OpenHome Voice Note"
        )
        if res.get("saved"):
            await self.capability_worker.speak(
                "Got it. I saved that to Claude-Mem."
            )
            return
        if res.get("error") == "save_disabled":
            await self.capability_worker.speak(
                "Saving is disabled. Enable claude_mem_allow_save to save."
            )
            return
        await self.capability_worker.speak(
            "I couldn't save that note right now."
        )

    async def run(self):
        try:
            cfg = self._settings()
            if not cfg.get("enabled"):
                await self.capability_worker.speak(
                    "Claude-Mem is disabled. Enable claude_mem_enabled "
                    "and set claude_mem_project in Settings."
                )
                return
            if not validate_project(cfg.get("project")):
                await self.capability_worker.speak(
                    "Please set a valid claude_mem_project in Settings."
                )
                return

            heard = (
                await self.capability_worker.wait_for_complete_transcription()
            )
            intent, arg = self._route(heard or "")
            if intent == "none":
                reply = await self.capability_worker.run_io_loop(
                    "Ask me to recall a memory, check status, or remember."
                )
                if not reply or EXIT_RE.match(reply):
                    await self.capability_worker.speak("Okay.")
                    return
                intent, arg = self._route(reply)

            if intent == "status":
                await self._handle_status()
            elif intent == "remember":
                await self._handle_remember(arg)
            else:
                await self._handle_ask(arg)
        except Exception as exc:
            self.worker.editor_logging_handler.error(
                f"{TAG} Error: {type(exc).__name__}"
            )
            await self.capability_worker.speak(
                "Something went wrong with Claude-Mem. Try again later."
            )
        finally:
            self.capability_worker.resume_normal_flow()
