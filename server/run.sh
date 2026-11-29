#!/bin/bash
# Entry point used by the AWS Lambda Web Adapter: it starts this web server
# inside the Lambda environment and forwards each invocation to it as HTTP.
# PORT is set by the adapter (default 8080). Dependencies are vendored next to
# this file by `sam build`, so they're importable without a virtualenv.
set -euo pipefail
exec python3 -m uvicorn app:app --host 127.0.0.1 --port "${PORT:-8080}" --no-access-log
