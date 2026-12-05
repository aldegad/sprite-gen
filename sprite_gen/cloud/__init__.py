# SPDX-License-Identifier: Apache-2.0
"""The opt-in SpriteGen cloud (docs/cloud.md): five commands that work with no local setup.

`login` / `logout` / `whoami` sign in and out (`login`, `session`), `gen --provider cloud` draws a still and
`anim --provider cloud` a state clip or a bridge between two states on the cloud's credits (`still`, `anim`, asked
before each buy: `spend`), `open` shows the animator board (`board`), and `pull` lays a character's approved
frames into a game project, with normal maps drawn here (`pull`, `normals`).

Nothing of it runs unless one of those verbs or `--provider cloud` was asked for. The local providers, their
defaults and their logins are untouched: no other verb reads the sign-in or calls the cloud, and no default leads
here. It needs Python, Pillow and NumPy and none of the local pipeline's programs (ffmpeg, img2webp, RIFE).
"""
