# aws-claude-garmin-mcp

A small remote [MCP](https://modelcontextprotocol.io) server on AWS Lambda that gives Claude read-only access to your own Garmin Connect data: sleep, HRV, Body Battery, stress, steps and workouts. Because it's a remote server, it works from every Claude client, the iPhone app included.

> "How did I sleep last night, and what's my Body Battery?"
> "Compare my stress this week with last week."
> "List my last five runs and their training effect."

It uses Garmin's Personal API: one person, their own data, and a key they create themselves. You don't need a Garmin business partnership or app approval.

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

## Tools

| Tool | What it returns | Range limit |
|---|---|---|
| `get_daily_summary` | Steps, calories, resting HR, stress, Body Battery, intensity minutes for one day | 1 day |
| `get_sleep` | Duration, deep/light/REM/awake minutes, sleep score, sleep HR, respiration | 31 days |
| `get_hrv` | Last-night average, weekly average, baseline, status | — |
| `get_body_battery` | Charged, drained, lowest, highest, latest | 31 days |
| `get_stress` | Average stress, minutes at rest/low/medium/high | 28 days |
| `get_steps` | Steps, distance, step goal | 28 days |
| `list_activities` | Recent workouts: type, distance, duration, HR, training effect | 50 per call |
| `get_activity` | Summary metrics for one workout | — |

Dates are `YYYY-MM-DD`. If you leave them out, `get_daily_summary` covers today, the range tools cover the last 7 days, and `list_activities` returns the 10 most recent workouts. "Today" is calculated in your time zone (the `UserTimezone` parameter), not in UTC on the server.

## Privacy and security choices

- Read-only: no tool writes to Garmin.
- Output allowlist: each tool returns only named fields. GPS tracks, coordinates, your name and photo URLs never leave the server, and a field Garmin adds later stays hidden until you choose to expose it.
- No secrets in code or in the Lambda environment. The Lambda holds only the *names* of two SSM SecureStrings, and its IAM role can read only those two parameters.
- The secret check is constant-time (`hmac.compare_digest`), so response timing doesn't leak the secret.
- Throttling at 5 requests/s (burst 10) limits cost and abuse if the URL ever leaks.
- Logs record only the tool name and duration, with no health values or headers.

## Repository structure

```text
.
├── README.md
├── template.yaml            # SAM: HTTP API, Lambda, log groups, least-privilege IAM
├── samconfig.toml           # pinned stack name, region and profile
├── deploy.sh                # account guard + SSM check, then sam validate/build/deploy
├── server/
│   ├── app.py               # MCP server: bearer auth, 405 for non-POST, the 8 tools
│   ├── garmin_client.py     # Garmin Personal API client, also a CLI (smoke / get)
│   ├── requirements.txt     # mcp, uvicorn, tzdata (pinned)
│   └── run.sh               # Lambda entry point: starts uvicorn for the Web Adapter
├── docs/
│   └── connector-plan.md    # design decisions, alternatives considered, cost
└── understanding.md         # learning checklist: the bugs hit and why each design choice
```

## Prerequisites

- A Garmin watch that syncs to Garmin Connect.
- A Garmin Personal API key. See [Garmin Connect Developer Program overview](https://developer.garmin.com/gc-developer-program/overview/) and the [Personal API](https://developer.garmin.com/gc-developer-program/personal/) page. You create the key yourself in [Garmin Connect](https://connect.garmin.com/). It lasts up to a year.
- An AWS account, the [AWS CLI](https://docs.aws.amazon.com/cli/) and the [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html).
- A Claude plan that supports [custom connectors](https://claude.com/docs/connectors/custom/add-unlisted), with the **Request headers** section in the Add custom connector dialog. Request-header auth is a limited beta. If your dialog offers sign-in (OAuth) only, this server won't work as is.

## Setup

The commands use `ap-northeast-1`. To use another region, change `region` in `samconfig.toml` and in the commands.

### 1. Store the two secrets in SSM

Copy your Garmin Personal API key to the clipboard, then run:

```bash
aws ssm put-parameter --name /garmin-mcp/garmin-api-key --type SecureString --value "$(pbpaste)" --region ap-northeast-1
```

Generate the connector's bearer secret straight into SSM, so it never appears on screen:

```bash
aws ssm put-parameter --name /garmin-mcp/bearer-secret --type SecureString --value "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" --region ap-northeast-1
```

### 2. Deploy

`deploy.sh` refuses to run unless your AWS credentials point at the account you name:

```bash
export EXPECTED_ACCOUNT_ID=123456789012
```

```bash
./deploy.sh
```

SAM shows the change set and waits for `y`. The stack output `McpUrl` is your connector URL.

To change the time zone, add `parameter_overrides = "UserTimezone=Europe/London"` under `[default.deploy.parameters]` in `samconfig.toml`.

### 3. Add the connector in Claude

You'll need the secret to paste into the dialog. This command copies it to your clipboard:

```bash
aws ssm get-parameter --name /garmin-mcp/bearer-secret --with-decryption --query Parameter.Value --output text --region ap-northeast-1 | pbcopy
```

In Claude, go to **Customize → Connectors → Add → Add custom connector**:

| Field | Value |
|---|---|
| Name | anything, e.g. `garmin` |
| URL | the `McpUrl` stack output |
| Authentication | **No sign-in**, overriding the pre-selected "Sign in now (Detected)" |
| Request headers → name | **`authorization`**, chosen from the list, *not* "Custom header…" |
| Request headers → value | `Bearer ` (with the space), then the secret |
| Required | ticked |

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

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Claude says "Couldn't reach …" and the connector shows "Sign-in required" | The header value is wrong: a missing `Bearer ` prefix, a stray space, or the wrong secret pasted. Look for `401`s in the API access log. |
| "The header name … isn't approved" | You chose **Custom header…** instead of `authorization` from the list. |
| `CERTIFICATE_VERIFY_FAILED` running the client locally | The python.org build of Python has no CA bundle. Use Homebrew Python, or run its `Install Certificates.command`. |
| Garmin token call returns `401` with a key that shows as Active | The key was truncated when you stored it. Garmin keys are longer than 128 characters. Paste with `"$(pbpaste)"`. |
| First deploy rolls back on the access-log format | API Gateway requires `$context.requestId` in a custom access-log format. It's already in the template. |

## Cost

At personal use it costs well under $1/month: Lambda and API Gateway charge per request, SSM standard parameters are free, and the logs are kept for 14 days. Nothing runs while you're not using it.

## Built with

- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- [AWS Lambda Web Adapter](https://github.com/awslabs/aws-lambda-web-adapter)
- [AWS SAM](https://aws.amazon.com/serverless/sam/)
- [Garmin Connect Developer Program](https://developer.garmin.com/gc-developer-program/overview/)

## Disclaimer

This is an independent personal project, not affiliated with or endorsed by Garmin or Anthropic. Garmin and Garmin Connect are trademarks of Garmin Ltd. Claude is a trademark of Anthropic. Use of the Garmin Personal API is subject to Garmin's terms.

## License

[MIT](LICENSE)
