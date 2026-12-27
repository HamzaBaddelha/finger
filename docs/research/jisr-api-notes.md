# Jisr API research

Checked on 26 December 2026 against the retrieved public [Jisr OpenAPI YAML](https://openapi.jisr.net/v1/jisr_be/public/openapis.yaml) and its [Swagger UI](https://openapi.jisr.net/index.html). These notes retain the relevant contract; the complete provider specification is not bundled with the app.

Jisr's [API setup guide](https://jisr.zendesk.com/hc/en-sa/articles/15530621047825-Open-APIs-for-Integrating-with-Jisr) requires an administrator to create a scoped API key and secret. Grant employee-list and attendance-log permissions. The secret is displayed for copying once. The organization must support Open API access.

| Operation | Contract |
| --- | --- |
| Authenticate | `POST /openapi/v1/auth`; headers `slug`, `api-key`, `secret`, `api-version: 1`. Optional source is `open_api`. Successful JSON `data` contains the access token. |
| Authenticated requests | Send `Access-Token`, `slug`, and `api-version: 1`. |
| Identify employee | `GET /openapi/v1/employees?status=active&page=1&rpp=100`; read `data.employees` and `data.pagination`. Match `full_name_en` or `full_name_ar`, exact employee `code`, work `email` or `personal_email`, and `document_number` (Iqama/national ID) on the same record with `is_active: true`. No query filters for these identity fields are documented. |
| Submit | `POST /openapi/v1/attendance_logs`; JSON `data` array of up to 100 objects with `punch_time`, `terminal_sn`, integer `id`, and **string** `emp_code`. |
| Verify processing | `GET /openapi/v1/attendance_logs?status=success` or `status=failed`; add `from`, `to`, `page`, `limit` (maximum 100). Correlate `employee_code` and `clocking_id`, not the returned internal `id`. |

The attendance endpoint imports source/device punches. `terminal_sn` identifies the source device and `id` is its unique event identifier. There is no documented check-in/check-out flag, direct employee self-punch endpoint, or guarantee that scheduled software events are an accepted source. The app therefore requires confirmation from Jisr/the tenant administrator that this software integration may submit events, plus its assigned terminal serial. It must not reuse a physical terminal's identity. The schedule names describe intended attendance events; the tenant's attendance rules determine how those events are classified.

HTTP 201 means accepted for background processing, not successfully recorded attendance. Read the processing results later. No duplicate suppression, rate quota, token lifetime, or interpretation of offsetless timestamps is guaranteed in this specification. The adapter sends timezone-aware timestamps and does not retry writes automatically.

The specification's `servers` field lists `https://apis.jisr.net/api`, which is now the application's default `JISR_BASE_URL`. On 27 December 2026, a live read-only check verified authentication and active-employee lookup through that endpoint. This check did not submit attendance or verify attendance-write permissions.

The specification description also lists `https://api.jisr.net.sa/api/` for Saudi hosting and the older `https://api.jisr.net` AWS address. Set `JISR_BASE_URL=https://api.jisr.net.sa/api` explicitly when Jisr assigns that endpoint to your tenant. The older AWS address failed DNS resolution during the live check; it remains in the allowlist for compatibility with existing configurations. Confirm the correct tenant endpoint with Jisr rather than treating these as interchangeable.
