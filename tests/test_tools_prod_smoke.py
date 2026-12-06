"""Unit tests for tools/prod_smoke.py against a local stdlib HTTP stub."""
from __future__ import annotations

from dataclasses import dataclass, field
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest


def _load_prod_smoke():
    script_path = Path(__file__).resolve().parent.parent / "tools" / "prod_smoke.py"
    spec = importlib.util.spec_from_file_location("prod_smoke", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


prod_smoke = _load_prod_smoke()

_SYNTHETIC_USER = "smoke_viewer"
_SYNTHETIC_PASS = "synthetic-smoke-secret-value"
_SYNTHETIC_COOKIE = "synthetic-session-cookie-token"
_SYNTHETIC_SENTINEL = "SENSITIVE_BODY_MARKER_DO_NOT_PRINT"


@dataclass
class StubState:
    expected_user: str = _SYNTHETIC_USER
    expected_password: str = _SYNTHETIC_PASS
    active_sessions: set[str] = field(default_factory=set)
    requests: list[tuple[str, str, bool]] = field(default_factory=list)
    login_headers: dict[str, str] = field(default_factory=dict)
    logout_headers: dict[str, str] = field(default_factory=dict)
    status_overrides: dict[tuple[str, str], int] = field(default_factory=dict)
    whoami_user_override: str | None = None
    redirect_location: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


def _make_handler(state: StubState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002
            return

        def _session_cookie(self) -> str | None:
            raw = self.headers.get("Cookie", "")
            if not raw:
                return None
            jar = cookies.SimpleCookie()
            jar.load(raw)
            morsel = jar.get("hestia_session")
            return morsel.value if morsel is not None else None

        def _is_authenticated(self) -> bool:
            token = self._session_cookie()
            with state.lock:
                return token is not None and token in state.active_sessions

        def _send_json(self, status: int, payload: object, extra_headers: list[tuple[str, str]] = ()):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in extra_headers:
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_empty(self, status: int, extra_headers: list[tuple[str, str]] = ()):
            self.send_response(status)
            self.send_header("Content-Length", "0")
            for name, value in extra_headers:
                self.send_header(name, value)
            self.end_headers()

        def _handle_read(self, method: str):
            authed = self._is_authenticated()
            with state.lock:
                state.requests.append((method, self.path, authed))
                override = state.status_overrides.get((method, self.path))
                redirect_target = state.redirect_location if self.path == "/api/redirect" else None
                whoami_override = state.whoami_user_override
            if redirect_target is not None:
                self._send_empty(302, [("Location", redirect_target)])
                return
            if override is not None:
                self._send_json(override, {"marker": _SYNTHETIC_SENTINEL})
                return
            if self.path == "/api/discovery":
                self._send_json(200, {"devices": {}, "marker": _SYNTHETIC_SENTINEL})
                return
            if self.path == "/api/budget/status":
                if not authed:
                    self._send_json(401, {"error": "unauthorized", "marker": _SYNTHETIC_SENTINEL})
                else:
                    self._send_json(403, {"error": "budget_forbidden"})
                return
            if self.path == "/api/whoami":
                if not authed:
                    self._send_empty(401)
                else:
                    user = whoami_override if whoami_override is not None else state.expected_user
                    self._send_json(200, {"user": user, "role": "viewer", "marker": _SYNTHETIC_SENTINEL})
                return
            if self.path == "/api/me/capabilities":
                if not authed:
                    self._send_empty(401)
                else:
                    self._send_json(200, {"user": state.expected_user, "marker": _SYNTHETIC_SENTINEL})
                return
            if self.path == "/api/budget/payslips":
                self._send_json(404, {"error": {"code": "budget_payslips_disabled"}})
                return
            self._send_empty(404)

        def do_GET(self):
            self._handle_read("GET")

        def do_HEAD(self):
            self._handle_read("HEAD")

        def do_POST(self):
            authed = self._is_authenticated()
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b""
            with state.lock:
                state.requests.append(("POST", self.path, authed))
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                self._send_json(415, {"ok": False, "error": "Content-Type must be application/json"})
                return
            try:
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "invalid json"})
                return

            if self.path == "/api/login":
                with state.lock:
                    state.login_headers = {k.lower(): v for k, v in self.headers.items()}
                if (
                    isinstance(payload, dict)
                    and payload.get("user") == state.expected_user
                    and payload.get("password") == state.expected_password
                ):
                    with state.lock:
                        state.active_sessions.add(_SYNTHETIC_COOKIE)
                    cookie_hdr = f"hestia_session={_SYNTHETIC_COOKIE}; HttpOnly; SameSite=Strict; Path=/"
                    self._send_json(
                        200,
                        {"ok": True, "user": state.expected_user},
                        [("Set-Cookie", cookie_hdr)],
                    )
                else:
                    self._send_json(401, {"ok": False, "error": "invalid credentials"})
                return

            if self.path == "/api/logout":
                token = self._session_cookie()
                with state.lock:
                    state.logout_headers = {k.lower(): v for k, v in self.headers.items()}
                    if token is not None:
                        state.active_sessions.discard(token)
                clear_hdr = "hestia_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"
                self._send_json(200, {"ok": True}, [("Set-Cookie", clear_hdr)])
                return

            self._send_empty(404)

    return Handler


class ProdSmokeTests(unittest.TestCase):
    def _start_server(self, state: StubState | None = None) -> tuple[StubState, str]:
        stub_state = state or StubState()
        server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(stub_state))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _cleanup():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_cleanup)
        host, port = server.server_address
        return stub_state, f"http://{host}:{port}"

    def _run_main(self, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        code = prod_smoke.main(argv, env, stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def test_all_pass_with_env_and_expect_status(self):
        state, base_url = self._start_server()
        env = {
            "HESTIA_SMOKE_URL": base_url,
            "HESTIA_SMOKE_USER": _SYNTHETIC_USER,
            "HESTIA_SMOKE_PASSWORD": _SYNTHETIC_PASS,
        }
        code, stdout, stderr = self._run_main(
            [
                "--expect-status", "GET:/api/budget/payslips:404",
                "--expect-status", "HEAD:/api/budget/payslips:404",
            ],
            env,
        )
        self.assertEqual(code, 0, f"stderr={stderr!r}\nstdout={stdout!r}")
        self.assertEqual(stderr, "")
        lines = stdout.strip().splitlines()
        self.assertEqual(
            lines,
            [
                "PASS anon_discovery 200 200",
                "PASS anon_budget_status 401 401",
                "PASS login 200 200",
                "PASS whoami 200 200",
                "PASS me_capabilities 200 200",
                "PASS expect:GET:/api/budget/payslips 404 404",
                "PASS expect:HEAD:/api/budget/payslips 404 404",
                "PASS logout 200 200",
                "PASS post_logout_whoami 401 401",
            ],
        )
        self.assertEqual(state.login_headers.get("content-type"), "application/json")
        self.assertEqual(state.logout_headers.get("content-type"), "application/json")
        self.assertEqual(state.active_sessions, set())
        self.assertNotIn(_SYNTHETIC_PASS, stdout + stderr)
        self.assertNotIn(_SYNTHETIC_COOKIE, stdout + stderr)
        self.assertNotIn(_SYNTHETIC_SENTINEL, stdout + stderr)

    def test_password_file_0600_succeeds(self):
        _, base_url = self._start_server()
        with tempfile.TemporaryDirectory() as tmp:
            pw_path = Path(tmp) / "smoke.pw"
            pw_path.write_text(f"{_SYNTHETIC_PASS}\n", encoding="utf-8")
            os.chmod(pw_path, 0o600)
            code, stdout, stderr = self._run_main(
                ["--base-url", base_url, "--password-file", str(pw_path)],
                {"HESTIA_SMOKE_USER": _SYNTHETIC_USER},
            )
        self.assertEqual(code, 0, f"stderr={stderr!r}\nstdout={stdout!r}")
        self.assertNotIn(_SYNTHETIC_PASS, stdout + stderr)

    def test_password_file_permission_refusal_exits_2(self):
        _, base_url = self._start_server()
        with tempfile.TemporaryDirectory() as tmp:
            for bad_mode in (0o644, 0o640, 0o604):
                with self.subTest(mode=oct(bad_mode)):
                    pw_path = Path(tmp) / f"bad-{bad_mode:o}.pw"
                    pw_path.write_text(_SYNTHETIC_PASS, encoding="utf-8")
                    os.chmod(pw_path, bad_mode)
                    code, stdout, stderr = self._run_main(
                        ["--base-url", base_url, "--password-file", str(pw_path)],
                        {"HESTIA_SMOKE_USER": _SYNTHETIC_USER},
                    )
                    self.assertEqual(code, 2)
                    self.assertEqual(stdout, "")
                    self.assertIn("group or others", stderr)
                    self.assertNotIn(_SYNTHETIC_PASS, stderr)

            dir_code, _, dir_err = self._run_main(
                ["--base-url", base_url, "--password-file", tmp],
                {"HESTIA_SMOKE_USER": _SYNTHETIC_USER},
            )
            self.assertEqual(dir_code, 2)
            self.assertIn("regular file", dir_err)

            target_path = Path(tmp) / "target.pw"
            target_path.write_text(_SYNTHETIC_PASS, encoding="utf-8")
            os.chmod(target_path, 0o600)
            link_path = Path(tmp) / "link.pw"
            link_path.symlink_to(target_path)
            link_code, _, link_err = self._run_main(
                ["--base-url", base_url, "--password-file", str(link_path)],
                {"HESTIA_SMOKE_USER": _SYNTHETIC_USER},
            )
            self.assertEqual(link_code, 2)
            self.assertIn("regular file", link_err)

    def test_failing_check_exits_1_and_always_logs_out(self):
        state = StubState(status_overrides={("GET", "/api/me/capabilities"): 500})
        state, base_url = self._start_server(state)
        env = {
            "HESTIA_SMOKE_URL": base_url,
            "HESTIA_SMOKE_USER": _SYNTHETIC_USER,
            "HESTIA_SMOKE_PASSWORD": _SYNTHETIC_PASS,
        }
        code, stdout, stderr = self._run_main([], env)
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        lines = stdout.strip().splitlines()
        self.assertIn("FAIL me_capabilities 200 500", lines)
        self.assertIn("PASS logout 200 200", lines)
        self.assertIn("PASS post_logout_whoami 401 401", lines)
        self.assertEqual(state.active_sessions, set())
        self.assertIn(("POST", "/api/logout", True), state.requests)
        self.assertEqual(state.requests[-1], ("GET", "/api/whoami", False))

    def test_whoami_user_mismatch_fails_and_logs_out(self):
        state = StubState(whoami_user_override="other_user")
        state, base_url = self._start_server(state)
        env = {
            "HESTIA_SMOKE_URL": base_url,
            "HESTIA_SMOKE_USER": _SYNTHETIC_USER,
            "HESTIA_SMOKE_PASSWORD": _SYNTHETIC_PASS,
        }
        code, stdout, _ = self._run_main([], env)
        self.assertEqual(code, 1)
        lines = stdout.strip().splitlines()
        self.assertIn("FAIL whoami 200 200(user-mismatch)", lines)
        self.assertIn("PASS logout 200 200", lines)
        self.assertIn("PASS post_logout_whoami 401 401", lines)

    def test_login_failure_exits_1_without_logout(self):
        state, base_url = self._start_server()
        env = {
            "HESTIA_SMOKE_URL": base_url,
            "HESTIA_SMOKE_USER": _SYNTHETIC_USER,
            "HESTIA_SMOKE_PASSWORD": "wrong-synthetic-password",
        }
        code, stdout, _ = self._run_main([], env)
        self.assertEqual(code, 1)
        lines = stdout.strip().splitlines()
        self.assertIn("FAIL login 200 401", lines)
        self.assertFalse(any(path == "/api/logout" for _, path, _ in state.requests))

    def test_expect_status_rejects_post_and_invalid_specs(self):
        base_env = {
            "HESTIA_SMOKE_URL": "https://hestia.example.test",
            "HESTIA_SMOKE_USER": _SYNTHETIC_USER,
            "HESTIA_SMOKE_PASSWORD": _SYNTHETIC_PASS,
        }
        for bad_spec in (
            "POST:/api/control:200",
            "PUT:/api/name:405",
            "DELETE:/api/users:405",
            "GET:api/no-leading-slash:200",
            "GET:/api/discovery:abc",
            "GET:/api/discovery",
        ):
            with self.subTest(spec=bad_spec):
                code, stdout, stderr = self._run_main(["--expect-status", bad_spec], base_env)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertIn("config error:", stderr)

    def test_cross_host_redirect_is_not_followed(self):
        other_state, other_url = self._start_server()
        state = StubState(redirect_location=f"{other_url}/steal")
        state, base_url = self._start_server(state)
        env = {
            "HESTIA_SMOKE_URL": base_url,
            "HESTIA_SMOKE_USER": _SYNTHETIC_USER,
            "HESTIA_SMOKE_PASSWORD": _SYNTHETIC_PASS,
        }
        code, stdout, _ = self._run_main(["--expect-status", "GET:/api/redirect:200"], env)
        self.assertEqual(code, 1)
        self.assertIn("FAIL expect:GET:/api/redirect 200 302", stdout.splitlines())
        self.assertEqual(other_state.requests, [])
        self.assertEqual(state.active_sessions, set())

    def test_missing_config_and_disallowed_password_arg_exit_2(self):
        cases = [
            ([], {"HESTIA_SMOKE_USER": _SYNTHETIC_USER, "HESTIA_SMOKE_PASSWORD": _SYNTHETIC_PASS}),
            ([], {"HESTIA_SMOKE_URL": "https://hestia.example.test", "HESTIA_SMOKE_PASSWORD": _SYNTHETIC_PASS}),
            ([], {"HESTIA_SMOKE_URL": "https://hestia.example.test", "HESTIA_SMOKE_USER": _SYNTHETIC_USER}),
            (["--password", _SYNTHETIC_PASS], {
                "HESTIA_SMOKE_URL": "https://hestia.example.test",
                "HESTIA_SMOKE_USER": _SYNTHETIC_USER,
            }),
        ]
        for argv, env in cases:
            with self.subTest(argv=argv, keys=sorted(env)):
                code, stdout, _ = self._run_main(argv, env)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")


if __name__ == "__main__":
    unittest.main()
