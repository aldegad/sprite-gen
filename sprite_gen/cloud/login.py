# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen login` / `logout` / `whoami` (docs/cloud.md): the sign-in to the opt-in cloud.

`login` is OAuth 2.0's authorization code grant with PKCE (S256) for a native app (RFC 8252): the CLI listens on a
free port of 127.0.0.1, sends the browser to the cloud's authorize page with the challenge of a verifier it keeps,
and trades the code the page redirects back with, and the verifier, for an access and a refresh token. No secret
ships in the CLI. The redirect's `state` is checked before the code is traded, the listener takes the callback on
the loopback address alone, and the tokens are written for their owner alone (`session`) and never printed.

A `--coupon` goes to the authorize page with the sign-in, and the token answer says what came of it
(`coupon_result`): the credits it granted, or why it was not redeemed. A coupon refused does not refuse the sign-in.

`logout` forgets the sign-in kept here and calls nothing. `whoami` asks the cloud who the sign-in is and what
credits it has.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import secrets
import sys
import time
import urllib.parse
import webbrowser
from typing import Any

from . import client, session

AUTHORIZE_PATH = "/oauth/cli/authorize"
CALLBACK_PATH = "/callback"
LOOPBACK = "127.0.0.1"
# How long `login` waits for the browser to come back.
LOGIN_WAIT_SECONDS = 300.0
ME_PATH = "/api/cli/me"
KIND_WHOAMI = "sprite-gen-cloud-whoami"
# Why a coupon was not redeemed, by the code the token answer's `coupon_result.error` names.
COUPON_REFUSALS = {
    "coupon_not_found": "there is no such coupon",
    "coupon_expired": "the coupon has expired",
    "coupon_exhausted": "another account used it up",
    "coupon_already_redeemed": "this account redeemed it already",
    "coupon_rate_limited": "too many coupon tries for now; try it again later",
}
PAGE = ("<!doctype html><html><head><meta charset=\"utf-8\"><title>sprite-gen</title></head>"
        "<body style=\"font-family: system-ui, sans-serif; margin: 3rem;\"><h1>{title}</h1><p>{line}</p></body></html>")


def pkce() -> tuple[str, str]:
    """A code verifier and its S256 challenge (RFC 7636): base64url of the verifier's sha256, unpadded."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class _Listener(http.server.HTTPServer):
    """The loopback listener: it keeps the query of the one callback it takes."""

    answer: dict[str, str] | None = None
    state: str = ""


class _Callback(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802  (the name http.server calls)
        split = urllib.parse.urlsplit(self.path)
        if split.path != CALLBACK_PATH:
            self.send_error(404)
            return
        query = {key: values[0] for key, values in urllib.parse.parse_qs(split.query).items()}
        signed = "code" in query and secrets.compare_digest(query.get("state", ""), self.server.state)
        self.server.answer = query
        page = PAGE.format(title="Signed in" if signed else "Not signed in",
                           line="sprite-gen has the sign-in. You can close this tab and go back to the terminal."
                           if signed else "sprite-gen took no sign-in from this page. Go back to the terminal.")
        body = page.encode("utf-8")
        self.send_response(200 if signed else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:  # the terminal is the CLI's, not the listener's log
        return


def add_login_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--coupon", metavar="CODE", help="a coupon to redeem with the sign-in: the authorize page "
                        "takes it, and what it added is said")
    parser.add_argument("--origin", metavar="URL", default=session.DEFAULT_ORIGIN, help="the cloud to sign in at "
                        f"(default {session.DEFAULT_ORIGIN}); https, or http on this machine alone. The tokens are "
                        "kept with this origin and sent to no other host")
    parser.add_argument("--no-browser", action="store_true", help="open no browser: print the address to open "
                        "(another browser on this machine)")


def run_login(**kwargs: object) -> int:
    args = client.parsed("sprite-gen login", add_login_arguments, kwargs)
    origin = session.checked_origin(args.origin)
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(32)
    listener = _Listener((LOOPBACK, 0), _Callback)
    try:
        listener.state = state
        redirect = f"http://{LOOPBACK}:{listener.server_address[1]}{CALLBACK_PATH}"
        asked = {"code_challenge": challenge, "code_challenge_method": "S256", "redirect_uri": redirect, "state": state,
                 **({"coupon": args.coupon} if args.coupon else {})}
        address = f"{origin}{AUTHORIZE_PATH}?{urllib.parse.urlencode(asked)}"
        print(f"login: open this address to sign in (waiting {LOGIN_WAIT_SECONDS:g}s for it):\n  {address}",
              file=sys.stderr)
        if not args.no_browser and not webbrowser.open(address):
            print("login: no browser opened here; open the address above in one on this machine", file=sys.stderr)
        deadline = time.monotonic() + LOGIN_WAIT_SECONDS
        while listener.answer is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise SystemExit(f"login: nobody finished the sign-in in {LOGIN_WAIT_SECONDS:g}s; nothing was kept. "
                                 f"Run `{session.LOGIN_COMMAND}` again")
            listener.timeout = min(left, 1.0)
            listener.handle_request()
        answer = listener.answer
    finally:
        listener.server_close()

    if not secrets.compare_digest(answer.get("state", ""), state):
        raise SystemExit("login: the answer came back with another state than this sign-in asked with; it is not "
                         "this sign-in's answer, so no code was traded and nothing was kept")
    if "code" not in answer:
        raise SystemExit(f"login: the cloud did not sign in ({answer.get('error', 'no code came back')}); nothing "
                         "was kept")
    status, tokens = session.trade(origin, {"grant_type": "authorization_code", "code": answer["code"],
                                            "code_verifier": verifier, "redirect_uri": redirect})
    if status != 200:
        raise SystemExit(f"login: the cloud refused the code ({status} {session.refused_code(tokens)}); nothing was "
                         "kept")
    record = session.store(origin, tokens)
    user = tokens.get("user") if isinstance(tokens.get("user"), dict) else {}
    lines = [f"signed in as {record['user']['email'] or record['user']['id']} at {origin}"]
    if user.get("credits") is not None:
        lines.append(f"credits: {user['credits']}")
    coupon = tokens.get("coupon_result")
    if isinstance(coupon, dict):
        lines.append(_coupon_line(coupon, args.coupon))
    print("\n".join(lines))
    return 0


def _coupon_line(coupon: dict[str, Any], asked: str | None) -> str:
    """What came of the coupon: `{"ok": true, "code", "granted", "expires_at"}`, or `{"ok": false, "error"}`."""
    code = coupon.get("code") or asked
    if coupon.get("ok") is True:
        until = f", usable until {coupon['expires_at']}" if coupon.get("expires_at") else ""
        return f"coupon {code}: {coupon.get('granted')} credits added{until}"
    error = str(coupon.get("error") or "")
    why = COUPON_REFUSALS.get(error, "the cloud gave no reason")
    return f"coupon {code}: not redeemed ({error or 'no code'}: {why}); the sign-in itself went through"


def add_logout_arguments(parser: argparse.ArgumentParser) -> None:
    del parser  # no flag: it forgets the one sign-in kept here


def run_logout(**kwargs: object) -> int:
    client.parsed("sprite-gen logout", add_logout_arguments, kwargs)
    print("signed out: the sign-in kept here was removed" if session.clear() else "not signed in: nothing to remove")
    return 0


def add_whoami_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print one JSON object")


def run_whoami(**kwargs: object) -> int:
    args = client.parsed("sprite-gen whoami", add_whoami_arguments, kwargs)
    try:
        origin = session.signed_in("whoami")["origin"]
        me = client.call("GET", ME_PATH, who="whoami")
    except session.NotSignedIn as none:
        if args.json:
            client.say({"kind": KIND_WHOAMI, "signed_in": False, "login": session.LOGIN_COMMAND}, [], as_json=True)
        print(str(none), file=sys.stderr)
        return 1
    characters = [c for c in me.get("active_characters") or [] if isinstance(c, dict)]
    account = {key: value for key, value in me.items() if key != "ok"}  # `ok` says it is an answer, not who
    client.say({"kind": KIND_WHOAMI, "signed_in": True, "origin": origin, **account},
               [f"{me.get('email') or me.get('user_id')} at {origin}", f"credits: {me.get('credits')}",
                "characters: " + (", ".join(str(c.get("slug")) for c in characters) or "none")], as_json=args.json)
    return 0
