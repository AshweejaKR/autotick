# Broker API request/response logs

Implemented on `fix/december-order-safety`. Do not deploy before the maintenance branch's verification gate.

## Profiles

The broker API logger is independent of the regular AutoTick log level. A session selects exactly **one** profile at startup; changing profile requires restart.

| Feature | Production (default) | Local debug |
| --- | --- | --- |
| File | `broker_api_<timestamp>_<pid>_<id>.log` | `broker_api_debug_<timestamp>_<pid>_<id>.log` |
| Errors, exceptions, rejections | Every attempt | Every attempt |
| Place/modify/cancel, positions, holdings, funds, margin, charges | Every attempt | Every permitted attempt |
| Successful LTP | Every 50th invocation, across all symbols | Every invocation |
| Other APIs | First eligible success then time interval | Every invocation |
| HTTP headers | Not persisted | Requests-visible request and response headers |
| HTTP body | Sanitized structured JSON, if available | Full available body by default; UTF-8 or base64 |
| Authentication secrets | Redacted, including authentication inputs and account identity | **Actual keys, JWT, refresh/feed tokens, passwords, OTPs, cookies and other sensitive values are recorded** |
| Environment | All supported trading modes | Explicit local/test environment, never Live or real order writes |

**Security:** Debug files contain working broker credentials and private account data.
Use a trusted private local machine. Never share debug logs with ChatGPT, attach
them to an issue, sync them to cloud drives, or upload them to EC2. Keep the
ordinary application log sanitized. If a debug file was exposed, revoke relevant
sessions and rotate exposed credentials. The earlier shared broker error
contained a key; rotate it separately.

Local debug requires both the configured mode and `AUTOTICK_ENV=local` or
`AUTOTICK_ENV=test`. It is rejected in Live mode even if the variable is set.
Do not set this variable on EC2. This is a deployment configuration guard, not
automatic machine detection. An application DEBUG log level alone does not
enable raw capture. Paper uses real broker market data but simulated execution;
no real broker order is permitted through a debug session.

## Production configuration

Existing configurations use production by default. In default.yaml, the
`logging.broker_api` section explicitly specifies the production defaults.
Files are saved beside the regular application log (paths are resolved relative
to the selected configuration file).

- `mode: production`
- `enabled: true`
- `ltp_every: 50` (failed attempts count, always recorded; no duplicate at 50)
- `default_interval_s: 300`
- `intervals_s`: orderBook/tradeBook = 60; getCandleData/searchScrip = 300;
  getProfile = 900. All other endpoints use the default interval.
- `max_bytes: 20971520` (20 MiB rotation), `backup_count: 5`
- `debug_retention_days: 3`; `debug_max_body_bytes: 0` (unlimited in local debug)

Login, refresh, logout and instrument-master downloads are always audited.
Production authentication records contain status/error metadata only.
Production instrument-master records contain counts and size metadata instead of
the entire download. Unknown endpoints use an interval; errors bypass every
interval. Counters reset on a new session and survive reconnect in the same
session. No extra requests are issued merely to produce logs.

## Local setup (Windows PowerShell)

Both profiles use the same `autotick/config/default.yaml`. No separate debug
example or additional YAML file is required. Edit these existing settings
locally; do not commit local-debug configuration changes:

| Setting | Production (default) | Local debug |
| --- | --- | --- |
| `mode` (trading) | `live` (or `paper`) | `paper` |
| `logging.broker_api.mode` | `production` | `local_debug` |
| `persistence.state_path` | `state/swing_default.db` | `state/swing_debug.db` |
| `reports.output_dir` | `reports` | `reports/debug` |
| `logging.log_file` | `logs/autotick.log` | `logs/autotick_debug.log` |
| `logging.level` | `INFO` | `DEBUG` (optional) |

Use the separate state, report and log paths in debug to avoid mixing local
test data with production. Ensure local watchlist and credentials already exist;
never overwrite them. If the ignored `swing_watchlist.csv` is absent, copy the
tracked example CSV first.

From the repository root, set the environment marker and start:

    $env:AUTOTICK_ENV = "local"
    python -m autotick.main

After local testing, stop the process, restore the desired production settings
above, and remove the environment marker:

    Remove-Item Env:AUTOTICK_ENV

Production uses the same command without the local environment marker. Do not
switch trading mode to Live unless real order execution is intended. Never
share raw debug logs.

The standalone watchlist tool and manual provider check accept the same
environment marker plus an explicit `AUTOTICK_BROKER_API_MODE=local_debug`;
their normal default is production. The provider check must keep
`PLACE_LIVE_ORDERS = False` for local debug.

    $env:AUTOTICK_ENV = "local"
    $env:AUTOTICK_BROKER_API_MODE = "local_debug"
    python -m autotick.swing_watchlist_tool

Remove both environment variables after use. Keep EC2 configured for production.

## Record contents and limits

Structured JSON lines include IST timestamp, operation, attempt/count,
correlation ID, timing, classification, request, broker response, error code,
broker message, exception, HTTP status and response-availability indicator.
The SDK's login may call getProfile internally; both HTTP exchanges appear
under the login's correlation ID. Error responses discarded by SmartAPI remain
available from the captured transport whenever present.

Local debug captures credentials, request/response metadata and the actual
entity body exposed by Requests, not encrypted TLS packets or byte-for-byte
HTTP framing. Redirects are captured when Requests exposes them. Where no
response arrives, the response is explicitly marked unavailable. Production
omits unstructured HTTP bodies that cannot be safely parsed and records their
size. The public instrument-master download may not expose request headers.
Set a positive debug body-size ceiling to truncate exceptionally large bodies;
zero is unlimited, so a single record may exceed the configured rotation size.

API files are isolated from normal logging, and unsafe SmartAPI/logzero duplicate
output is disabled. Files use owner-only permissions on POSIX; Windows
attempts to apply a current-user-only ACL before writing and fails debug
initialization if permissions cannot be applied. Debug logs older than the
configured retention are pruned only on debug startup and only if their names
exactly match the debug log pattern. Production/application logs are not pruned
by this feature. Rotated API logs and local YAML overrides are Git-ignored.

## Verification

The tests use the installed SmartAPI Python SDK and mocked Requests transport,
so no real broker requests, account credentials, or orders are needed. Covered:
AB4036, SDK-discarded response, count/interval sampling, retries, adapter
decoding failures, authentication secret redaction/raw local-debug capture,
profile guards, rotation, log permissions, and application log masking.

The HTTP capture wrapper is scoped to an active audited API call; unrelated
Requests traffic is not logged. Audit errors do not reissue requests or
replace a broker outcome. SmartAPI 1.5.5 was used for offline testing.
Actual Windows ACL behavior and EC2/runtime behavior require deployment-side
verification; no real account testing or Live deployment was performed.
