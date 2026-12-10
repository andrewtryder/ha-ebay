# Development environment

This repository includes a devcontainer and two Home Assistant test modes.
The integration targets Home Assistant `2026.11.0+` (primary development baseline `2026.12.1`).

## Open the devcontainer

Open the repository in VS Code and choose **Dev Containers: Reopen in Container**.

The devcontainer includes:

- Python 3.14
- uv for project dependency management
- Docker-in-Docker
- GitHub CLI
- pytest
- ruff
- pytest-homeassistant
- Pillow for generating brand assets

## Local Python 3.14 environment with uv

The repository targets Python 3.14, matching CI, the devcontainer, and Home
Assistant `2026.11.0+` (requires Python `>=3.14.2`).

Install and synchronize dependencies using `uv`:

```bash
uv sync --locked
uv run --locked pre-commit install --hook-types pre-commit --hook-types pre-push
```

Install the git hooks so every commit runs fast lint/file checks and every push
runs pytest (including the coverage floor from `pyproject.toml`):

```bash
uv run --locked pre-commit run --all-files
uv run --locked pre-commit run --all-files --hook-stage pre-push
```

The portfolio standard validation interface executes the entire local test, linting, and hygiene contract:

```bash
./scripts/validate-local.sh
```

Or run individual verification commands:

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q
uv run --locked python -m compileall custom_components scripts tests
```

Platforms under test include `sensor`, `binary_sensor`, `event`, `calendar`, and `button`.

`pyproject.toml` enables statement **and branch** coverage for `custom_components/ebay`.
`--cov-fail-under` is a combined TOTAL floor (currently 90%). Raise it gradually
toward **95%** on the ladder **84 → 85 → 90 → 95**, preferring new tests that
exercise config-flow, OAuth, pagination, partial-failure, and transition-event
branches. The pre-push hook fails the push if coverage drops below the floor.

CI runs `pre-commit run --all-files` plus `ruff check`, `ruff format --check`,
`compileall`, and `pytest` with branch coverage on Python 3.14 against the
pinned primary Home Assistant `2026.12.1` environment (`uv.lock`), plus a
minimum-version test job against Home Assistant `2026.11.0` (`hacs.json`).

### Conventional commits and Release Please

Pull request titles drive Release Please changelog categories:

- Use `feat:` for new platforms or public user-facing behavior (minor bump, Features).
- Use `fix:` for bug fixes only (patch bump, Bug Fixes).
- Use `docs:`, `test:`, `chore:`, or `ci:` for non-user-facing work.

## Fast source-mounted Home Assistant test

This starts Home Assistant and mounts the local integration directly into `/config/custom_components/ebay`.

```bash
.devcontainer/start-ha-source.sh
```

Open:

```text
http://localhost:8123
```

This mode is best for day-to-day integration development. It does not test the HACS installation path.

### Automatic OAuth callback test

The primary OAuth path should work through Home Assistant's normal external
callback redirect:

```text
https://my.home-assistant.io/redirect/oauth
```

1. Start source-mounted Home Assistant with `.devcontainer/start-ha-source.sh`.
2. Open `http://localhost:8123` and complete onboarding if needed.
3. Go to **Settings -> Devices & services -> Add integration -> eBay**.
4. Choose **Automatic callback - Recommended**.
5. Copy the callback URL shown by the eBay setup flow.
6. In the eBay Developer Program application keys page, open or create an OAuth redirect URL.
7. Set both Auth Accepted URL and Auth Declined URL to the copied callback URL.
8. Save the redirect configuration and copy the generated RuName.
9. Enter the matching production or sandbox App ID / Client ID, Cert ID / Client secret, RuName, environment, and Site ID in Home Assistant.
10. Continue to eBay authorization from Home Assistant.
11. Approve access with the regular eBay account to monitor.
12. Confirm the browser returns to the dev Home Assistant instance, the config entry is created, and the first refresh succeeds.

No Cloudflare tunnel, public Home Assistant URL, SSH access, or port forwarding
is required for this primary test path.

### Manual OAuth fallback test

To test the advanced fallback, start adding eBay again with a separate eBay
developer app credential set, choose manual authorization, open the consent URL
shown by Home Assistant, approve access at eBay, and paste either the final
callback URL or the authorization code into the setup flow. Prefer pasting the
full callback URL when available so OAuth state validation is exercised.

## HACS custom-repository installation test

This starts Home Assistant without mounting the local integration, installs HACS into the dev config volume, and lets you test the user-facing HACS install path.

The dev Home Assistant image is pinned to `2026.12.1` to match the primary development baseline in `pyproject.toml` (`hacs.json` minimum is `2026.11.0`).

```bash
.devcontainer/start-ha-hacs.sh
```

Then:

1. Complete Home Assistant onboarding.
2. Go to **Settings -> Devices & services -> Add integration -> HACS**.
3. Complete HACS setup.
4. Open HACS.
5. Add a custom repository:
   - Repository: `https://github.com/andrewtryder/ha-ebay`
   - Category: `Integration`
6. Download the eBay integration.
7. Restart Home Assistant.
8. Add the eBay integration from **Settings -> Devices & services**.

### HACS troubleshooting

If adding HACS shows:

```text
Config flow could not be loaded: {"message":"Invalid handler specified"}
```

that usually means the HACS package is missing or failed to import. Check the container logs:

```bash
docker logs ha-ebay-homeassistant 2>&1 | rg hacs
```

Verify the install files exist on the host:

```bash
ls .devcontainer/ha-config/custom_components/hacs/manifest.json
ls .devcontainer/ha-config/custom_components/hacs/__init__.py
```

If those files are missing, or `home-assistant_v2.db` is `0` bytes with recorder errors in the logs, reset the dev config and rerun the script:

```bash
.devcontainer/stop-ha.sh
rm -rf .devcontainer/ha-config/*
.devcontainer/start-ha-hacs.sh
```

After Home Assistant restarts, hard-refresh the browser before adding the HACS integration.

## Stop Home Assistant

```bash
.devcontainer/stop-ha.sh
```

## Notes

The HACS test mode needs the GitHub repository to be public, or HACS needs access to the private repository through a configured GitHub token.

## Manual Live-Validation Checklist

Before cutting a major or minor release, perform this minimal smoke test on a live or disposable Home Assistant instance:

1. **Guided BYO OAuth Onboarding**:
   - Complete setup via both Automatic Callback and Manual Authorization fallback.
   - Verify keyset validation rejects malformed App IDs or whitespace.
2. **Account Identity & Multi-Account**:
   - Verify unique ID assignment (`{environment}_{account_id}`).
   - Attempt onboarding the same account a second time to verify duplicate rejection.
   - Onboard a second distinct account sharing the same keyset to verify cross-account isolation.
3. **Core Buying & Selling**:
   - Verify watched items and bidding entities populate with correct states and attributes.
   - Verify active seller listings and order counts.
4. **Lifecycle & State Restoration**:
   - Reload the integration entry and restart Home Assistant.
   - Verify entity unique IDs remain unchanged and state machine restores seamlessly.
5. **Diagnostics & Privacy Audit**:
   - Download the integration diagnostics JSON from Home Assistant.
   - Verify that all OAuth client secrets, refresh tokens, auth codes, and buyer postal addresses are fully redacted.

## Opt-in live parity validation

To compare Trading XML and modern GraphQL/REST payloads in memory against an authorized developer test account (never executed in pytest or CI):

```bash
uv run --locked python scripts/validate_modern_parity.py --dry-run
```

See the [live verification runbook](modern-api-live-verification.md) for credentials, commands, and parity gates.
