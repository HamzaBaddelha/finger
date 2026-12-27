# Jisr attendance workspace

A Python 3.12 service and private web dashboard for connecting up to **100 people** to scheduled Jisr attendance imports. Check-in is **09:30 AM**, check-out is **06:00 PM**, **Saturday through Thursday**, in **Riyadh time (UTC+03:00)**. Friday is skipped.

## Connect people in the website

1. Unlock the workspace with the server's `ADMIN_SECRET` access key.
2. Enter the person's **full name**, **email**, **Jisr employee ID/number**, and **Iqama ID**.
3. Click **Connect**. The server checks all four fields against the **same active Jisr employee**, then saves the verified connection in Redis.
4. Success shows **Connected successfully**; reconnecting an existing record shows **Already connected successfully**. Missing configuration, mismatched details, Jisr failures, or storage failures show errors instead.
5. Add another person using the same form. Connections survive page refreshes and deployments. Disconnect a person to stop future scheduled attempts.

Email may match the work email (`email`) or `personal_email` in Jisr. The Jisr ID is the employee `code`, preserving leading zeros; it is separate from the Iqama (`document_number`) and internal UUID. Name matching supports English or Arabic names, letter case and extra whitespace. Iqama must contain 10 digits and match exactly. There is no fuzzy identity matching.

**Connect verifies and saves a person; it does not punch immediately.** The next eligible scheduled job uses the connection. In dry-run mode, the dashboard explicitly states that live punches are disabled. The list shows each person's last attempt; `accepted` means queued by Jisr, not final attendance confirmation.

The full Iqama number is used only for verification and is never stored or returned. Only its last four digits are kept. Names and emails are stored in the private Redis registry. Management endpoints require an HttpOnly session cookie; access keys are not saved in browser storage. Changing `ADMIN_SECRET` invalidates existing sessions. Sessions expire after eight hours.

## Configure the server

```powershell
python -m scripts.setup
```

This creates an ignored `.env.local` with separate random `ADMIN_SECRET` and `CRON_SECRET` values. It does not overwrite an existing file. For an existing installation, add `ADMIN_SECRET` manually using a new random value:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Copy the values into **Vercel Production Environment Variables**, then redeploy. `.env.local` is excluded from Git and Vercel uploads.

| Variable | Purpose |
| --- | --- |
| `ADMIN_SECRET` | Private dashboard access key, at least 32 printable characters; different from the cron secret. |
| `CRON_SECRET` | Separate random secret authorizing the two Vercel cron routes. |
| `JISR_BASE_URL` | Defaults to `https://apis.jisr.net/api`, the official OpenAPI server. Override if Jisr assigns another supported address to your tenant. |
| `JISR_SLUG` | Organization slug. |
| `JISR_API_KEY`, `JISR_API_SECRET` | Scoped organization credentials. |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` | HTTPS REST credentials for persistent connections, sessions and duplicate prevention. Vercel Marketplace's `KV_REST_API_URL` and `KV_REST_API_TOKEN` pair is also supported. |
| `JISR_TERMINAL_SN` | Serial assigned/accepted for this software attendance source. |
| `JISR_SOFTWARE_SOURCE_CONFIRMED` | Set `true` after confirming that Jisr accepts this software source. |
| `DRY_RUN` | Defaults to `true`. Set `false` to enable live scheduled submissions once configured. |
| `AGENT_ENABLED` | Defaults to `true`. Set `false` to pause attendance automation. |
| `SKIP_DATES` | Extra days off as comma-separated Riyadh dates, such as `2027-01-03,2027-01-04`. |

Dashboard access requires the admin key and Redis. **Connect additionally requires Jisr API access.** The app cannot report a successful connection while these services are missing. API secrets remain on the server.

For Upstash installed through Vercel Marketplace, use its managed `KV_REST_API_URL` and `KV_REST_API_TOKEN` variables directly so credential rotation remains managed by the integration. Leave both `UPSTASH_REDIS_REST_*` variables absent or empty. If either explicit Upstash value is nonempty, the app selects that pair and requires both values; it never mixes a URL and token from different pairs. The read-only `KV_REST_API_READ_ONLY_TOKEN` is not used because sessions and saved connections require writes.

### Fix the workspace access-key error

If the login form says `Set ADMIN_SECRET to a random access key of at least 32 characters`, the deployed server needs configuration. Changing what you type into the form cannot fix a missing server setting.

1. Open `.env.local` created by `python -m scripts.setup` and copy the value after `ADMIN_SECRET=`.
2. In the Vercel project serving this workspace, open **Settings → Environment Variables**. Set `ADMIN_SECRET` to that value for **Production**. Connect an Upstash database through Marketplace or add its REST URL and write token as described above; the workspace stores login sessions in Redis.
3. Redeploy the project so the new environment variables take effect.
4. Paste the same `ADMIN_SECRET` value into **Workspace access key** and click **Open workspace**. Paste only the value, without `ADMIN_SECRET=` or quotation marks.

The Jisr API key and API secret belong in `JISR_API_KEY` and `JISR_API_SECRET` on the server. They are separate from the workspace access key. Never commit `.env.local` or any of these secret values. A Git push updates code; it does not upload `.env.local` or configure Vercel environment variables.

### Test the Jisr connection

Set `JISR_SLUG` to the organization's Jisr subdomain. `JISR_BASE_URL` defaults to `https://apis.jisr.net/api`; use an explicit override if Jisr assigns a different supported endpoint to your tenant. Supply the API key and secret in `.env.local` or your shell, then run:

```powershell
python -m scripts.check_jisr
```

This authenticates against Jisr and reads the active employee directory using the application's adapter. Success prints only the employee count. Missing configuration, rejected credentials, insufficient employee-list permissions and upstream failures return a nonzero exit code. Tokens and employee details are never printed. The check does not submit attendance or verify attendance-write permissions, Redis, or the deployed workspace. Use `--env-file PATH` for a different local configuration file; existing shell variables take precedence.

The previous single-person `EMPLOYEE_FULL_NAME` / `JISR_EMPLOYEE_CODE` settings are now optional legacy CLI diagnostics. **Scheduled jobs use only people connected through the website.** Existing installations must connect their people in the new dashboard.

## Jisr integration requirements

A Jisr administrator must supply an API key with employee-list and attendance-log permissions. See the [Jisr API setup guide](https://jisr.zendesk.com/hc/en-sa/articles/15530621047825-Open-APIs-for-Integrating-with-Jisr).

The [official Jisr specification](https://openapi.jisr.net/index.html) documents attendance **imports** with a source/device serial, source event ID, employee code and timestamp. It does not document separate employee check-in/check-out APIs or guarantee support for unattended software-generated punches. Confirm software-source compatibility and the assigned source serial with Jisr before enabling live submissions. Jisr's shift rules determine how the raw events are classified.

The app defaults to `https://apis.jisr.net/api`, the official specification's `servers` URL. Authentication and active-employee reads were verified against this endpoint on 27 December 2026. For a tenant assigned the Saudi-hosted endpoint, explicitly set `JISR_BASE_URL=https://api.jisr.net.sa/api`. The older documented `https://api.jisr.net` remains allowed for existing configurations, but failed DNS resolution during that verification. Confirm your tenant's assigned endpoint; these addresses are not assumed interchangeable. [Detailed API notes](docs/research/jisr-api-notes.md).

## Vercel deployment

Use framework **Other**, project root this folder, Python **3.12**, and the repository's `vercel.json`. Static output is restricted to `public/`; shared Python modules are not served as static files. The API files use Vercel's supported [file-based Python runtime](https://vercel.com/docs/functions/runtimes/python/api-directory). No third-party runtime packages are required.

| Route | Riyadh time | UTC cron |
| --- | --- | --- |
| `/api/check_in` | 09:30 | `30 6 * * 0-4,6` |
| `/api/check_out` | 18:00 | `0 15 * * 0-4,6` |

**Vercel Pro or Enterprise is needed for minute-level scheduling.** Hobby runs within the scheduled UTC hour and cannot reliably meet these times. Cron delivery is best effort, and this app skips calls outside the two-minute window beginning at each intended time. [Plan limits](https://vercel.com/docs/cron-jobs/usage-and-pricing).

```powershell
python -m unittest discover -s tests -v
python -m scripts.check_deployment
python -m scripts.check_deployment --live
```

The checker validates local files and configuration; `--live` also checks server settings from `.env.local` and your shell. It does not authenticate against Jisr or perform a Vercel build. Once authenticated and linked to the correct Vercel project, a real build/deploy can use:

```powershell
npx vercel@latest pull --environment=production
npx vercel@latest build --prod
npx vercel@latest deploy --prebuilt --prod
```

Start in dry-run mode, connect and verify people, inspect production cron registration and logs, then configure live mode and redeploy. Vercel sets `VERCEL_ENV=production` automatically. Preview/local environments cannot send live scheduled punches. Automated unit tests use mocks; run `python -m scripts.check_jisr` with each deployment's configuration to verify its actual authentication and employee-list access. A successful connection check does not verify attendance writes or the deployed workspace.

For local website development with your configured APIs:

```powershell
python -m scripts.dev_server
```

Open `http://127.0.0.1:8765`. This serves the dashboard and management APIs; it does not run cron jobs. `python -m scripts.demo` previews the schedule offline without API calls.

## Reliability and processing status

- Each scheduled run reads saved people and fetches the active employee directory once. Saved name, email, employee code and UUID must still match. A mismatch blocks that person while other verified people can proceed.
- The verified batch is reserved atomically in Redis, then sent to Jisr in one request (at most 100 punches). A durable counter assigns unique source IDs across people. Each employee/date/action has a seven-day duplicate reservation, compatible with previous single-person reservations.
- Reservations are never automatically released after a timeout: Jisr may have received the request even if its response was lost. These outcomes are shown as unknown. A crash before sending can cause a missed event. This is duplicate suppression, not a guarantee of exactly-once attendance.
- Use a durable Redis database with eviction disabled. Do not reset its source counter, delete active reservations, or move an active integration to an empty database without reconciliation.
- A disconnected person is excluded from future reservations. An already in-flight request can still finish. Disconnecting does not cancel a punch already received by Jisr.
- Friday and `SKIP_DATES` are skipped. Holidays and approved leave are not synchronized automatically. Actual invocation timestamps are used; late calls are not backdated.
- Vercel may miss or duplicate runs and does not retry failed cron calls. Inspect runtime logs and Jisr around both scheduled times. Queued acceptance is not proof of final shift classification.

Inspect asynchronous results for a connected person using the source IDs stored for that day:

```powershell
python -m scripts.verify_attendance --employee-code 00123 --date 2026-12-26
```

`not_submitted`, `not_found_or_pending`, and `_source_unverified` are inconclusive about final attendance. The last means the API did not return enough source information to identify the record conclusively. Confirm the final local time and check-in/out classification in Jisr. Public documentation does not fully specify rate quotas, token lifetime, timezone interpretation or server deduplication.

## Main files

- `public/`: responsive connection form and private people list.
- `api/session.py`, `api/people.py`: dashboard APIs.
- `agent/dashboard.py`, `agent/registry.py`: authentication, identity verification flow and persistence.
- `agent/batch_service.py`, `agent/jisr.py`: scheduled batch submission and Jisr adapter.
- `tests/`: offline tests; no actual attendance writes.
