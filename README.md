# bt_api_aliceblue

Official **Aliceblue ANT A3 Open API V2** (`ALICEBLUE___STK`) L1 venue provider for `bt_api` (`bt_api_base>=1.0.0,<2.0.0`, Python `>=3.11`, `src/` layout).

## Highlights

- **Single `bt_api.providers` Entry Point**: Exposes `aliceblue = "bt_api_aliceblue.manifest:build_manifest"` returning a frozen `VenuePluginManifest` (`schema_version="1.0"`, zero reverse `bt_api_py` imports).
- **Strict Environment Isolation**:
  - `live` (`venue_live`): Targets `https://a3.aliceblueonline.com` (requires `options["allow_production_write"] = "true"` for real network writes).
  - `paper` (`local_paper`): Aliceblue offers **no public retail sandbox/paper REST host**; `paper` uses an isolated local INR paper ledger (`https://paper-aliceblue.example`, every snapshot marked `simulated=True`, resting `LIMIT` orders remain `OPEN` until crossed) and is strictly blocked from all live `*.aliceblueonline.com` hosts.
  - `sandbox` (`venue_sandbox`): Requires an explicit non-live `custom_rest_url` (e.g. authorized vendor UAT or mock server) and fails closed if pointed at live hosts.
- **Official ANT A3 OD V1 Auth & WebSockets**:
  - SSO Redirect (`https://ant.aliceblueonline.com/?appcode=<appCode>`) -> `SHA-256(userId + authCode + apiSecret)` session exchange (`POST /open-api/od/v1/vendor/getUserDetails`) -> `Authorization: Bearer <userSession>` RS256 JWT.
  - NorenWS Market/5-Level Depth framing (`wss://ws1.aliceblueonline.com/NorenWS`, double-SHA256 `susertoken`, 50s heartbeat) & Order Status Feed WS (`wss://a3.aliceblueonline.com/open-api/order-notify/websocket`, 60s heartbeat).
- **Honest Capabilities & Write Safety**:
  - `place_order` returns `OrderLifecycleStatus.SUBMITTED` (`filled_quantity=0`), never fake `FILLED`.
  - Single-attempt `WriteAdmissionGrant.consume()`, `EXECUTION_UNKNOWN` on post-wire timeouts/HTTP 5xx/`EC003` (never retried), SEBI April 2026 Market-Order safeguard, and `EC097` static-IP error mapping.
  - Excludes `cancel_all` from `manifest.capabilities` (no bulk cancel endpoint in official docs) and refuses fabricated REST 5-level depth.

## Verification

```bash
pytest -W error::ResourceWarning tests/ -v
ruff check src tests
mypy --config-file pyproject.toml src/bt_api_aliceblue tests
```
