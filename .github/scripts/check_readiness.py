#!/usr/bin/env python3
"""Release gate: a deploy is promoted only when readiness reports healthy dependencies."""
import argparse
import http.client
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SUCCESS_STATUS = 200
READY_PATH = "/api/v1/health/ready"
TRUE_FIELDS = ("database", "redis")


class _RedirectRefused(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def _timeout_reason(timeout):
    return f"no response within {timeout}s"


def check_once(url, timeout):
    """Return (ok, reason) for one readiness request.

    Reasons never carry response or exception text: the body and the driver
    errors belong to a service this gate does not trust.
    """
    opener = urllib.request.build_opener(_RedirectRefused())
    try:
        with opener.open(url, timeout=timeout) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            return False, f"redirect (HTTP {exc.code}) refused"
        return False, f"HTTP {exc.code}"
    except (TimeoutError, urllib.error.URLError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, TimeoutError):
            return False, _timeout_reason(timeout)
        return False, f"unreachable: {type(reason).__name__}"
    except (http.client.HTTPException, OSError, ValueError) as exc:
        # A truncated body, a reset connection or a bad scheme must end in a
        # retry, not a traceback.
        return False, f"transport error: {type(exc).__name__}"

    if status != SUCCESS_STATUS:
        return False, f"HTTP {status}"

    try:
        payload = json.loads(body)
    except ValueError:
        return False, "body is not JSON"
    if not isinstance(payload, dict):
        return False, "body is not a JSON object"

    missing = [name for name in ("status", *TRUE_FIELDS) if name not in payload]
    if missing:
        return False, f"missing field(s): {', '.join(missing)}"

    if payload["status"] != "healthy":
        return False, "status is not healthy"
    not_healthy = [name for name in TRUE_FIELDS if payload[name] is not True]
    if not_healthy:
        return False, f"not healthy: {', '.join(not_healthy)}"
    return True, "ready"


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--attempts", type=int, default=12)
    parser.add_argument("--interval", type=float, default=10.0)
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.attempts < 1:
        print("::error::--attempts must be at least 1")
        return 1
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("::error::--timeout must be a positive number of seconds")
        return 1
    if not math.isfinite(args.interval) or args.interval < 0:
        print("::error::--interval must be zero or more seconds")
        return 1

    # A liveness URL answers 200 with the same field names while a dependency
    # is down, so the gate refuses to run against anything but the readiness
    # route. Only the path is printed: a URL may carry credentials.
    path = urllib.parse.urlparse(args.url).path.rstrip("/")
    if path != READY_PATH:
        print(
            f"::error::health URL path {path!r} is not the readiness route; "
            f"point the variable at <backend-host>{READY_PATH}"
        )
        return 1

    reason = "no attempt ran"
    for attempt in range(1, args.attempts + 1):
        ok, reason = check_once(args.url, args.timeout)
        if ok:
            print(f"readiness ok on attempt {attempt}")
            return 0
        print(f"not ready (attempt {attempt}/{args.attempts}): {reason}")
        if attempt < args.attempts:
            time.sleep(args.interval)

    print(f"::error::readiness check failed after {args.attempts} attempt(s): {reason}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
