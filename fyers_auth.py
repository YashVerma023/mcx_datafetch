"""Refresh the Fyers access token in fyers_credentials.json.

The access token expires DAILY, so this has to be run each morning before
fetching. Everything else in fyers_credentials.json is permanent.

    python fyers_auth.py            # refresh today's token
    python fyers_auth.py --check    # is the link healthy right now?
    python fyers_auth.py --net      # can this machine reach Fyers at all?

It prints a login URL, you log in to Fyers in a browser, and you paste the
URL you land on back in. That redirect URL carries the one-time auth_code,
which is exchanged here for the access token and written back to the file.

There is no way to skip the browser step: Fyers requires an interactive
login with the TOTP/PIN, which is the point of it.

Adapted from the 1DOR project's fyer_code/fyers_auth.py (same account/app,
confirmed with the desk 03-12-2026) — trimmed to this project's flat,
single-purpose layout. Kept as a close copy on purpose: that script's
network-diagnostic hints were refined against real failures and there is no
reason to redesign working code.
"""

import datetime
import json
import logging
import os
import sys
import time
from urllib.parse import parse_qs, urlparse

from fyers_apiv3 import fyersModel

import mcx_fetch as mf

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
FYERS_CREDENTIALS_FILE = mf.FYERS_CREDENTIALS_FILE

logger = logging.getLogger(__name__)

REQUIRED = ("client_id", "secret_key", "redirect_uri")


def _session(creds):
    return fyersModel.SessionModel(
        client_id=creds["client_id"],
        secret_key=creds["secret_key"],
        redirect_uri=creds["redirect_uri"],
        response_type="code",
        grant_type="authorization_code",
        state="mcx",           # echoed back in the redirect; without it the SDK
    )                          # sends the literal string "None"


def login_url(creds):
    """The Fyers URL the operator has to open and log in to.

    Raises ValueError naming what is missing rather than sending a
    half-built request that fails at Fyers with an opaque message."""
    missing = [k for k in REQUIRED if not str(creds.get(k, "")).strip()]
    if missing:
        raise ValueError(
            f"missing {', '.join(missing)} — client_id and secret_key come "
            "from your Fyers API app; redirect_uri must be the exact URL "
            "registered on that app")
    return _session(creds).generate_authcode()


def auth_code_from(landed):
    """The one-time auth_code out of the URL the browser landed on.

    Accepts the whole redirect URL or a bare code, because both are things
    a person plausibly pastes."""
    landed = str(landed or "").strip()
    codes = parse_qs(urlparse(landed).query).get("auth_code")
    if codes:
        return codes[0]
    if landed and "://" not in landed:
        return landed                      # they pasted just the code
    raise ValueError("no auth_code in that URL — paste the whole address "
                     "you landed on, including ?auth_code=…")


def exchange(creds, landed):
    """Trade the one-time auth_code for the daily access token.

    The auth_code is NOT the access token: it is a single-use voucher,
    valid for minutes, and pasting it straight into access_token gives a
    JWT whose `sub` is "auth_code" and which every API call rejects."""
    session = _session(creds)
    session.set_token(auth_code_from(landed))
    try:
        response = session.generate_token() or {}
    except Exception as exc:                      # network, not Fyers saying no
        raise ValueError(network_hint(exc))
    token = response.get("access_token")
    if not token:
        raise ValueError(f"Fyers refused the auth_code: "
                         f"{response.get('message') or response}")
    return token


FYERS_HOSTS = ("api-t1.fyers.in", "api.fyers.in")


def network_hint(exc):
    """Turn a connection failure into something actionable.

    The SDK passes no timeout, so an unreachable host surfaces as a 60-line
    urllib3 traceback ending in `connect timeout=None` — which reads like a
    bug in this script and is not. The distinction that matters: Fyers
    REFUSING a request is a credentials problem, Fyers being UNREACHABLE is
    a network one, and they need opposite fixes."""
    name = type(exc).__name__
    if "Timeout" not in name and "Connection" not in name:
        return f"{name}: {exc}"

    proxies = {k: v for k, v in os.environ.items()
               if k.lower() in ("http_proxy", "https_proxy", "no_proxy")}
    lines = [
        f"cannot reach Fyers ({name}) — the request never got there, so this is",
        "the network, not your credentials or this script.",
        "",
        f"  HTTPS_PROXY currently set: {proxies.get('https_proxy') or proxies.get('HTTPS_PROXY') or 'no'}",
        "",
        "  Try, in this order:",
        "   1. curl -sS -m 10 -o NUL -w \"%{http_code}\" https://api-t1.fyers.in/api/v3/",
        "      404 means you can reach it; a hang or error means you cannot.",
        "   2. If your office uses a proxy, set it for this shell:",
        "        $env:HTTPS_PROXY = \"http://user:pass@proxyhost:port\"",
        "   3. Ask IT to allow outbound 443 to " + ", ".join(FYERS_HOSTS) + ".",
        "      They sit behind Cloudflare, so the IPs move — allow the NAMES.",
        "   4. Try a phone hotspot. If it works there, it is the office network.",
        "",
        "  The auth code you pasted is now spent either way — log in again",
        "  once the connection works.",
    ]
    return "\n".join(lines)


def reachable(host, timeout=25, attempts=2):
    """(ok, detail) for one host — a plain HTTPS GET, no credentials."""
    import requests

    last = "?"
    for attempt in range(attempts):
        t0 = time.time()
        try:
            r = requests.get(f"https://{host}/api/v3/", timeout=timeout)
            return True, f"HTTP {r.status_code} in {time.time() - t0:.1f}s"
        except Exception as exc:
            last = f"{type(exc).__name__} after {time.time() - t0:.0f}s"
    return False, last


def _write(path, creds, token):
    creds["access_token"] = token
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(creds, fh, indent=2)
        fh.write("\n")
    print(f"\n   Wrote a {len(token)}-character access_token to {path}.")
    print("   It expires at 06:00 tomorrow — run this again then.\n")
    return token


def refresh(path=FYERS_CREDENTIALS_FILE):
    """Walk the login at a terminal, write the new token back, return it."""
    with open(path, encoding="utf-8") as fh:
        creds = json.load(fh)

    # Pasting the auth_code into access_token by hand is the single most
    # common way this goes wrong — it looks like a token and fails as an
    # auth error. If that is what is sitting there, just do the exchange
    # rather than making someone repeat the whole browser login.
    if mf.token_kind(creds.get("access_token", "")) == "auth_code":
        print("   Found an auth_code in access_token — exchanging it "
              "(no new login needed).")
        try:
            return _write(path, creds, exchange(creds, creds["access_token"]))
        except ValueError as exc:
            print(f"   That code could not be exchanged ({exc}).")
            print("   Auth codes expire within minutes — logging in again.\n")

    try:
        url = login_url(creds)
    except ValueError as exc:
        raise SystemExit(f"{path}: {exc}")

    print("\n1. Open this URL and log in to Fyers:\n")
    print("   " + url)
    print("\n2. You will be redirected to a page that may not load — that "
          "is fine.\n   Copy the FULL address bar URL and paste it here.\n")
    try:
        token = exchange(creds, input("   Redirect URL: "))
    except ValueError as exc:
        raise SystemExit(str(exc))

    return _write(path, creds, token)


def check(path=FYERS_CREDENTIALS_FILE):  # noqa: C901
    """Is the Fyers link healthy right now? Prints, returns True/False.

    Run this BEFORE fetching. A dead token otherwise surfaces as a blank
    dashboard with a one-line caption, easy to miss."""
    creds = json.load(open(path, encoding="utf-8"))
    token = str(creds.get("access_token", ""))
    print(f"  client_id    {creds.get('client_id') or 'MISSING'}")
    redirect = creds.get("redirect_uri") or ("not set — needed only to "
                                             "refresh the token here")
    print(f"  redirect_uri {redirect}")
    if not token:
        print("  access_token MISSING — run `python fyers_auth.py`")
        return False
    if mf.token_kind(token) == "auth_code":
        print("  access_token is the AUTH CODE, not the access token — run "
              "`python fyers_auth.py` to exchange it")
        return False
    expiry = mf.token_expiry(token)
    if expiry is None:
        print(f"  access_token {len(token)} chars, but the expiry claim could "
              "not be read — this does not look like a Fyers JWT")
    elif expiry <= datetime.datetime.now():
        print(f"  access_token EXPIRED at {expiry:%d-%m-%Y %H:%M} — "
              "run `python fyers_auth.py`")
        return False
    else:
        left = (expiry - datetime.datetime.now()).total_seconds() / 3600
        print(f"  access_token valid until {expiry:%d-%m-%Y %H:%M} "
              f"({left:.1f}h left)")

    ok = True
    try:
        who = fyersModel.FyersModel(client_id=creds["client_id"], token=token,
                                    is_async=False, log_path="").get_profile()
        if who.get("s") == "ok":
            print(f"  profile      {who['data'].get('name')} "
                  f"({who['data'].get('fy_id')})")
        else:
            print(f"  profile      REFUSED — {who.get('message')}")
            ok = False
    except Exception as exc:                      # network, SDK, anything
        print(f"  profile      call failed — {exc}")
        ok = False

    print(f"  expired-data budget today: {mf.fno_calls_remaining()}/{mf.FNO_DAILY_CAP} calls left")
    return ok


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = sys.argv[1:]
    if "--net" in args:
        print(f"  HTTPS_PROXY: {os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy') or 'not set'}")
        ok_all = True
        for host in FYERS_HOSTS:
            ok, detail = reachable(host)
            ok_all &= ok
            print(f"  {host:<20} {'reachable' if ok else 'UNREACHABLE'}  ({detail})")
        if not ok_all:
            print("\n  Fyers is behind Cloudflare and was confirmed up — so this is a\n"
                  "  local network block. See the hint printed by a failed login, or\n"
                  "  ask IT to allow outbound 443 to the names above.")
        raise SystemExit(0 if ok_all else 1)
    if "--check" in args:
        raise SystemExit(0 if check() else 1)
    refresh()
    check()
