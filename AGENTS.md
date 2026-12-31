If `AGENTS.local.md` exists in the repository root, read it before anything else.

# AGENTS.md — Hestia

## Stack & Project Layout

- **Backend:** Python 3.14 (`Dockerfile`, `.github/workflows/ci.yml`), `aiohttp` HTTP/SSE web server (`hestia/web.py`, `hestia/budget/*_api.py`), Keemple proxy and standalone `0x7e` servers (`hestia/proxy.py`, `hestia/server.py`), Pydantic v2 public wire DTOs (`hestia/api_contract.py`), and SQLite persistence via SQLAlchemy 2.0 + Alembic migrations (`hestia/db.py`, `hestia/store_sql.py`, `hestia/migrations/`).
- **Clean-room core:** Keep the Keemple protocol/command/state codec (`hestia/protocol.py`, `hestia/commands.py`, `hestia/state.py`) pure-stdlib, first-party code derived solely from `docs/PROTOCOL.md`.
- **Frontend (`ui/`):** Strict TypeScript (`ui/tsconfig.json`: `strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`), React 19, Vite, ESLint, and Vitest (`ui/package.json`; CI and `Dockerfile` build on Node 22). Built into gitignored `ui/dist/`.
- **Localization (i18n):** Maintain all **45 BCP-47 locales** (`ui/src/i18n/index.ts`, `ui/src/i18n/locales/*.ts`, mirrored by `hestia/budget/i18n.py`, including RTL for `ar`, `fa`, `he`), verified by `ui/src/i18n/catalogs.test.ts` for key/placeholder parity (aside from explicitly listed English-fallback keys), CLDR plural categories, and explicit identical-string exceptions.
- **Isolated `receipt-parser` service:** Hardened sidecar container (`Dockerfile` target `receipt-parser`, `docker-compose.yml` profile `receipt-parser`, `hestia/budget/gmail_worker.py`, hash-pinned `requirements-receipt-parser.txt`) running non-root (`1000:1000`) with `network_mode: none`, `read_only: true`, and `cap_drop: [ALL]` over a Unix socket for untrusted PDF/HTML parsing.
- **Coverage scope:** `.coveragerc` measures `source = hestia` with `branch = True` and `fail_under = 100`. `tools/` and `docs/` are excluded from Sonar analysis in `sonar-project.properties`.

## Build & Test Gates

- **Backend (CPython 3.14 on Linux `x86_64`/`aarch64` for the full gate — `requirements-receipt-parser.txt` pins Linux wheels with `--require-hashes --only-binary=:all:`):**
  - Install dependencies as in `.github/workflows/ci.yml`:
    - `python -m pip install --upgrade coverage`
    - `python -m pip install -r requirements.txt`
    - `python -m pip install -r requirements-receipt-parser.txt`
  - Run stdlib `unittest` with the **100% line & branch coverage** gate:
    - `python -m coverage run -m unittest discover -s tests`
    - `python -m coverage report --fail-under=100`
  - **Python 3.14 `sysmon` fallback:** If local `coverage.py` under default `sys.monitoring` reports spurious or unrelated branch misses, run the measurement step with `COVERAGE_CORE=ctrace python -m coverage run -m unittest discover -s tests` before `python -m coverage report --fail-under=100`; GitHub CI is the authoritative reference.
  - Keep temporary virtualenvs and test-runner directories out of checkouts (`.gitignore` excludes `.tmp_pytest/`, `.pytest-runner/`, `.pytest-venv/`).
- **UI (`cd ui`):** Must pass `npm ci`, `npm run typecheck`, `npm run lint`, `npm run test`, and `npm run build` (matching `.github/workflows/ci.yml`).
- **File modes:** Use mode `0644` by default for non-executable tracked and changed files (`0755` only for intentional executables, never `0600`) — `Dockerfile` copies `hestia/`, `tools/klima.ir`, and root build inputs (and builds `ui/` in `ui-build`, copying `ui/dist/` into the runtime image) for a non-root (`USER 1000:1000`) container. Before committing or pushing, verify tracked and new non-ignored files with `git ls-files -co --exclude-standard -z | xargs -0 sh -c 'rc=0; for f do if [ -f "$f" ] && [ ! -L "$f" ]; then if [ -x "$f" ]; then exp=0755; else exp=0644; fi; if [ -n "$(find "./$f" -prune ! -perm "$exp")" ]; then printf "%s\n" "$f"; rc=1; fi; fi; done; exit "$rc"' _` (must exit `0` with no output). (Host-side runtime secret/config files outside the repo use `0400`/`0600` owned by UID `1000`.)

## Git, Worktrees & PR Discipline

- **`master` is PR-only** (protected by the `master` ruleset; auto-merge is disabled at the repository level). By agent policy, always squash-merge (even though GitHub allows merge/squash/rebase). Work in separate git worktrees/branches (one PR per topic) and remove worktrees and branches only after confirming `gh pr view <N> --json state` is `MERGED`.
- **Unfinished work stays on GitHub:** another agent, possibly from another model family, must be able to take over without your machine, memory or chat history. Check work in progress against the privacy rules below, then push it to its remote branch; never keep it only in a local branch, stash or archive. Record in its PR or issue (open a draft PR if there is neither) what the branch is for, its state and what is left. As the only exception to the `MERGED` rule above, delete an unmerged branch when its content is already on `master` or was done another way, and name the PR that did it in the branch's PR or issue. The handover issue #532 lists all unfinished branches, pending audits and decisions.
- **Merge gates:**
  - CI checks (`.github/workflows/ci.yml`): `tests · 100% coverage · SonarCloud` (required by the `master` ruleset) and `ui · typecheck · lint · test · build`.
  - Quality Gate: `SonarCloud Code Analysis` Quality Gate passing (configured for >=80% new-code coverage and quality ratings) and GitHub Code Quality error-free; by stricter agent policy, also require `0` new Sonar issues and 100% coverage on new code.
  - Cross-family review: an `APPROVE` verdict from a reviewer whose model family differs from the implementer's.
  - Exception: minor and patch updates by Dependabot merge by themselves after green CI and Quality Gate, without a review (`docs/DEPENDENCIES.md`).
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
- **English-only repository content:** Write code, comments, commit messages, docs, and PR/issue text in English (aside from intentional UI localization catalogs and guides under `ui/src/i18n/`, such as `ui/src/i18n/locales/` and `ui/src/i18n/glossary.md`, plus documented locale-specific parser fixtures/patterns).
- **No secrets or runtime state:** Never commit `.env`, `docker-compose.override.yml`, `data/`, `registry.json`, `automations.json`, packet captures (`*.pcap*`, `captures/`, `flows/`), `AGENTS.local.md`, or credentials.

## Releases

- Pushing a version tag (`v*`) triggers `.github/workflows/release.yml`, which re-runs the Python 3.14 + 100% coverage gate before building and pushing the multi-stage container image. Tag a release only after all applicable release gates pass.
