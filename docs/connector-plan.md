# Plan: Garmin connector for Claude on iPhone

**Goal:** ask Claude on your iPhone (or claude.ai, or Desktop) things like "how did I sleep this week?" and get answers from your live Garmin data.
**Status:** proposed and not built. Nothing gets deployed until you approve this plan.

## How it works

```
iPhone Claude app ─┐
claude.ai / Desktop ┼─> Anthropic cloud ──HTTPS + Authorization: Bearer <connector secret>──>
                   ┘
   API Gateway (HTTP API, Tokyo, throttled) ──> Lambda (Python MCP server, read-only tools)
                                                   │  reads 2 secrets from SSM Parameter Store
                                                   └──> personal.connectapi.garmin.com (ApiKey -> JWT -> Bearer)
```

Claude never talks to your Mac. Every client, the phone app included, connects **from Anthropic's cloud**, so the server has to be publicly reachable on port 443. That's why the server lives in AWS rather than on your laptop.

## Design decisions (and the alternatives I rejected)

| Decision | Choice | Why | Rejected |
|---|---|---|---|
| **Auth into the connector** | A random 256-bit secret, sent by Claude as an `Authorization: Bearer` header. Claude's custom-connector "Request headers" field stores it encrypted. The Lambda compares it in constant time. | One user, read-only data. A single high-entropy secret over TLS is standard API-key auth with very few moving parts. To rotate it, update the SSM parameter and the connector header. | **OAuth with Cognito:** stronger (short-lived tokens, MFA) but adds a user pool, a hosted login, discovery metadata and an extra failure point. Worth it if you ever share the connector. **No auth:** never, because it would serve your health data to anyone who finds the URL. |
| **Compute** | One Python 3.12 Lambda running the official MCP SDK in **stateless JSON mode**, served by the AWS Lambda Web Adapter (uvicorn). | Stateless means each request is independent, which fits Lambda. The same app runs locally with `uvicorn` for testing. | Keeping it running on ECS or App Runner costs money even when idle, and buys nothing at personal scale. |
| **Front door** | API Gateway **HTTP API**, throttled to about 5 req/s (burst 10). | Rate-limiting caps both abuse and cost if the URL leaks. It also gives a clean HTTPS URL and access logs. | Lambda Function URL: simpler, but it can't be throttled, so every bad request still runs the Lambda. |
| **Secrets** | Two **SSM Parameter Store SecureStrings**: the Garmin API key and the connector secret. IAM allows `ssm:GetParameter` on those two parameters only. | Free (standard tier), encrypted with KMS, least privilege. | Secrets Manager costs $0.40/secret/month and its rotation features don't apply to a manual Garmin key. Plain Lambda env vars are visible to anyone who can view the function. |
| **IaC** | **AWS SAM** (one `template.yaml`). | It's a single Python Lambda with no frontend, which is SAM's sweet spot. You've deployed SAM before (two gotchas in your vault). | **Amplify Gen 2** (your usual default): built for full-stack apps. With no frontend and a Python Lambda it means custom CDK inside Amplify, which adds more than it saves. Say if you'd still prefer it. |
| **Region / account** | ap-northeast-1, your AWS account `<YOUR_AWS_ACCOUNT_ID>`, passed explicitly on every command. | Your standing rules. | Never the CLI default, ap-southeast-1. |

## Tools the connector exposes (all read-only)

Built on `garmin_client.py`. Responses are **trimmed to the useful fields**. For example, Body Battery returns charged, drained, min, max and latest, not hundreds of timestamp pairs. That keeps each answer small and the phone conversations fast.

| Tool | Garmin endpoint | Notes |
|---|---|---|
| `get_daily_summary(date)` | usersummary daily | steps, calories, stress, Body Battery for one day |
| `get_sleep(start, end)` | dailySleepSummariesByDate | duration, stages, score, respiration, sleep HR. Max 31 days |
| `get_hrv(start, end)` | hrv daily | nightly average, baseline, status |
| `get_body_battery(start, end)` | bodyBattery reports | trimmed. Max 31 days |
| `get_stress(start, end)` | stress daily | max 28 days |
| `get_steps(start, end)` | steps daily | max 28 days |
| `list_activities(limit, start, end)` | activity search | summary per activity |
| `get_activity(activity_id)` | activity detail | splits and metrics, no raw GPS |

**Time zone gotcha, handled up front:** Lambda runs in UTC, but your calendar days are Manila time. "Today" and "last night" will be computed in `Asia/Manila` (configurable), not the server clock. Otherwise every early-morning question would be off by a day.

## Security and privacy

- **Logs** contain only the tool name, status and latency. They never contain tool results (health data) or request headers. Log retention is 14 days.
- **Read-only by construction:** the client only makes GET calls, and no tool can write to Garmin.
- **Data path:** Garmin → your Lambda in Tokyo → Anthropic → your Claude conversation. ⚠️ **Check Garmin's Personal API terms**, which you accepted when you created the key. They may say whether passing your data to a third-party service like Claude is allowed. I haven't been able to read them; they sit behind your login.
- **Rotating secrets:** the Garmin key expires on 2027-11-29. To replace it, update one SSM parameter; nothing needs redeploying.

## Build steps

1. **Repo hygiene:** `git init` this folder, add a `.gitignore` (`.aws-sam/`, `__pycache__/`, `.env`), and make a first commit. Pushing a private GitHub repo under `jaycp30` is optional, and branch protection isn't available on free-plan private repos.
2. **MCP server, local first:** `server/app.py` with the tools above, the bearer check and time-zone handling. MCP SDK version pinned in `requirements.txt`.
3. **Local tests:** run it with `uvicorn` on your Mac, then check:
   - no header → **401**
   - wrong secret → **401**
   - right secret → `tools/list` returns the 8 tools
   - `get_sleep` returns real trimmed data
4. **`template.yaml`:** HTTP API with throttling, Lambda with the Web Adapter layer, 2 SSM parameter references, least-privilege IAM, 14-day log group.
5. **Pre-deploy check:** `aws sts get-caller-identity` must show account `<YOUR_AWS_ACCOUNT_ID>`, and region `ap-northeast-1` is pinned in `samconfig.toml`. **I'll stop and ask for your explicit go before `sam deploy`**, because it creates billable resources.
6. **Secrets into SSM:** you run these, with values coming from the clipboard and environment variables, never the 128-character Keychain prompt.
7. **Deploy and test from the internet:** the same three curl checks as step 3, against the real URL.
8. **Add the connector (you):** claude.ai → Customize → Connectors → + Add → Add custom connector. Enter the URL, choose **Request headers**, then `Authorization: Bearer <secret>`.
9. **Acceptance test:** on your iPhone, ask "how did I sleep last night and what's my Body Battery?" The answer must match Garmin Connect.

## Cost (estimate, personal use)

| Item | Monthly |
|---|---|
| API Gateway HTTP API | about $0.01 at a few hundred calls (around $1.29 per million in Tokyo) |
| Lambda | $0 (well within the free tier) |
| SSM standard SecureString | $0 |
| CloudWatch Logs | a few cents |
| **Total** | **under $1/month** |

A leaked URL can't run up a large bill because of throttling. A leaked *secret* is the real risk; rotating it takes a minute.

## Open questions for you
1. SAM rather than Amplify Gen 2: OK?
2. Bearer header for v1, with OAuth only if you ever share the connector: OK?
3. Your time zone is `Asia/Manila`: correct? Your Strava activities were logged in Cebu.
