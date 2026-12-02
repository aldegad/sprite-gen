# SPDX-License-Identifier: Apache-2.0
"""The calls the cloud verbs make (docs/cloud.md): JSON to `/api/cli/*` on the signed-in origin, the wait for a job,
and the bytes of a file the cloud hands back.

The transport is the engine's one JSON transport (`gen.xai.http_json`). What is the cloud's own:

- the bearer token goes to the origin signed in at and nowhere else. A file address on another host (a signed
  bundle or picture) is fetched with no credential (`fetch`), and the token is not carried over a redirect, which
  urllib would otherwise follow to any host with the request's headers;
- a 401 is answered once by a token trade and the call made again (`session.refresh`);
- a request that got no answer is sent again when sending it twice buys nothing twice: a GET, a quote, and a paid
  POST under its `Idempotency-Key`, which the cloud answers with the job the first one made. That is the
  difference from the local providers' calls, where a request that may have been taken is never sent again
  (`gen.retry`);
- an answer is the cloud's when it carries `"ok": true`, as every success of its contract does (a first paid start
  is 202, the same request again 200, both with one body). A refusal is `{"ok": false, "error": <code>}`, and the
  line that says it says what the code means where the code alone does not say what to do (`HINTS`), with the
  fields some refusals carry (`state_not_ready`: `state_id`, `reason`; `result_expired`: `expires_at`).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping

from sprite_gen.gen import retry, xai
from sprite_gen.gen.base import print_json
from sprite_gen.util.cli_kwargs import namespace_from_kwargs

from . import session

SENDS = 3  # a request with no answer is sent this many times at most
HTTP_TIMEOUT_SECONDS = xai.HTTP_TIMEOUT_SECONDS
POLL_SECONDS = 2.5  # between two asks for a job
# A job is queued, running, succeeded or failed (the cloud's four): it is asked for until one of the last two.
JOB_DONE = "succeeded"
JOB_ENDED = ("failed",)
INSUFFICIENT_CREDITS = "insufficient_credits"
BUNDLE_CHANGED = "bundle_changed"
# What a refusal's code means for the person who ran the verb, where the code alone does not say what to do. A
# `{name}` is a field the refusal carries. A code that means one thing on one route is keyed by the code and the
# route's last part as well, and that comes first.
HINTS: dict[str | tuple[str, str], str] = {
    INSUFFICIENT_CREDITS: "the account has too few credits for it; nothing was bought",
    "idempotency_key_reused": "that Idempotency-Key was given to another request (another prompt, character, state, "
                              "length or route) and answers that one alone; nothing was bought. Run it without "
                              "--idempotency-key, or under a new one",
    ("invalid_base_id", "states"): "there is no still to film from: name one with --still, or give the character "
                                   "its standing still first (`sprite-gen gen --provider cloud --character SLUG`)",
    ("invalid_base_id", "stills"): "the job the --ref receipt names is not one the cloud takes as a still; draw the "
                                   "reference with `gen --provider cloud` and pass that",
    "still_not_ready": "the still is still being drawn; run it again once it is done",
    "state_not_ready": "state {state_id} has no frames to play yet ({reason}); a bridge is filmed from frames of "
                       "both its states. See it on the board (`sprite-gen open`), and run it again once they are done",
    "bundle_empty": "there is nothing to pull: no state has frames to play, or with --only-approved none is "
                    "approved yet. Approve one on the board (`sprite-gen open`)",
    "result_expired": "its result was kept until {expires_at} and is gone",
}


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def hint(code: str, answer: Any, path: str = "") -> str:
    """What a refusal's `code` on `path` means (`HINTS`), with the fields `answer` carries, or nothing."""
    said = HINTS.get((code, path.split("?")[0].rstrip("/").rsplit("/", 1)[-1])) or HINTS.get(code)
    if said is None:
        return ""
    fields = answer if isinstance(answer, dict) else {}
    return " (" + said.format_map({name: fields.get(name, "?") for name in ("state_id", "reason", "expires_at")}) + ")"


class Refused(SystemExit):
    """The cloud answered a call with a refusal: its status and the cloud's word for it (`error`; not `code`,
    which is the line SystemExit prints)."""

    def __init__(self, who: str, method: str, path: str, status: int, answer: Any) -> None:
        error = session.refused_code(answer)
        super().__init__(f"{who}: the cloud refused {method} {path.split('?')[0]}: {status} {error}".rstrip()
                         + hint(error, answer, path))
        self.status, self.error, self.answer = status, error, answer


class FetchRefused(SystemExit):
    """The address of a file the cloud handed back answered with a refusal: its status and the cloud's word for it
    (`error`, from its `{"ok": false, "error": ...}` body where it sent one)."""

    def __init__(self, line: str, status: int, error: str) -> None:
        super().__init__(line)
        self.status, self.error = status, error


class JobEnded(SystemExit):
    """A job the cloud ended without a result. `job` is its last answer."""

    def __init__(self, line: str, job: dict[str, Any]) -> None:
        super().__init__(line)
        self.job = job


class JobUnfinished(SystemExit):
    """The wait for a job ran out while it was still being made. `job` is its last answer."""

    def __init__(self, line: str, job: dict[str, Any]) -> None:
        super().__init__(line)
        self.job = job


def call(method: str, path: str, body: dict[str, Any] | None = None, *, who: str,
         idempotency_key: str | None = None, safe: bool = False) -> dict[str, Any]:
    """One call to the signed-in origin: its JSON answer, or `Refused`. `safe` says a POST buys nothing (a quote),
    so it may be sent again like a GET."""
    record = session.signed_in(who)
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
    again = method == "GET" or safe or idempotency_key is not None
    sends, traded = 0, False
    while True:
        sends += 1
        try:
            # The token is this origin's: it is not carried to an address the answer redirects to.
            status, answer = xai.http_json(method, record["origin"] + path, record["access_token"], body,
                                           timeout=HTTP_TIMEOUT_SECONDS, headers=headers, auth_on_redirect=False)
        except xai.TransportError as lost:
            if again and sends < SENDS:
                wait = retry.backoff(sends)
                print(f"{who}: {method} {path.split('?')[0]} got no answer ({lost.reason}); asking again in {wait:g}s"
                      + (" under the same Idempotency-Key, so nothing is bought twice" if idempotency_key else ""),
                      file=sys.stderr)
                _sleep(wait)
                continue
            raise SystemExit(f"{who}: {record['origin']} gave no answer to {method} {path.split('?')[0]} "
                             f"({lost.reason})"
                             + (f"; run it again with --idempotency-key {idempotency_key} to ask again without "
                                "buying twice" if idempotency_key else "")) from lost
        if status == 401 and not traded:
            record, traded = session.refresh(record, who), True
            continue
        if 200 <= status < 300:
            if isinstance(answer, dict) and answer.get("ok") is True:
                return answer
            raise SystemExit(f"{who}: {record['origin']} answered {method} {path.split('?')[0]} with {status} and no "
                             '"ok": true, which every answer of the cloud carries; the answer was not used')
        raise Refused(who, method, path, status, answer)


def wait_job(job_id: str, *, who: str, timeout: float) -> dict[str, Any]:
    """Ask for `job_id` until it is done: its last answer. `JobEnded` where the cloud ended it without a result,
    `JobUnfinished` where `timeout` seconds pass first (the job goes on in the cloud)."""
    deadline = time.monotonic() + timeout
    said = None
    while True:
        job = call("GET", f"/api/cli/jobs/{urllib.parse.quote(job_id, safe='')}", who=who)
        status = job.get("status")
        now = (status, job.get("stage"))
        if now != said:
            said = now
            print(f"{who}: job {job_id} {status}" + (f" ({job['stage']})" if job.get("stage") else ""), file=sys.stderr)
        if status == JOB_DONE:
            return job
        if status in JOB_ENDED:
            raise JobEnded(f"{who}: job {job_id} {status}" + (f": {job['error']}" if job.get("error") else "")
                           + (f" ({job['error_message']})" if job.get("error_message") else ""), job)
        if time.monotonic() + POLL_SECONDS > deadline:
            raise JobUnfinished(f"{who}: job {job_id} is still {status} after {timeout:g}s; it goes on in the cloud"
                                + (f" ({job['board_url']})" if job.get("board_url") else ""), job)
        _sleep(POLL_SECONDS)


def fetch(address: str, *, who: str, what: str) -> bytes:
    """The bytes at an address the cloud handed back, read whole. The bearer token goes with it only on the
    signed-in origin: an address on another host is a signed one and is asked for with no credential."""
    record = session.signed_in(who)
    target = urllib.parse.urljoin(record["origin"] + "/", address)
    split, home = urllib.parse.urlsplit(target), urllib.parse.urlsplit(record["origin"])
    if split.scheme not in ("http", "https"):
        raise SystemExit(f"{who}: the cloud named {what} at an address that is not http(s); nothing was fetched")
    if session.in_the_clear(split):
        raise SystemExit(f"{who}: the cloud named {what} at a plain http address on another machine "
                         f"({split.hostname}); a file is not read in the clear, so nothing was fetched")
    request = urllib.request.Request(target)
    if (split.scheme, split.netloc) == (home.scheme, home.netloc):
        # Not carried over a redirect: the origin may answer with the signed address of the file on another host.
        request.add_unredirected_header("Authorization", f"Bearer {record['access_token']}")
    sends = 0
    while True:
        sends += 1
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                return xai.read_whole(response, HTTP_TIMEOUT_SECONDS, None)
        except urllib.error.HTTPError as refused:
            status, code = refused.code, _refusal_code(refused)
            said, again = f"was refused ({status}{' ' + code if code else ''})", status in retry.GET_AGAIN
        except xai.NO_ANSWER as lost:
            status, code = None, ""
            said, again = f"got no answer ({xai.no_answer_reason(lost)})", True
        if not again or sends >= SENDS:
            line = f"{who}: the download of {what} {said}; nothing was changed"
            if status is not None:
                raise FetchRefused(line, status, code)
            raise SystemExit(line)
        wait = retry.backoff(sends)
        print(f"{who}: the download of {what} {said}; asking again in {wait:g}s", file=sys.stderr)
        _sleep(wait)


def _refusal_code(refused: urllib.error.HTTPError) -> str:
    """The cloud's word for a refused download, from the `{"ok": false, "error": ...}` body it answers with."""
    try:
        return session.refused_code(json.loads(refused.read(64 * 1024) or b"null"))
    except (OSError, ValueError):
        return ""


def parsed(prog: str, add_arguments: Callable[[argparse.ArgumentParser], None],
           kwargs: Mapping[str, object]) -> argparse.Namespace:
    """A cloud verb's keyword arguments read as its command line would be (`util.cli_kwargs`)."""
    parser = argparse.ArgumentParser(prog=prog)
    add_arguments(parser)
    return namespace_from_kwargs(parser, kwargs)


def say(payload: dict[str, Any], lines: list[str], *, as_json: bool) -> None:
    """A cloud verb's result on stdout: the one JSON object with `--json` (the engine's report writer), else the
    lines a person reads. Progress and questions are stderr's."""
    if as_json:
        print_json(payload)
    else:
        print("\n".join(lines))
