# SPDX-License-Identifier: Apache-2.0
"""`sprite-gen open` (docs/cloud.md): the animator board in the browser, where clips are looked at, cut and approved.

It builds the board's address (a character's board with `--character`, one state of it with `--state`) at the
origin signed in at, or the documented one where there is no sign-in, prints it and opens it. It calls nothing:
the browser has its own sign-in. `--print-url` prints and opens nothing (a terminal with no browser, an agent
handing the address on).
"""
from __future__ import annotations

import argparse
import sys
import urllib.parse
import webbrowser

from . import client, names, session

WHO = "open"
BOARD_PATH = "/animator"


def board_url(origin: str, character: str | None = None, state: str | None = None) -> str:
    address = origin + BOARD_PATH
    if character:
        address += "/" + urllib.parse.quote(character, safe="")
    if state:
        address += "?" + urllib.parse.urlencode({"state": state})
    return address


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--character", metavar="SLUG", help="this character's board")
    parser.add_argument("--state", metavar="NAME", help="with --character: this state of it")
    parser.add_argument("--print-url", action="store_true", help="print the address and open nothing")


def run(**kwargs: object) -> int:
    args = client.parsed("sprite-gen open", add_arguments, kwargs)
    if args.state and not args.character:
        raise SystemExit("open: --state names a state of a character; pass --character with it")
    character = names.slug(args.character, who=WHO) if args.character else None
    state = names.state(args.state, who=WHO, flag="--state") if args.state else None
    kept = session.read()
    address = board_url(kept["origin"] if kept else session.DEFAULT_ORIGIN, character, state)
    print(address)
    if args.print_url:
        return 0
    if not webbrowser.open(address):
        print("open: no browser opened here; open the address above, or pass --print-url to only print it",
              file=sys.stderr)
        return 1
    return 0
