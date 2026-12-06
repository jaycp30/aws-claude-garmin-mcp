# aws-claude-garmin-mcp

A small remote [MCP](https://modelcontextprotocol.io) server on AWS Lambda that gives Claude read-only access to your own Garmin Connect data: sleep, HRV, Body Battery, stress, steps and workouts. Because it's a remote server, it works from every Claude client, the iPhone app included.

> "How did I sleep last night, and what's my Body Battery?"
> "Compare my stress this week with last week."
> "List my last five runs and their training effect."

It uses Garmin's Personal API: one person, their own data, and a key they create themselves. You don't need a Garmin business partnership or app approval.

**Contents:** [How it works](#how-it-works) · [Repository structure](#repository-structure) · [Tools](#tools) · [Privacy and security](#privacy-and-security-choices) · [Setup](#setup) · [Local development](#local-development) · [Troubleshooting](#troubleshooting) · [Cost](#cost)

## How it works

```mermaid
flowchart TB
    subgraph clients["Claude clients"]
        A["iPhone / Android app"]
        B["claude.ai web"]
        C["Desktop app"]
    end

    AC["Anthropic cloud<br/>(custom connector)"]

    subgraph aws["AWS (your account)"]
        APIGW["API Gateway HTTP API<br/>throttled 5 req/s"]
        subgraph lambda["Lambda: Python 3.12, arm64"]
            LWA["Lambda Web Adapter"] --> AUTH["Bearer auth<br/>(constant-time check)"]
            AUTH --> MCP["MCP server<br/>stateless JSON"]
            MCP --> GC["garmin_client.py"]
        end
        SSM[("SSM Parameter Store<br/>SecureStrings")]
        CW[("CloudWatch Logs<br/>API + Lambda, 14 days")]
    end

    G["Garmin Personal API<br/>personal.connectapi.garmin.com"]

    A & B & C --> AC
    AC -- "POST /mcp<br/>Authorization: Bearer secret" --> APIGW
    APIGW --> LWA
    lambda -. "reads key + secret<br/>at cold start" .-> SSM
    GC -- "1. API key → 24 h token<br/>2. Bearer token → data" --> G
    APIGW -.-> CW
```

1. Every Claude client sends connector traffic through Anthropic's cloud, so the server has to be reachable on the public internet over HTTPS. That rules out a script on your laptop serving your phone.
2. API Gateway rate-limits requests and keeps access logs. The logs record no headers or bodies, so neither secrets nor health data end up in them.
3. The Lambda Web Adapter runs a normal ASGI app (uvicorn) inside Lambda. The same code runs on your laptop without changes.
4. Bearer auth rejects anything without the shared secret. Only `POST` carries MCP messages; other methods get `405`, as the MCP spec requires of a server that doesn't stream.
5. `garmin_client.py` swaps your Garmin API key for a 24-hour access token. The token is cached while the Lambda stays warm. The client then calls Garmin's data endpoints.

### The Lambda Web Adapter, in plain English

Lambda doesn't speak HTTP. It hands your code a JSON "event" that describes the request and expects JSON back. Web servers, including the one the MCP SDK builds, expect ordinary HTTP on a network port. The [Lambda Web Adapter](https://github.com/awslabs/aws-lambda-web-adapter) is a small translator from AWS Labs that runs next to your code inside the Lambda, a bit like a tiny reverse proxy living in the function:

- When the function starts, it launches the web server (`run.sh` starts uvicorn on port 8080) and waits until `/health` answers.
- For each request, it turns Lambda's event back into a normal HTTP request to `localhost:8080`, then turns the reply into the response Lambda expects.

That's why this server is plain Python web code that runs the same on a laptop, in a container or on Lambda, with no Lambda-specific handler.

Two terms you'll meet in the code:

- **ASGI** is the standard contract between Python web servers and Python web apps: an app is an `async` function that receives the request and sends back a response. The MCP SDK produces an ASGI app, and the bearer-auth middleware in `server/app.py` is itself a small ASGI app wrapped around it.
- **uvicorn** is the web server that speaks ASGI. It listens on the port, parses HTTP, and calls the app for each request. The Lambda Web Adapter talks to uvicorn; uvicorn talks to the app.

## Repository structure

```text
.
├── README.md
├── template.yaml            # SAM: HTTP API, Lambda, log groups, least-privilege IAM
├── samconfig.toml           # pinned stack name and profile (deploy.sh supplies the region)
├── deploy.sh                # asks for the region, account guard + SSM check, then sam validate/build/deploy
├── server/
│   ├── app.py               # MCP server: bearer auth, 405 for non-POST, the 14 tools
│   ├── garmin_client.py     # Garmin Personal API client, also a CLI (smoke / get)
│   ├── fit_timeseries.py    # FIT file -> run/walk segments, laps, GPS-free time series
│   ├── requirements.txt     # mcp, uvicorn, tzdata, garmin-fit-sdk (pinned)
│   └── run.sh               # Lambda entry point: starts uvicorn for the Web Adapter
├── tests/                   # pytest suite, synthetic data only (no real health data)
├── requirements-dev.txt     # server requirements + pytest
├── scripts/
│   └── gen_tools_doc.py     # regenerates docs/tools.md from the server's own tool list
└── docs/
    └── tools.md             # every tool's name, description and parameters, as Claude sees them
```

## Tools

These summaries are for people. [docs/tools.md](docs/tools.md) has the full descriptions and parameters exactly as Claude reads them, plus how `tools/list` and `tools/call` work.

Daily health:

| Tool | What it returns | Range limit |
|---|---|---|
| `get_daily_summary` | Steps, calories, resting HR, stress, Body Battery, intensity minutes and the watch's last sync time for one day | 1 day |
| `get_sleep` | Duration, deep/light/REM/awake minutes, sleep score, sleep HR, respiration, sleep need and recommended bedtime | 31 days |
| `get_hrv` | Last-night average and 5-minute high, weekly average, baseline, status | 366 days |
| `get_body_battery` | Charged, drained, lowest, highest (current level is in `get_daily_summary`) | 31 days |
| `get_stress` | Average stress, minutes at rest/low/medium/high | 28 days |
| `get_steps` | Steps, distance, step goal | 28 days |
| `get_daily_heart_rate` | Resting/min/max plus average, min and max per time bucket (default 15 min) | 1 day |
| `get_spo2` | Pulse Ox average, lowest, latest, sleep and 7-day averages, hourly values | 1 day |

Fitness:

| Tool | What it returns | Range limit |
|---|---|---|
| `get_vo2max` | VO2 max estimates, one per update | 366 days |
| `get_fitness_age` | Fitness age, achievable fitness age and the factors behind them | 1 day |
| `get_hr_zones` | Your heart-rate zone sets in bpm, per sport plus DEFAULT | — |

Workouts:

| Tool | What it returns | Range limit |
|---|---|---|
| `list_activities` | Recent workouts: type, distance, duration, HR, training effect, seconds in each HR zone | 50 per call |
| `get_activity` | Everything in the list entry, plus running dynamics, power, fastest splits, your RPE and feel, and run/walk totals | — |
| `get_activity_timeseries` | From the workout's FIT file: every run/walk segment, every lap, and HR, cadence, pace, power, distance and altitude over time | 720 rows per call |

The daily range tools (sleep, HRV, Body Battery, stress, steps) return one record per date, and a day without data says so (`"note": "no data"`), so a missed night is never confused with a missing record. `get_vo2max` is the exception: Garmin updates VO2 max only every few days, so it returns one record per update. Every activity names the HR zone set its zone seconds were counted against: Garmin uses your sport's zones for that sport (e.g. RUNNING) and DEFAULT for everything else, walks included.

`get_activity_timeseries` downsamples per-second data into buckets (15 s by default). To look closely at one moment, such as heart rate right after each walk-to-run restart, pass `from_second` and `to_second` with `resolution_seconds=1`.

Garmin's Personal API has no Training Status, acute load, Load Focus, recovery time or Training Readiness, so this server can't provide them.

Dates are `YYYY-MM-DD`. If you leave them out, `get_daily_summary` covers today, the daily range tools cover the last 7 days, `get_vo2max` covers the last 90 days, and `list_activities` returns the 10 most recent workouts. "Today" is calculated in your time zone (the `UserTimezone` parameter), not in UTC on the server.

## Privacy and security choices

- Read-only: no tool writes to Garmin.
- Output allowlist: each tool returns only named fields. GPS tracks, coordinates, your name and photo URLs never leave the server, and a field Garmin adds later stays hidden until you choose to expose it. The FIT parser reads only named, non-GPS fields, and a test checks that fake coordinates in a FIT file never reach the output.
- FIT downloads are size-checked before unzipping (32 MB cap), so a malformed or hostile zip can't exhaust the Lambda's memory.
- No secrets in code or in the Lambda environment. The Lambda holds only the *names* of two SSM SecureStrings, and its IAM role can read only those two parameters.
- The secret check is constant-time (`hmac.compare_digest`), so response timing doesn't leak the secret.
- Throttling at 5 requests/s (burst 10) limits cost and abuse if the URL ever leaks.
- Logs record only the tool name, duration and Garmin's HTTP status: no URLs, health values or headers.

## Prerequisites

- A Garmin watch that syncs to Garmin Connect.
- A Garmin Personal API key. See [Garmin Connect Developer Program overview](https://developer.garmin.com/gc-developer-program/overview/) and the [Personal API](https://developer.garmin.com/gc-developer-program/personal/) page. You create the key yourself in [Garmin Connect](https://connect.garmin.com/). It lasts up to a year.
- An AWS account, the [AWS CLI](https://docs.aws.amazon.com/cli/) and the [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html).
- A Claude plan that supports [custom connectors](https://claude.com/docs/connectors/custom/add-unlisted), with the **API key** sign-in method in the Add custom connector dialog. If your dialog offers sign-in (OAuth) only, this server won't work as is.

## Setup

The commands use `us-east-1`. To use another region, replace it in every command and pass it to `deploy.sh`.

Before choosing a region, check that Garmin accepts token requests from it. In December 2026 Garmin started answering `500` to requests from AWS Tokyo (`ap-northeast-1`), while `us-east-1` worked (see [Known issues](#known-issues)). Run this in [AWS CloudShell](https://console.aws.amazon.com/cloudshell/) in your chosen region, after step 1; it prints only the HTTP status, `200` or `500`:

```bash
KEY=$(aws ssm get-parameter --region us-east-1 --name /garmin-mcp/garmin-api-key --with-decryption --query Parameter.Value --output text)
curl -s -o /dev/null -w "%{http_code}\n" -X POST -H "Authorization: ApiKey $KEY" -H "Accept: text/plain" https://personal.connectapi.garmin.com/personalapitoken-service/personal-api/personal-api-key/token
unset KEY
```

### 1. Store the two secrets in SSM

Copy your Garmin Personal API key to the clipboard, then run:

```bash
aws ssm put-parameter --name /garmin-mcp/garmin-api-key --type SecureString --value "$(pbpaste)" --region us-east-1
```

`$(pbpaste)` keeps the key off the screen and out of your shell history: the history stores the literal text `$(pbpaste)`, not the key. Avoid prompts that cap input length. Garmin keys are longer than 128 characters, and some prompts (such as the macOS Keychain's) cut them off silently.

`pbpaste` is macOS-only. On other systems, use one of these instead:

- **Linux:** replace `"$(pbpaste)"` with `"$(xclip -selection clipboard -o)"`.
- **Windows PowerShell:** replace `"$(pbpaste)"` with `(Get-Clipboard)`.
- **Any bash or zsh shell, no clipboard tool:** type or paste the key at a hidden prompt (no length limit), store it, then clear it:

```bash
printf 'Garmin API key: '; read -rs GARMIN_KEY; echo
```

```bash
aws ssm put-parameter --name /garmin-mcp/garmin-api-key --type SecureString --value "$GARMIN_KEY" --region us-east-1
```

```bash
unset GARMIN_KEY
```

Generate the connector's bearer secret straight into SSM, so it never appears on screen:

```bash
aws ssm put-parameter --name /garmin-mcp/bearer-secret --type SecureString --value "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" --region us-east-1
```

### 2. Deploy

`deploy.sh` refuses to run unless your AWS credentials point at the account you name:

```bash
export EXPECTED_ACCOUNT_ID=123456789012
```

```bash
./deploy.sh us-east-1
```

Without a region argument, `deploy.sh` asks for one. It never falls back to the AWS CLI's default region. SAM shows the change set and waits for `y`. The stack output `McpUrl` is your connector URL.

To change the time zone, add `parameter_overrides = "UserTimezone=Europe/London"` under `[default.deploy.parameters]` in `samconfig.toml`.

**Running it again.** The stack name comes from `samconfig.toml` (`garmin-mcp`), so `./deploy.sh` with the same region updates that stack in place and keeps its URL. A different region creates a separate stack there. To run a second copy in the same region, for example to get a new URL, deploy it under another stack name with `--stack-name`.

**Deploying without the prompt** (CI, scripts, AI agents): create the change set, review it, then execute it. This path skips `deploy.sh`'s account and SSM checks, so confirm the account first:

```bash
aws sts get-caller-identity --region us-east-1 --query Account --output text
```

```bash
sam build && sam deploy --region us-east-1 --no-execute-changeset --no-confirm-changeset
```

```bash
aws cloudformation describe-change-set --region us-east-1 --change-set-name <arn-from-the-output>
```

```bash
aws cloudformation execute-change-set --region us-east-1 --change-set-name <arn-from-the-output>
```

### 3. Add the connector in Claude

You'll need the secret to paste into the dialog. This command copies it to your clipboard:

```bash
aws ssm get-parameter --name /garmin-mcp/bearer-secret --with-decryption --query Parameter.Value --output text --region us-east-1 | tr -d '\n' | pbcopy
```

In Claude, go to **Customize → Connectors → Add → Add custom connector**:

| Field | Value |
|---|---|
| Name | anything, e.g. `garmin` |
| URL | the `McpUrl` stack output |
| Sign-in method | **API key** (the dialog marks it "Detected") |
| Key | the secret on its own, *without* `Bearer `. Claude sends it as `Authorization: Bearer <secret>`. |

You can't edit auth settings after saving. To change them, remove the connector and add it again.

### 4. Try it

Ask: *"How did I sleep last night and what's my Body Battery?"*

## Local development

To run the client against Garmin directly:

```bash
export GARMIN_API_KEY="$(pbpaste)"
```

```bash
python3 server/garmin_client.py smoke --days 3
```

To run the MCP server locally on port 8080, with any test secret:

```bash
cd server && pip install -r requirements.txt && MCP_BEARER_SECRET=local-test ./run.sh
```

To run the tests (they use synthetic data and need no Garmin key or AWS access):

```bash
pip install -r requirements-dev.txt && python -m pytest tests
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Claude says "Couldn't reach …" and the connector shows "Sign-in required" | The key is wrong: a `Bearer ` prefix pasted into the key field, a stray space or newline, or the wrong secret. Look for `401`s in the API access log. |
| Every tool fails with "Garmin request failed", and the function log shows `garmin_error=http status=500 path=/personalapitoken-service/…` with an empty `detail` | Garmin is refusing token requests from your AWS region's addresses. Check with the CloudShell command under [Setup](#setup), then deploy to a region that returns `200`. Details in [#19](https://github.com/jaycp30/aws-claude-garmin-mcp/issues/19). |
| `CERTIFICATE_VERIFY_FAILED` running the client locally | The python.org build of Python has no CA bundle. Use Homebrew Python, or run its `Install Certificates.command`. |
| Garmin token call returns `401` with a key that shows as Active | The key was truncated when you stored it. Garmin keys are longer than 128 characters. Paste with `"$(pbpaste)"`. |
| First deploy rolls back on the access-log format | API Gateway requires `$context.requestId` in a custom access-log format. It's already in the template. |

## Known issues

- **Garmin refuses AWS Tokyo (`ap-northeast-1`).** Since early December 2026, Garmin's token exchange answers `500` with an empty body to requests from AWS Tokyo, so every tool fails there. The same key works from `us-east-1`. The cause is unconfirmed, and it isn't known whether other regions are affected. Deploy to a region that passes the CloudShell check under [Setup](#setup). Evidence, timeline and status: [#19](https://github.com/jaycp30/aws-claude-garmin-mcp/issues/19).

## Cost

At personal use it costs well under $1/month: Lambda and API Gateway charge per request, SSM standard parameters are free, and the logs are kept for 14 days. Nothing runs while you're not using it.

## Built with

- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- [AWS Lambda Web Adapter](https://github.com/awslabs/aws-lambda-web-adapter)
- [AWS SAM](https://aws.amazon.com/serverless/sam/)
- [Garmin FIT Python SDK](https://github.com/garmin/fit-python-sdk), under Garmin's FIT Protocol License
- [Garmin Connect Developer Program](https://developer.garmin.com/gc-developer-program/overview/)

## Disclaimer

This is an independent personal project, not affiliated with or endorsed by Garmin or Anthropic. Garmin and Garmin Connect are trademarks of Garmin Ltd. Claude is a trademark of Anthropic. Use of the Garmin Personal API is subject to Garmin's terms.

## License

[MIT](LICENSE)
