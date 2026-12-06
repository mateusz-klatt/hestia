#!/usr/bin/env python3
"""Authenticated read-only smoke check for a live Hestia deployment (issue #411).

Account & credential model:
- Run this script with a dedicated low-privilege smoke account whose role is
  ``viewer`` and which holds no budget grants unless a specific ``--expect-status``
  check requires them.
- Store credentials host-side outside the repository in a ``0600`` environment
  file (or ``0600``/``0400`` password file) owned by the operator. Never pass a
  password on argv, and never print passwords, session cookies, tokens, or
  response bodies.
- Session revocation on ``POST /api/logout`` covers browser session cookies;
  bearer-token revocation on logout depends on #408.
- Environment proxies (``HTTP_PROXY`` etc.) are ignored: requests always go
  directly to the configured base URL.

Example extra check (an admin-only route that a viewer may not reach):
``--expect-status GET:/api/budget/payslips/detail:404`` on a deployment with
the payslips flag off (the exact ``/api/budget/payslips`` prefix answers 403).

Exit codes:
- ``0``: every check passed.
- ``1``: one or more HTTP/session checks failed.
- ``2``: invalid configuration, CLI arguments, or password-file permissions.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
import http.client
import http.cookiejar
import json
import os
import stat
import sys
from typing import Mapping, TextIO
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TIMEOUT_SECONDS = 10.0
ALLOWED_EXPECT_METHODS = frozenset({"GET", "HEAD"})
SMOKE_ROLE = "viewer"
_EXIT_PASS = 0
_EXIT_FAIL = 1
_EXIT_CONFIG = 2


@dataclass(frozen=True)
class ExpectCheck:
    """Extra read-only status expectation configured via ``--expect-status``."""

    method: str
    path: str
    expected_status: int

    @property
    def name(self) -> str:
        return f"expect:{self.method}:{self.path}"


@dataclass(frozen=True)
class SmokeConfig:
    """Validated runtime configuration for the smoke check."""

    base_url: str
    username: str
    password: str
    extra_checks: tuple[ExpectCheck, ...]
    timeout: float = DEFAULT_TIMEOUT_SECONDS


@dataclass(frozen=True)
class HttpResult:
    """Outcome of a single HTTP request without retaining headers or secrets."""

    status: int | None
    body: bytes
    error_tag: str | None = None


class ConfigError(ValueError):
    """Raised when CLI arguments, environment variables, or password files are invalid."""


def _effective_port(parsed: urllib.parse.SplitResult) -> int | None:
    if parsed.port is not None:
        return parsed.port
    if parsed.scheme == "http":
        return 80
    if parsed.scheme == "https":
        return 443
    return None


class _SameHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects to another host/port or downgrade HTTPS to HTTP."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        orig = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(newurl)
        if (
            target.scheme not in ("http", "https")
            or (orig.scheme == "https" and target.scheme != "https")
            or (target.hostname or "").lower() != (orig.hostname or "").lower()
            or _effective_port(target) != _effective_port(orig)
        ):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_base_url(raw_url: str | None) -> str:
    if not raw_url or not raw_url.strip():
        raise ConfigError("base URL is required (--base-url or HESTIA_SMOKE_URL)")
    candidate = raw_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(candidate)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
    ):
        raise ConfigError("base URL must be a valid http(s) URL without query or fragment")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError("base URL must not contain credentials (user info)")
    return candidate


_PASSWORD_FILE_OPEN_ERROR = "cannot open password file (must be an existing regular file, not a symlink)"


def _read_password_file(path: str) -> str:
    # Open first (refusing symlinks), then validate the opened descriptor, so the file that is checked is
    # the file that is read (no lstat/open TOCTOU). O_NONBLOCK keeps a FIFO from blocking the open.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:  # ELOOP (symlink), ENOENT, EACCES, ... all map to one config error
        raise ConfigError(_PASSWORD_FILE_OPEN_ERROR) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError("password file must be a regular file (not a symlink, directory, or special file)")
        if stat.S_IMODE(st.st_mode) & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigError("password file must not be accessible by group or others (expected 0600 or 0400)")
        handle = os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    try:
        with handle:
            secret = handle.read().rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError("cannot read password file") from exc
    if not secret:
        raise ConfigError("password file is empty")
    return secret


def _parse_expect_status(spec: str) -> ExpectCheck:
    method_raw, sep1, rest = spec.partition(":")
    path, sep2, code_raw = rest.rpartition(":")
    if not sep1 or not sep2:
        raise ConfigError(f"invalid --expect-status {spec!r}; expected METHOD:PATH:CODE")
    method = method_raw.strip().upper()
    if method not in ALLOWED_EXPECT_METHODS:
        raise ConfigError(
            f"unsupported --expect-status method {method!r}; only GET and HEAD are allowed"
        )
    if not path.startswith("/"):
        raise ConfigError(f"invalid --expect-status path {path!r}; must start with '/'")
    try:
        code = int(code_raw)
    except ValueError as exc:
        raise ConfigError(f"invalid --expect-status code {code_raw!r}") from exc
    if not 100 <= code <= 599:
        raise ConfigError(f"invalid --expect-status code {code}; expected 100..599")
    return ExpectCheck(method=method, path=path, expected_status=code)


_USAGE_ERROR = "invalid arguments"
_PASSWORD_ARG_ERROR = "--password is not supported; use HESTIA_SMOKE_PASSWORD or --password-file"


class _QuietArgumentParser(argparse.ArgumentParser):
    """ArgumentParser whose usage errors never echo argv (which could contain a secret)."""

    def error(self, message: str):  # noqa: ARG002 - the message may quote argv, so it is dropped
        raise ConfigError(_USAGE_ERROR)


def _reject_password_arg(argv: list[str]) -> None:
    for token in argv:
        if token == "--":
            return
        if token == "--password" or token.startswith("--password="):
            raise ConfigError(_PASSWORD_ARG_ERROR)


def _build_parser() -> argparse.ArgumentParser:
    parser = _QuietArgumentParser(
        prog="prod_smoke.py",
        allow_abbrev=False,
        description="Run authenticated read-only smoke checks against a Hestia server.",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Target Hestia base URL (defaults to HESTIA_SMOKE_URL).",
    )
    parser.add_argument(
        "--password-file",
        default=None,
        help="Path to a 0600/0400 file containing the smoke account password (overrides HESTIA_SMOKE_PASSWORD).",
    )
    parser.add_argument(
        "--expect-status",
        action="append",
        default=[],
        metavar="METHOD:PATH:CODE",
        help="Repeatable extra GET/HEAD status check (e.g. GET:/api/budget/payslips/detail:404).",
    )
    return parser


class _HelpExit(Exception):
    """Raised internally when argparse exits cleanly (e.g. --help)."""


def load_config(argv: list[str] | None, env: Mapping[str, str]) -> SmokeConfig:
    """Parse CLI arguments and environment variables into a validated SmokeConfig."""
    parser = _build_parser()
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    _reject_password_arg(raw_argv)
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        if exc.code == 0:
            raise _HelpExit() from exc
        raise ConfigError(_USAGE_ERROR) from exc

    base_url = _validate_base_url(args.base_url if args.base_url is not None else env.get("HESTIA_SMOKE_URL"))
    username = env.get("HESTIA_SMOKE_USER", "").strip()
    if not username:
        raise ConfigError("HESTIA_SMOKE_USER must be set and non-empty")

    if args.password_file is not None:
        password = _read_password_file(args.password_file)
    else:
        password = env.get("HESTIA_SMOKE_PASSWORD", "").rstrip("\r\n")
        if not password:
            raise ConfigError("password is required via HESTIA_SMOKE_PASSWORD or --password-file")

    extra_checks = tuple(_parse_expect_status(spec) for spec in args.expect_status)
    return SmokeConfig(
        base_url=base_url,
        username=username,
        password=password,
        extra_checks=extra_checks,
    )


def _request(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    method: str,
    path: str,
    *,
    json_payload: dict[str, object] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> HttpResult:
    url = f"{base_url}{path}"
    data: bytes | None = None
    headers: dict[str, str] = {}
    if json_payload is not None:
        data = json.dumps(json_payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = b"" if method == "HEAD" else resp.read()
            return HttpResult(status=resp.status, body=body)
    except urllib.error.HTTPError as exc:
        try:
            return HttpResult(status=exc.code, body=b"")
        finally:
            exc.close()
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
        return HttpResult(status=None, body=b"", error_tag="ERR")


def _record(
    out: TextIO,
    name: str,
    expected: int,
    actual: str,
    passed: bool,
    failures: list[str],
) -> None:
    verdict = "PASS" if passed else "FAIL"
    out.write(f"{verdict} {name} {expected} {actual}\n")
    if not passed:
        failures.append(name)


def _status_text(result: HttpResult) -> str:
    if result.status is None:
        return result.error_tag or "ERR"
    return str(result.status)


def _check_status(
    opener: urllib.request.OpenerDirector,
    config: SmokeConfig,
    out: TextIO,
    failures: list[str],
    *,
    name: str,
    method: str,
    path: str,
    expected: int,
) -> HttpResult:
    result = _request(opener, config.base_url, method, path, timeout=config.timeout)
    _record(out, name, expected, _status_text(result), result.status == expected, failures)
    return result


def _parse_json_object(body: bytes) -> dict[str, object] | None:
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def run_smoke(config: SmokeConfig, out: TextIO = sys.stdout) -> int:
    """Execute the anonymous, login, authenticated, and logout smoke checks."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),  # never route through env-configured proxies
        urllib.request.HTTPCookieProcessor(jar),
        _SameHostRedirectHandler(),
    )
    failures: list[str] = []

    _check_status(
        opener, config, out, failures,
        name="anon_auth_features", method="GET", path="/api/auth/features", expected=200,
    )
    _check_status(
        opener, config, out, failures,
        name="anon_discovery", method="GET", path="/api/discovery", expected=401,
    )
    _check_status(
        opener, config, out, failures,
        name="anon_whoami", method="GET", path="/api/whoami", expected=401,
    )
    _check_status(
        opener, config, out, failures,
        name="anon_budget_status", method="GET", path="/api/budget/status", expected=401,
    )

    session_possible = False
    try:
        login_res = _request(
            opener,
            config.base_url,
            "POST",
            "/api/login",
            json_payload={"user": config.username, "password": config.password},
            timeout=config.timeout,
        )
        # Any login attempt that could have created a session is followed by a logout, even when the
        # response body is malformed (still recorded as a login FAIL below).
        session_possible = login_res.status == 200 or len(jar) > 0
        login_ok = login_res.status == 200
        login_actual = _status_text(login_res)
        if login_ok:
            login_body = _parse_json_object(login_res.body)
            if login_body is None or login_body.get("ok") is not True:
                login_ok = False
                login_actual = "200(invalid-body)"
        _record(out, "login", 200, login_actual, login_ok, failures)

        if login_ok:
            whoami_res = _request(
                opener, config.base_url, "GET", "/api/whoami", timeout=config.timeout,
            )
            whoami_actual = _status_text(whoami_res)
            whoami_ok = whoami_res.status == 200
            if whoami_ok:
                whoami_body = _parse_json_object(whoami_res.body)
                if whoami_body is None:
                    whoami_ok = False
                    whoami_actual = "200(invalid-json)"
                elif whoami_body.get("user") != config.username:
                    whoami_ok = False
                    whoami_actual = "200(user-mismatch)"
                elif whoami_body.get("role") != SMOKE_ROLE:
                    # The dedicated smoke account must be a low-privilege viewer (#411).
                    whoami_ok = False
                    whoami_actual = "200(role-not-viewer)"
            _record(out, "whoami", 200, whoami_actual, whoami_ok, failures)

            _check_status(
                opener, config, out, failures,
                name="discovery", method="GET", path="/api/discovery", expected=200,
            )
            _check_status(
                opener, config, out, failures,
                name="me_capabilities", method="GET", path="/api/me/capabilities", expected=200,
            )
            for check in config.extra_checks:
                _check_status(
                    opener, config, out, failures,
                    name=check.name,
                    method=check.method,
                    path=check.path,
                    expected=check.expected_status,
                )
    finally:
        if session_possible:
            logout_res = _request(
                opener,
                config.base_url,
                "POST",
                "/api/logout",
                json_payload={},
                timeout=config.timeout,
            )
            _record(out, "logout", 200, _status_text(logout_res), logout_res.status == 200, failures)
            _check_status(
                opener, config, out, failures,
                name="post_logout_whoami", method="GET", path="/api/whoami", expected=401,
            )

    return _EXIT_PASS if not failures else _EXIT_FAIL


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entrypoint for prod_smoke.py."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    environ = os.environ if env is None else env
    try:
        with redirect_stdout(out), redirect_stderr(err):
            config = load_config(sys.argv[1:] if argv is None else argv, environ)
    except _HelpExit:
        return _EXIT_PASS
    except ConfigError as exc:
        err.write(f"config error: {exc}\n")
        return _EXIT_CONFIG
    try:
        return run_smoke(config, out=out)
    except Exception as exc:  # noqa: BLE001 - never print a traceback or message text (may hold secrets)
        out.write(f"FAIL internal {type(exc).__name__}\n")
        return _EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
