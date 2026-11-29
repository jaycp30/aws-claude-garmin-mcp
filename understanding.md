# Understanding checklist — Garmin Personal API client

Tick an item once you can explain it in your own words, not just recognise it.

## The problem
- [ ] Why Strava wasn't enough: Garmin doesn't send health data (sleep, HRV, Body Battery) to Strava.
- [ ] Why the Personal API, not the Business track: it covers one person's own data with a self-made key and needs no approval. The Business track is push-only and built for apps with many users.

## How auth works
- [ ] Two credentials, two lifetimes: the **API key** (long-lived, up to 1 year, you create it) is swapped for an **access token** (24h, a JWT). Data calls carry only the token.
- [ ] Why there's no refresh token, and why that's fine: asking for a new token with the key does the same job.
- [ ] Why the token stays in memory and is never written to disk: a cached token file is a live credential lying around.
- [ ] How `_jwt_expiry` reads `exp` without verifying the signature, and why skipping verification is acceptable here: we only use it to decide when to renew. Garmin's server still verifies every request.

## The four bugs we hit, and what each one taught
- [ ] **TLS `CERTIFICATE_VERIFY_FAILED`:** python.org Python has no CA bundle. curl worked because it uses the macOS trust store. The lesson: check who issued the certificate before blaming the network, and never use `verify=False`.
- [ ] **400 "Authentication missing":** the wrong value was in Keychain, so Garmin didn't see a key at all.
- [ ] **401 with an Active key:** the Keychain prompt truncated the key at 128 characters. The lesson: a suspiciously round length means truncation.
- [ ] **406 Not Acceptable:** the token endpoint returns `text/plain`. We asked for JSON and the server refused. The lesson: look at an undocumented response before writing a parser for it.

## The two deploy bugs (remote MCP server)
- [ ] **Stack rolled back:** API Gateway requires `$context.requestId` in a custom access-log format. Lint can't catch it; only the service does, at create time. A stack in `ROLLBACK_COMPLETE` must be deleted before redeploying.
- [ ] **GET /mcp hung for 29 s:** the SDK opens a server-to-client stream on GET even in stateless mode. The spec-compliant fix is to answer 405. Why is the 405 check placed *after* the auth check, not before it?

## Design decisions in `server/app.py` and `template.yaml`
- [ ] Why a bearer header instead of OAuth for a single user, and what would make OAuth worth it.
- [ ] Why the tool output uses an **allowlist** of fields, not a blocklist: Garmin added GPS to the activity detail, and an allowlist excluded it without anyone noticing it was there.
- [ ] Why the Lambda environment holds SSM parameter *names*, not secret values.
- [ ] Why `deploy.sh` checks the account ID and not the alias (the alias was just renamed).

## Design decisions in `garmin_client.py`
- [ ] The key comes from the env var first, then Keychain: env for consistency with your rules, Keychain as a fallback that doesn't live in the repo.
- [ ] `_check_range` fails *before* the network call when a date range breaks Garmin's per-call limit (28 or 31 days), so you get a clear error instead of a vague 400.
- [ ] Standard library only: nothing to `pip install`, so nothing to keep updated for a script this small.
- [ ] HTTP 204 returns `None`, so "no data that day" doesn't look like an error.

## Broader context
- [ ] Why the iPhone needs a *remote* MCP server: the phone app can't reach scripts on your Mac.
- [ ] Why that server must require sign-in: the endpoint would hand out health data to anyone who finds the URL.

## Richer data (phases 1–3, three branches)
- [ ] Why a tool that returns a bare list confused the chat client, and why every tool now returns one JSON object. (The SDK sends one content block per list item, and parallel calls interleave them.)
- [ ] Why range tools fill in every date with `"no data"`: Garmin sends empty placeholders for some missing days and leaves others out, so "no record" can't be told from "not returned" without it.
- [ ] Why a walk's zone seconds didn't match your running zones: Garmin uses one zone set per sport (RUNNING) and DEFAULT for everything else. Each activity now names its set.
- [ ] Why Training Status, acute load and Load Focus aren't available: they aren't in the Personal API at all. Getting them would need the unofficial web API and your Garmin password.
- [ ] Why run/walk detection uses Garmin's split messages and not the per-second records (the records say "running" through every walk break).
- [ ] Why the series is sent as comma-separated strings: the JSON is pretty-printed, so arrays put every number on its own line (50 KB vs 28 KB for one run).
- [ ] Why the FIT zip is size-checked before and while unzipping, not just trusted (a zip bomb could exhaust the Lambda's memory).
- [ ] Why the FIT cache lives only inside a warm Lambda, and what happens on a cold start.
