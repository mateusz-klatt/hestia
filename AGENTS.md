# AGENTS.md — Hestia

If `AGENTS.local.md` exists in the repository root, read it before anything else.

## Stack & Project Layout

- **Backend:** Python 3.14 (`Dockerfile`, `.github/workflows/ci.yml`), `aiohttp` HTTP/SSE web server (`hestia/web.py`, `hestia/budget/*_api.py`), Keemple proxy and standalone `0x7e` servers (`hestia/proxy.py`, `hestia/server.py`), Pydantic v2 public wire DTOs (`hestia/api_contract.py`), and SQLite persistence via SQLAlchemy 2.0 + Alembic migrations (`hestia/db.py`, `hestia/store_sql.py`, `hestia/migrations/`).
- **Clean-room core:** Keep the Keemple protocol/command/state codec (`hestia/protocol.py`, `hestia/commands.py`, `hestia/state.py`) pure-stdlib, first-party code derived solely from `docs/PROTOCOL.md`.
- **Frontend (`ui/`):** Strict TypeScript (`ui/tsconfig.json`: `strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`), React 19, Vite, ESLint, and Vitest (`ui/package.json`; CI and `Dockerfile` build on Node 22). Built into gitignored `ui/dist/`.
- **Localization (i18n):** Maintain all **45 BCP-47 locales** (`ui/src/i18n/index.ts`, `ui/src/i18n/locales/*.ts`, mirrored by `hestia/budget/i18n.py`, including RTL for `ar`, `fa`, `he`), verified for key parity, placeholder parity, CLDR plural categories, and explicit identical-string exceptions by `ui/src/i18n/catalogs.test.ts`.
- **Isolated `receipt-parser` service:** Hardened sidecar container (`Dockerfile` target `receipt-parser`, `docker-compose.yml` profile `receipt-parser`, `hestia/budget/gmail_worker.py`, hash-pinned `requirements-receipt-parser.txt`) running non-root (`1000:1000`) with `network_mode: none`, `read_only: true`, and `cap_drop: [ALL]` over a Unix socket for untrusted PDF/HTML parsing.
- **Coverage scope:** `.coveragerc` measures `source = hestia` with `branch = True` and `fail_under = 100`. `tools/` and `docs/` are excluded from Sonar analysis in `sonar-project.properties`.

## Build & Test Gates

- **Backend (stdlib `unittest` + 100% line & branch coverage):** Install `coverage`, `requirements.txt`, and `requirements-receipt-parser.txt`, then run:
  - `python -m coverage run -m unittest discover -s tests`
  - `python -m coverage report --fail-under=100`
  - **Python 3.14 `sysmon` fallback:** If local `coverage.py` under default `sys.monitoring` reports spurious or unrelated branch misses, re-run with `COVERAGE_CORE=ctrace`; GitHub CI is the authoritative reference.
  - Keep temporary virtualenvs and test-runner directories out of checkouts (`.gitignore` excludes `.tmp_pytest/`, `.pytest-runner/`, `.pytest-venv/`).
- **UI (`cd ui`):** Must pass `npm ci`, `npm run typecheck`, `npm run lint`, `npm run test`, and `npm run build` (matching `.github/workflows/ci.yml`).
- **File modes:** Keep tracked and changed repository files world-readable (`0644`, never `0600`) — `Dockerfile` copies `hestia/` and `ui/` and runs non-root (`USER 1000:1000`). Check with `find hestia ui/src -type f ! -perm -o=r` before committing or pushing. (Host-side runtime secret/config files outside the repo use `0400`/`0600` owned by UID `1000`.)

## Git, Worktrees & PR Discipline

- **`master` is PR-only** (protected by the `master` ruleset; auto-merge is disabled at the repository level). By agent policy, always squash-merge (even though GitHub allows merge/squash/rebase). Work in separate git worktrees/branches (one PR per topic) and remove worktrees and branches only after confirming `gh pr view <N> --json state` is `MERGED`.
- **Merge gates:**
  - CI checks (`.github/workflows/ci.yml`): `tests · 100% coverage · SonarCloud` (required by the `master` ruleset) and `ui · typecheck · lint · test · build`.
  - Quality Gate: `SonarCloud Code Analysis` passing (`0` new issues, 100% coverage on new code) and GitHub Code Quality error-free.
  - Cross-family review: an `APPROVE` verdict from a reviewer whose model family differs from the implementer's.
- **Merge command:** Squash merge pinned to the reviewed head SHA: `gh pr merge <N> --squash --match-head-commit <sha>`.
- **Commit trailers & PR footers:** Follow recent `git log` conventions: end commit messages with `Co-Authored-By:` (and `Claude-Session:` when applicable), and keep PR descriptions concise (summary, contract/migration impact, verification).

## OpenAPI Contract & Client Compatibility

- **Single source of truth:** `hestia/api_contract.py` (Pydantic v2) generates `docs/api/openapi.json` (OpenAPI 3.1), from which `ui/src/api/openapi.ts` is generated. After any contract model change, regenerate both artifacts and verify the binding tests:
  - `python -m hestia.api_contract`
  - `(cd ui && npm run gen:types)`
  - `python -m unittest discover -s tests -p test_api_contract.py`
- **Additive-only evolution:** Preserve backward compatibility for deployed and pinned clients (including the native iOS client Vesta). Prefer additive optional fields or new endpoints for new wire shapes rather than mutating existing ones.
- **Strict requests, tolerant responses:** Request DTOs (`_STRICT`) stay strict and pinned to the authoritative runtime validators; response models (`_READ`) forbid unknown keys in Python tests to catch backend drift while `_make_responses_tolerant` strips `additionalProperties: false` from emitted OpenAPI schemas so clients remain tolerant readers. (`sonar-project.properties` ignores `python:S5890` on `hestia/api_contract.py` for omittable non-null `_OMIT` sentinel defaults.)
- **Contract version bumps & negotiation:** Bump `CONTRACT_VERSION` in `hestia/api_contract.py` whenever the wire shape changes, gate opt-in additive fields/behaviour behind `X-Hestia-Contract-Version` (and `contract_version` query on SSE where applicable), and keep backward-compatibility snapshot assertions in `tests/test_api_contract.py` passing.
- **Database migrations:** Schema changes require sequential Alembic migrations under `hestia/migrations/versions/` (applied programmatically at startup) with migration tests.

## Privacy, Test Data & Repository Hygiene

- **Synthetic test data only:** Never include real personal, household, or financial data, real names/merchants/amounts/account numbers, real hostnames/IPs/paths/emails, credentials, or tokens in code, tests, fixtures, docs, logs, or PR text. Use synthetic domains (`*.example.test`, `hestia.example`), synthetic IDs/checksums, and isolated temporary SQLite databases.
- **English-only repository content:** Write code, comments, commit messages, docs, and PR/issue text in English (aside from intentional UI localization catalogs under `ui/src/i18n/locales/` and documented locale-specific parser fixtures/patterns).
- **No secrets or runtime state:** Never commit `.env`, `docker-compose.override.yml`, `data/`, `registry.json`, `automations.json`, packet captures (`*.pcap*`), `AGENTS.local.md`, or credentials.

## Releases

- Pushing a version tag (`v*`) triggers `.github/workflows/release.yml`, which re-runs the Python 3.14 + 100% coverage gate before building and pushing the multi-stage container image. Tag a release only after all applicable release gates pass.
