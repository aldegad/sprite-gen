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
  (`gen.retry`).
"""
from __future__ import annotations

import argparse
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
JOB_DONE = "succeeded"
JOB_ENDED = ("failed", "canceled", "cancelled")
INSUFFICIENT_CREDITS = "insufficient_credits"


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


class Refused(SystemExit):
    """The cloud answered a call with a refusal: its status and the cloud's word for it (`code`)."""

    def __init__(self, who: str, method: str, path: str, status: int, answer: Any) -> None:
        self.status, self.code, self.answer = status, session.refused_code(answer), answer
        hint = " (the account has too few credits for it; nothing was bought)" if self.code == INSUFFICIENT_CREDITS else ""
        super().__init__(f"{who}: the cloud refused {method} {path.split('?')[0]}: {status} {self.code}".rstrip() + hint)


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
        if 200 <= status < 300 and isinstance(answer, dict):
            return answer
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
            raise JobEnded(f"{who}: job {job_id} {status}" + (f": {job['error']}" if job.get("error") else ""), job)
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
            status, said = refused.code, f"was refused ({refused.code})"
            again = status in retry.GET_AGAIN
        except xai.NO_ANSWER as lost:
            said, again = f"got no answer ({xai.no_answer_reason(lost)})", True
        if not again or sends >= SENDS:
            raise SystemExit(f"{who}: the download of {what} {said}; nothing was changed")
        wait = retry.backoff(sends)
        print(f"{who}: the download of {what} {said}; asking again in {wait:g}s", file=sys.stderr)
        _sleep(wait)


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
