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
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock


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
    whoami_role: str = "viewer"
    redirect_location: str | None = None
    # "normal" | "non_json_200" (200 + Set-Cookie, non-JSON body) | "cookie_500" (500 + Set-Cookie)
    login_mode: str = "normal"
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
            # Mirror the real gate: only the exact public allowlist is reachable without a session.
            if self.path == "/api/auth/features" and method == "GET":
                self._send_json(200, {"passkeys": False})
                return
            if not authed:
                self._send_json(401, {"error": "unauthorized", "marker": _SYNTHETIC_SENTINEL})
                return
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
                    self._send_json(200, {"user": user, "role": state.whoami_role, "marker": _SYNTHETIC_SENTINEL})
                return
            if self.path == "/api/me/capabilities":
                if not authed:
                    self._send_empty(401)
                else:
                    self._send_json(200, {"user": state.expected_user, "marker": _SYNTHETIC_SENTINEL})
                return
            if self.path == "/api/budget/payslips":
                self._send_json(403, {"error": "forbidden"})
                return
            if self.path == "/api/budget/payslips/detail":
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
                    if state.login_mode in ("non_json_200", "cookie_500"):
                        body = b"<html>not json</html>"
                        self.send_response(200 if state.login_mode == "non_json_200" else 500)
                        self.send_header("Content-Type", "text/html")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Set-Cookie", cookie_hdr)
                        self.end_headers()
                        self.wfile.write(body)
                        return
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
                "--expect-status", "GET:/api/budget/payslips/detail:404",
                "--expect-status", "HEAD:/api/budget/payslips/detail:404",
                "--expect-status", "GET:/api/budget/payslips:403",
            ],
            env,
        )
        self.assertEqual(code, 0, f"stderr={stderr!r}\nstdout={stdout!r}")
        self.assertEqual(stderr, "")
        lines = stdout.strip().splitlines()
        self.assertEqual(
            lines,
            [
                "PASS anon_auth_features 200 200",
                "PASS anon_discovery 401 401",
                "PASS anon_whoami 401 401",
                "PASS anon_budget_status 401 401",
                "PASS login 200 200",
                "PASS whoami 200 200",
                "PASS discovery 200 200",
                "PASS me_capabilities 200 200",
                "PASS expect:GET:/api/budget/payslips/detail 404 404",
                "PASS expect:HEAD:/api/budget/payslips/detail 404 404",
                "PASS expect:GET:/api/budget/payslips 403 403",
                "PASS logout 200 200",
                "PASS post_logout_whoami 401 401",
            ],
        )
        self.assertEqual(state.login_headers.get("content-type"), "application/json")
        self.assertEqual(state.logout_headers.get("content-type"), "application/json")
        self.assertEqual(state.active_sessions, set())
        self.assertIn(("GET", "/api/discovery", False), state.requests)
        self.assertIn(("GET", "/api/discovery", True), state.requests)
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
            self.assertIn("not a symlink", link_err)
            self.assertNotIn(_SYNTHETIC_PASS, link_err)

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

    # --- review fixes (PR #418) -------------------------------------------------------------------

    def _env(self, base_url: str, **extra: str) -> dict[str, str]:
        env = {
            "HESTIA_SMOKE_URL": base_url,
            "HESTIA_SMOKE_USER": _SYNTHETIC_USER,
            "HESTIA_SMOKE_PASSWORD": _SYNTHETIC_PASS,
        }
        env.update(extra)
        return env

    def test_stub_gates_discovery_and_anonymous_checks_expect_401(self):
        state, base_url = self._start_server()
        code, stdout, _ = self._run_main([], self._env(base_url))
        self.assertEqual(code, 0, stdout)
        lines = stdout.strip().splitlines()
        self.assertEqual(lines[:4], [
            "PASS anon_auth_features 200 200",
            "PASS anon_discovery 401 401",
            "PASS anon_whoami 401 401",
            "PASS anon_budget_status 401 401",
        ])
        self.assertIn("PASS discovery 200 200", lines)
        self.assertEqual(state.requests[0], ("GET", "/api/auth/features", False))

    def test_password_and_unknown_args_never_echo_secret(self):
        env = self._env("https://hestia.example.test")
        for argv in (
            ["--password", "SECRET"],
            ["--password=SECRET"],
            ["--foo", "SECRET"],
            ["--pass", "SECRET"],
            ["--base-url=https://hestia.example.test", "--password=SECRET"],
        ):
            with self.subTest(argv=argv):
                code, stdout, stderr = self._run_main(argv, env)
                self.assertEqual(code, 2)
                self.assertNotIn("SECRET", stdout)
                self.assertNotIn("SECRET", stderr)
                self.assertTrue(stderr.startswith("config error:"), stderr)

    def test_unknown_arg_prints_fixed_message(self):
        code, stdout, stderr = self._run_main(["--foo", "SECRET"], self._env("https://hestia.example.test"))
        self.assertEqual((code, stdout, stderr), (2, "", "config error: invalid arguments\n"))

    def test_abbreviated_option_is_rejected(self):
        _, base_url = self._start_server()
        code, _, stderr = self._run_main(["--base", base_url], self._env(base_url))
        self.assertEqual(code, 2)
        self.assertEqual(stderr, "config error: invalid arguments\n")

    def test_login_200_non_json_body_still_logs_out(self):
        state, base_url = self._start_server(StubState(login_mode="non_json_200"))
        code, stdout, _ = self._run_main([], self._env(base_url))
        self.assertEqual(code, 1)
        lines = stdout.strip().splitlines()
        self.assertIn("FAIL login 200 200(invalid-body)", lines)
        self.assertIn("PASS logout 200 200", lines)
        self.assertIn(("POST", "/api/logout", True), state.requests)
        self.assertEqual(state.active_sessions, set())

    def test_login_non_200_with_cookie_still_logs_out(self):
        state, base_url = self._start_server(StubState(login_mode="cookie_500"))
        code, stdout, _ = self._run_main([], self._env(base_url))
        self.assertEqual(code, 1)
        self.assertIn("FAIL login 200 500", stdout.splitlines())
        self.assertIn(("POST", "/api/logout", True), state.requests)
        self.assertEqual(state.active_sessions, set())

    def test_password_file_symlink_is_refused_by_nofollow_open(self):
        # The file is opened with O_NOFOLLOW and checked with fstat on that fd, so a symlink
        # swapped in at the path can never be followed (no separate lstat check to race).
        _, base_url = self._start_server()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target.pw"
            target.write_text(_SYNTHETIC_PASS, encoding="utf-8")
            os.chmod(target, 0o600)
            link = Path(tmp) / "link.pw"
            link.symlink_to(target)
            with mock.patch.object(prod_smoke.os, "lstat", side_effect=AssertionError("lstat must not be used")):
                code, stdout, stderr = self._run_main(
                    ["--base-url", base_url, "--password-file", str(link)],
                    {"HESTIA_SMOKE_USER": _SYNTHETIC_USER},
                )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("not a symlink", stderr)
        self.assertNotIn(_SYNTHETIC_PASS, stderr)

    def test_whoami_non_viewer_role_fails_and_logs_out(self):
        state = StubState(whoami_role="admin")
        state, base_url = self._start_server(state)
        code, stdout, _ = self._run_main([], self._env(base_url))
        lines = stdout.splitlines()
        self.assertEqual(code, 1)
        self.assertIn("FAIL whoami 200 200(role-not-viewer)", lines)
        self.assertIn(("POST", "/api/logout", True), state.requests)
        self.assertEqual(state.active_sessions, set())

    def test_password_file_missing_and_fifo_map_to_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.pw"
            code, _, stderr = self._run_main(
                ["--base-url", "https://hestia.example.test", "--password-file", str(missing)],
                {"HESTIA_SMOKE_USER": _SYNTHETIC_USER},
            )
            self.assertEqual(code, 2)
            self.assertEqual(stderr, f"config error: {prod_smoke._PASSWORD_FILE_OPEN_ERROR}\n")

            fifo = Path(tmp) / "fifo.pw"
            os.mkfifo(fifo, 0o600)
            code, _, stderr = self._run_main(
                ["--base-url", "https://hestia.example.test", "--password-file", str(fifo)],
                {"HESTIA_SMOKE_USER": _SYNTHETIC_USER},
            )
            self.assertEqual(code, 2)
            self.assertIn("regular file", stderr)

    def test_env_proxies_are_ignored(self):
        _, base_url = self._start_server()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            unused_port = probe.getsockname()[1]
        proxy = f"http://127.0.0.1:{unused_port}"
        proxy_env = {"HTTP_PROXY": proxy, "http_proxy": proxy}
        with mock.patch.dict(os.environ, proxy_env):
            for key in ("NO_PROXY", "no_proxy"):
                os.environ.pop(key, None)
            code, stdout, _ = self._run_main([], self._env(base_url))
        self.assertEqual(code, 0, stdout)
        self.assertNotIn(proxy, os.environ.get("HTTP_PROXY", ""))

    def test_help_documents_payslips_detail_example(self):
        out = io.StringIO()
        code = prod_smoke.main(["--help"], {}, stdout=out, stderr=io.StringIO())
        self.assertEqual(code, 0)
        help_text = " ".join(out.getvalue().split())
        self.assertIn("GET:/api/budget/payslips/detail:404", help_text)
        self.assertIn("GET:/api/budget/payslips/detail:404", prod_smoke.__doc__)
        self.assertNotIn("payslips:404", help_text + prod_smoke.__doc__)

    def test_base_url_with_credentials_is_rejected(self):
        state, base_url = self._start_server()
        host = base_url.removeprefix("http://")
        for url in (f"http://someone:SECRET@{host}", f"http://SECRET@{host}"):
            with self.subTest(form=url.count(":")):
                code, stdout, stderr = self._run_main(["--base-url", url], self._env(base_url))
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertIn("credentials", stderr)
                self.assertNotIn("SECRET", stderr)
        self.assertEqual(state.requests, [])

    def test_env_password_trailing_newline_is_stripped(self):
        _, base_url = self._start_server()
        for suffix in ("\n", "\r\n"):
            with self.subTest(suffix=repr(suffix)):
                code, stdout, _ = self._run_main(
                    [], self._env(base_url, HESTIA_SMOKE_PASSWORD=_SYNTHETIC_PASS + suffix),
                )
                self.assertEqual(code, 0, stdout)
        code, _, stderr = self._run_main([], self._env(base_url, HESTIA_SMOKE_PASSWORD="\r\n"))
        self.assertEqual(code, 2)
        self.assertIn("password is required", stderr)

    def test_unexpected_exception_prints_class_only_and_logs_out(self):
        state, base_url = self._start_server()
        boom = RuntimeError(f"leaky detail {_SYNTHETIC_PASS}")
        with mock.patch.object(prod_smoke, "_parse_json_object", side_effect=boom):
            code, stdout, stderr = self._run_main([], self._env(base_url))
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        lines = stdout.strip().splitlines()
        self.assertEqual(lines[-1], "FAIL internal RuntimeError")
        self.assertIn("PASS logout 200 200", lines)
        self.assertNotIn("leaky", stdout)
        self.assertNotIn("Traceback", stdout)
        self.assertNotIn(_SYNTHETIC_PASS, stdout)
        self.assertIn(("POST", "/api/logout", True), state.requests)
        self.assertEqual(state.active_sessions, set())


if __name__ == "__main__":
    unittest.main()
