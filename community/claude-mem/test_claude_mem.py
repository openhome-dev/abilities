import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import threading
import time
import types
import unittest
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

for _mod in (
    "src",
    "src.agent",
    "src.agent.capability",
    "src.main",
    "src.agent.capability_worker",
):
    sys.modules.setdefault(_mod, types.ModuleType(_mod))

sys.modules["src.agent.capability"].MatchingCapability = object
sys.modules["src.main"].AgentWorker = object
sys.modules["src.agent.capability_worker"].CapabilityWorker = object

import background as bg_mod  # noqa: E402
import main as main_mod  # noqa: E402


class _FakeSessionTasks:
    def __init__(self):
        self.created = []

    def create(self, coro):
        self.created.append(coro)
        return coro

    async def sleep(self, _seconds):
        return None


class _FakeLogger:
    def __init__(self):
        self.errors = []
        self.infos = []

    def info(self, msg):
        self.infos.append(msg)

    def error(self, msg):
        self.errors.append(msg)


class _FakeAgentWorker:
    def __init__(self):
        self.session_tasks = _FakeSessionTasks()
        self.editor_logging_handler = _FakeLogger()


class _FakeCapabilityWorker:
    def __init__(self, keys=None, heard="", history=None):
        self.keys = dict(keys or {})
        self.heard = heard
        self.history = list(history or [])
        self.spoken = []
        self.resumed = 0
        self.files = {}

    def get_api_keys(self, name):
        return self.keys.get(name, "")

    async def speak(self, text):
        self.spoken.append(text)

    async def wait_for_complete_transcription(self):
        return self.heard

    async def run_io_loop(self, _prompt):
        return ""

    def resume_normal_flow(self):
        self.resumed += 1

    def get_full_message_history(self):
        return list(self.history)

    async def check_if_file_exists(self, filename, _in_ability=True):
        return filename in self.files

    async def delete_file(self, filename, _in_ability=True):
        self.files.pop(filename, None)

    async def write_file(self, filename, content, _in_ability=True):
        self.files[filename] = self.files.get(filename, "") + content


def _start_server():
    recorded = []
    handler_box = {"fn": None}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def _dispatch(self, method):
            cl = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(cl) if cl > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            recorded.append((method, self.path, hdrs, body))
            fn = handler_box["fn"]
            if fn is not None:
                status, extra, payload = fn(method, self.path, hdrs, body)
            else:
                status, extra, payload = 200, {}, b'{"ok": true}'
            self.send_response(status)
            for k, v in extra.items():
                self.send_header(k, v)
            if payload is not None and "Content-Length" not in extra:
                self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    host, port = srv.server_address
    return srv, recorded, handler_box, f"http://{host}:{port}"


class TestOpenHomeClaudeMem(unittest.TestCase):
    def setUp(self):
        self.srv, self.reqs, self.hbox, self.url = _start_server()
        self.cfg = {
            "enabled": True,
            "worker_url": self.url,
            "project": "oh-proj",
            "token": "tok-123",
            "allow_save": False,
            "allow_remote": False,
        }

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def _settings(self):
        return dict(self.cfg)

    def test_disabled_by_default_zero_calls(self):
        self.cfg["enabled"] = False
        h = main_mod.worker_health(self._settings)
        s = main_mod.worker_search(self._settings, "abc")
        sem = main_mod.worker_semantic_context(self._settings, "x" * 25)
        tl = main_mod.worker_timeline(self._settings, query="x")
        b = main_mod.worker_observations_batch(self._settings, [1])
        sv = main_mod.worker_save_memory(self._settings, "note")
        for res in (h, s, sem, tl, b, sv):
            self.assertEqual(res["error"], "disabled")
        self.assertEqual(self.reqs, [])

    def test_health_no_auth_headers_and_user_agent(self):
        self.hbox["fn"] = lambda _m, _p, _h, _b: (
            200,
            {},
            b'{"status": "ok"}',
        )
        res = main_mod.worker_health(self._settings)
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.reqs), 1)
        _, _, hdrs, _ = self.reqs[0]
        self.assertEqual(hdrs.get("user-agent"), main_mod.USER_AGENT)
        self.assertNotIn("authorization", hdrs)
        self.assertNotIn("x-claude-mem-token", hdrs)
        self.assertNotIn("origin", hdrs)
        self.assertNotIn("referer", hdrs)

    def test_auth_headers_and_search_types(self):
        self.hbox["fn"] = lambda _m, _p, _h, _b: (
            200,
            {},
            json.dumps(
                {
                    "observations": [
                        {"id": 1, "project": "oh-proj"},
                        {"id": 2, "project": "other"},
                        {"id": 3, "project": None},
                    ]
                }
            ).encode(),
        )
        res = main_mod.worker_search(
            self._settings,
            "query",
            obs_type="bugfix",
            result_type="observations",
        )
        self.assertTrue(res["ok"])
        self.assertEqual([r["id"] for r in res["observations"]], [1])
        _, path, hdrs, _ = self.reqs[0]
        self.assertEqual(hdrs.get("x-claude-mem-token"), "tok-123")
        self.assertEqual(hdrs.get("authorization"), "Bearer tok-123")
        self.assertIn("obs_type=bugfix", path)
        self.assertIn("type=observations", path)

    def test_semantic_20_char_threshold_and_fallback(self):
        def _handler(_m, path, _h, _b):
            if path.startswith("/api/search"):
                return (
                    200,
                    {},
                    json.dumps(
                        {"observations": [{"id": 9, "project": "oh-proj"}]}
                    ).encode(),
                )
            return (
                200,
                {},
                json.dumps(
                    {
                        "context": (
                            "# User Prompt #88\n"
                            "Inline bug #12.\n"
                            "| #33 | 2026-12-26 | Real item |\n"
                        ),
                        "count": 1,
                    }
                ).encode(),
            )

        self.hbox["fn"] = _handler
        blank = main_mod.worker_semantic_context(self._settings, "   ")
        self.assertTrue(blank["empty"])
        self.assertEqual(self.reqs, [])

        short = main_mod.worker_semantic_context(self._settings, "1" * 19)
        self.assertEqual(short["fallback"], "search")
        self.assertTrue(self.reqs[-1][1].startswith("/api/search?format=json"))

        self.reqs.clear()
        long_res = main_mod.worker_semantic_context(self._settings, "1" * 20)
        self.assertTrue(long_res["ok"])
        self.assertEqual(long_res["count"], 1)
        self.assertEqual(long_res["observation_ids"], [33])
        self.assertEqual(self.reqs[0][1], "/api/context/semantic")

    def test_timeline_xor_is_error_and_batch_count_access(self):
        both = main_mod.worker_timeline(self._settings, anchor=1, query="q")
        neither = main_mod.worker_timeline(self._settings)
        self.assertEqual(both["error"], "anchor_xor_query_required")
        self.assertEqual(neither["error"], "anchor_xor_query_required")
        self.assertEqual(self.reqs, [])

        self.hbox["fn"] = lambda _m, _p, _h, _b: (
            200,
            {},
            json.dumps(
                {
                    "isError": True,
                    "content": [{"type": "text", "text": "| #99 | ignore |"}],
                }
            ).encode(),
        )
        err = main_mod.worker_timeline(self._settings, anchor=10)
        self.assertFalse(err["ok"])
        self.assertTrue(err["is_error"])
        self.assertEqual(err["observation_ids"], [])

        self.hbox["fn"] = lambda _m, _p, _h, _b: (
            200,
            {},
            json.dumps(
                {"observations": [{"id": 5, "project": "oh-proj"}]}
            ).encode(),
        )
        batch = main_mod.worker_observations_batch(self._settings, [5])
        self.assertTrue(batch["ok"])
        sent = json.loads(self.reqs[-1][3].decode())
        self.assertIs(sent["countAccess"], False)

    def test_save_redaction_caps_and_refusal(self):
        disabled = main_mod.worker_save_memory(self._settings, "hello")
        self.assertEqual(disabled["error"], "save_disabled")
        self.assertEqual(self.reqs, [])

        self.cfg["allow_save"] = True
        empty = main_mod.worker_save_memory(
            self._settings, "<private>secret</private> "
        )
        self.assertEqual(empty["error"], "empty_after_redaction")
        self.assertEqual(self.reqs, [])

        # Reconstructed closer guard & linear time
        out = main_mod.scrub_private_tags(
            "<private>outer </priv<private>x</private>ate> LEAK</private>ok"
        )
        self.assertEqual(out["text"], "ok")
        t0 = time.monotonic()
        mal = main_mod.scrub_private_tags("<private " * 5000 + "tail")
        self.assertEqual(mal["text"], "")
        self.assertLess(time.monotonic() - t0, 0.25)

        exh = main_mod.scrub_private_tags(
            "ok <priv<private>x</private>ate>secret</private>",
            max_passes=1,
        )
        self.assertTrue(exh["pass_exhausted"])
        self.assertEqual(exh["text"], "")

        trunc = main_mod.worker_save_memory(
            self._settings, "a" * 40, max_scan_chars=16
        )
        self.assertFalse(trunc["saved"])
        self.assertTrue(trunc["truncated"])
        self.assertEqual(self.reqs, [])

        # 2xx refusal body
        self.hbox["fn"] = lambda _m, _p, _h, _b: (
            200,
            {},
            b'{"saved": false, "error": "blocked"}',
        )
        ref = main_mod.worker_save_memory(self._settings, "valid text")
        self.assertFalse(ref["saved"])

        # Successful save scrubs secrets & metadata
        self.hbox["fn"] = lambda _m, _p, _h, _b: (
            200,
            {},
            b'{"success": true}',
        )
        ok = main_mod.worker_save_memory(
            self._settings,
            "ok <private attr='a>b'>hid</private> Bearer abc12345 sk-12345678",
            title="key AKIAIOSFODNN7EXAMPLE",
            metadata={
                "token": "xoxb-1234567890-abcdef",
                "note": "ghp_1234567890abcdef",
            },
        )
        self.assertTrue(ok["saved"])
        posted = json.loads(self.reqs[-1][3].decode())
        self.assertNotIn("hid", posted["text"])
        self.assertNotIn("abc12345", posted["text"])
        self.assertNotIn("sk-12345678", posted["text"])
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", posted["title"])
        self.assertEqual(posted["metadata"]["token"], "[REDACTED]")
        self.assertNotIn("ghp_1234567890abcdef", posted["metadata"]["note"])

    def test_url_revalidation_redirects_proxies_and_json_limits(self):
        # Post-init config mutation to non-loopback rejected
        self.cfg["worker_url"] = "http://example.com:37777"
        self.assertEqual(
            main_mod.worker_health(self._settings)["error"],
            "remote_worker_disallowed",
        )
        self.cfg["allow_remote"] = True
        self.assertEqual(
            main_mod.worker_health(self._settings)["error"],
            "remote_https_required",
        )
        self.assertEqual(self.reqs, [])

        # Loopback IPv6 & mapped IPv4
        self.assertTrue(main_mod.is_loopback_host("::1"))
        self.assertTrue(main_mod.is_loopback_host("::ffff:127.0.0.1"))
        self.assertFalse(main_mod.is_loopback_host("2130706433"))

        self.cfg["worker_url"] = self.url
        self.cfg["allow_remote"] = False
        self.hbox["fn"] = lambda _m, _p, _h, _b: (
            302,
            {"Location": f"{self.url}/api/health"},
            b"",
        )
        self.assertEqual(
            main_mod.worker_health(self._settings)["error"],
            "redirect_blocked",
        )

        # Env proxy bypassed
        old_proxy = os.environ.get("HTTP_PROXY")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        try:
            self.hbox["fn"] = lambda _m, _p, _h, _b: (
                200,
                {},
                b'{"status": "ok"}',
            )
            self.assertTrue(main_mod.worker_health(self._settings)["ok"])
        finally:
            if old_proxy is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = old_proxy

        # >1 MiB Content-Length refused
        self.hbox["fn"] = lambda _m, _p, _h, _b: (
            200,
            {"Content-Length": str(main_mod.MAX_RESPONSE_BYTES + 1)},
            b"",
        )
        self.assertEqual(
            main_mod.worker_health(self._settings)["error"],
            "response_too_large",
        )

        # Deep nesting -> RecursionError -> invalid_json
        deep = ("[" * 100000 + "]" * 100000).encode()
        self.hbox["fn"] = lambda _m, _p, _h, _b: (200, {}, deep)
        self.assertEqual(
            main_mod.worker_health(self._settings)["error"],
            "invalid_json",
        )

        # >4300 digits -> ValueError -> invalid_json
        huge = ('{"n": ' + ("9" * 4500) + "}").encode()
        self.hbox["fn"] = lambda _m, _p, _h, _b: (200, {}, huge)
        self.assertEqual(
            main_mod.worker_health(self._settings)["error"],
            "invalid_json",
        )

        # Truncated response
        class _Trunc:
            status = 200
            headers = {"Content-Length": "50"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return None

            def read(self, _n):
                return b"{}"

        class _Opener:
            def open(self, _req, timeout=1.0):
                return _Trunc()

        orig = urllib.request.build_opener
        urllib.request.build_opener = lambda *_a: _Opener()
        try:
            self.assertEqual(
                main_mod.worker_health(self._settings)["error"],
                "truncated_response",
            )
        finally:
            urllib.request.build_opener = orig

    def test_mcp_preset_and_capability_async_flows(self):
        stdio = main_mod.build_mcp_preset("stdio", project="oh-proj")
        self.assertEqual(
            stdio["mcpServers"]["claude-mem"]["args"],
            ["-y", "claude-mem@17.18.1", "mcp"],
        )
        http_p = main_mod.build_mcp_preset("http")
        self.assertEqual(
            http_p["mcpServers"]["claude-mem"]["url"],
            main_mod.HOSTED_MCP_URL,
        )

        # Capability disabled by default -> resumes normal flow, 0 HTTP calls
        cap = main_mod.ClaudeMemCapability()
        cap.worker = _FakeAgentWorker()
        cap.capability_worker = _FakeCapabilityWorker(
            keys={}, heard="claude mem status"
        )
        asyncio.run(cap.run())
        self.assertEqual(cap.capability_worker.resumed, 1)
        self.assertEqual(self.reqs, [])

        # Capability enabled status + background daemon poll
        self.hbox["fn"] = lambda _m, path, _h, _b: (
            200,
            {},
            json.dumps(
                {
                    "status": "ok",
                    "observations": [
                        {
                            "id": 1,
                            "project": "oh-proj",
                            "title": "Run DB migrations before restart",
                        }
                    ],
                }
            ).encode(),
        )
        cap2 = main_mod.ClaudeMemCapability()
        cap2.worker = _FakeAgentWorker()
        cap2.capability_worker = _FakeCapabilityWorker(
            keys={
                "claude_mem_enabled": "true",
                "claude_mem_project": "oh-proj",
                "claude_mem_worker_url": self.url,
            },
            heard="claude mem status",
        )
        asyncio.run(cap2.run())
        self.assertEqual(cap2.capability_worker.resumed, 1)
        self.assertIn("connected", cap2.capability_worker.spoken[0].lower())

        bg = bg_mod.ClaudeMemBackground()
        bg.worker = _FakeAgentWorker()
        bg.capability_worker = _FakeCapabilityWorker(
            keys={
                "claude_mem_enabled": "true",
                "claude_mem_project": "oh-proj",
                "claude_mem_worker_url": self.url,
            },
            history=[
                {
                    "role": "user",
                    "content": "What was our deployment checklist rule?",
                }
            ],
        )
        asyncio.run(bg.poll())
        md = bg.capability_worker.files.get(bg_mod.MD_FILE, "")
        self.assertIn("Run DB migrations before restart", md)

        # Background save is disabled by default; when enabled, scrubs secrets
        self.reqs.clear()
        bg._save_turns([
            ("user", "Remember our deployment rule for this service"),
        ])
        self.assertEqual(self.reqs, [])

        bg.capability_worker.keys["claude_mem_allow_save"] = "true"
        bg._save_turns([
            ("user", "Save <private>secret</private> token sk-1234567890"),
        ])
        self.assertEqual(len(self.reqs), 1)
        bg_posted = json.loads(self.reqs[0][3].decode())
        self.assertNotIn("secret", bg_posted["text"])
        self.assertNotIn("sk-1234567890", bg_posted["text"])

        # Offline worker degrades gracefully
        srv2, _, _, _ = _start_server()
        _, dead_port = srv2.server_address
        srv2.shutdown()
        srv2.server_close()
        self.cfg["worker_url"] = f"http://127.0.0.1:{dead_port}"
        off = main_mod.worker_health(self._settings)
        self.assertFalse(off["ok"])
        self.assertTrue(off["offline"])


if __name__ == "__main__":
    unittest.main()
