# The opt-in SpriteGen cloud: five commands with no local setup

> Owns: `sprite-gen login` / `logout` / `whoami`, `gen --provider cloud`, `anim --provider cloud`, `open` and `pull`: the sign-in and its token file, no silent spend (the quote, the confirmation, exit code 2), the `Idempotency-Key`, a cloud still's chroma background and its keying here, a cloud still's receipt, the `anim` spec file, what a refusal says, the pull's checks and folder swap, `--with-normals`, the requests each verb sends, and what the cloud leaves alone · Index: [docs/README.md](README.md)

```bash
sprite-gen login                                   # once: sign in in the browser
sprite-gen gen --provider cloud --character caryl --prompt "..." --transparent --out concept/caryl.png --yes
sprite-gen anim --provider cloud --character caryl --state Run --prompt "a jogging run cycle" --yes
sprite-gen open --character caryl                  # look at the clips, cut and approve them on the board
sprite-gen pull --character caryl --out Assets/Art/Anim/caryl --sprites-out Assets/Art/Sprites --only-approved --with-normals
```

The cloud makes a character's still and its motion clips on its own machines, on
credits, and hands the approved frames back as the folder a game engine imports. It
needs Python, Pillow and NumPy on this machine and nothing else: no ffmpeg, no
`img2webp`, no RIFE, no provider login and no API key.

## What it leaves alone

The cloud is opt-in and stays out of everything else.

- It runs only for the verbs on this page and for `--provider cloud`. No other verb
  reads the sign-in or calls the cloud's origin.
- `cloud` is not one of `gen`'s providers (`gen.PROVIDERS`). It is never a default:
  `SPRITE_GEN_DEFAULT_PROVIDER=cloud` is refused as an unknown provider, `defaults
  save` cannot save it, and `gen-set`, `logo`, `video`, rerolls and the guided
  workflow do not take it.
- A run on codex, grok, openai, higgsfield or antigravity is the run it was before:
  the same defaults, the same logins, the same files. `gen` loads the cloud's code
  only inside the branch `--provider cloud` takes.
- `anim` has one provider and one model, and both are named: `--provider cloud` is
  required and `--model` takes `magi_2` alone.

`tests/cloud/test_cloud_untouched.py` holds each of these, and runs the five commands
end to end with none of ffmpeg, `img2webp` and `rife-ncnn-vulkan` on `PATH`.

## Signing in

```bash
sprite-gen login [--coupon CODE] [--origin URL] [--no-browser]
sprite-gen logout
sprite-gen whoami [--json]
```

`login` is OAuth 2.0's authorization code grant with PKCE (S256) for a native app
(RFC 8252). The CLI listens on a free port of `127.0.0.1`, opens the cloud's
authorize page with the challenge of a verifier it keeps, and trades the code the
page redirects back with, and the verifier, for an access token and a refresh
token. No secret ships in the CLI.

- The redirect's `state` is checked before the code is traded. An answer with
  another state is refused and nothing is kept.
- `--no-browser` opens none and prints the address on stderr. Open it in a browser
  on this machine: the redirect comes back to `127.0.0.1`.
- `--coupon CODE` goes to the authorize page with the sign-in, and `login` says what
  came of it: the credits it added, or why it was not redeemed (`coupon_not_found`,
  `coupon_expired`, `coupon_exhausted`: another account used it up,
  `coupon_already_redeemed`: this account did, `coupon_rate_limited`: too many tries
  for now). A coupon that is not redeemed does not refuse the sign-in.
- `login` waits five minutes for the browser to come back, then ends with nothing
  kept.

The tokens are kept in `cloud-auth.json` beside the saved defaults:
`$SPRITE_GEN_CONFIG_DIR`, else `~/.config/sprite-gen`
([user-workflow.md](user-workflow.md)). The file is written for its owner alone
(mode 0600) and is never printed. It holds the access token, the refresh token,
when the access token ends, who signed in, and the origin that issued them.

The tokens go to that origin and to no other host. `--origin` names another cloud
(a staging deployment); it is `https`, or `http` on this machine alone, so a token
is never sent in the clear. A file the cloud hands back at another host (a signed
download) is fetched with no credential, and a token is not carried over a
redirect: a call the origin redirects elsewhere arrives there without it. A file
named at plain `http` on another machine is not fetched.

An access token within a minute of its end is traded for a new pair before the
call, and one the cloud refuses (401) is traded once and the call made again. The
refresh token is single-use: each trade ends it and brings the next. Two processes
that hold the same pair do not spend it twice: the trade and the write of the new
pair are made under a file lock, and the process that waited reads the pair the
other one wrote. A refresh the cloud refuses ends the sign-in, and the line names
`sprite-gen login`.

`logout` removes the file and calls nothing. `whoami` asks the cloud who the
sign-in is, its credits and its characters; signed out it exits 1 having called
nothing, and with `--json` prints `{"signed_in": false, ...}`.

## No silent spend

`gen --provider cloud` and `anim --provider cloud` spend credits. Three steps stand
before each buy, in this order:

1. **The gate, before any request.** A run with neither `--yes` nor a person at the
   terminal is refused with exit code **2**, and nothing is sent. A person is at the
   terminal when stdin and stderr are both a terminal; an agent's call is not.
2. **The quote.** The price is asked (`POST /api/cli/quote`) and said with the
   balance on stderr: `gen: one cloud still costs 6 credits; the balance is 800`.
3. **The confirmation.** Too few credits ends the run with nothing bought. With
   `--yes` the buy goes on. Without it the person is asked `[y/N]`, and anything
   but yes ends the run with exit code 2.

`--dry-run` does the first two and stops: it prints the quote
(`"kind": "sprite-gen-cloud-quote"`, `"bought": false`) and buys nothing. An agent
runs `--dry-run` to see the price and `--yes` to buy.

Every paid request carries an `Idempotency-Key`, which the cloud holds a buy to: the
same key again answers with the job the first one made and charges nothing. So a
paid request that got no answer is sent again under its key, up to three times,
and is charged once. This is the one place the engine sends a request again that
may have been taken; a local provider's request has no such key and is never sent
twice ([gen.md](gen.md#a-refused-request-sent-again)).

`--idempotency-key KEY` names the key (8 to 128 letters, digits, `_` and `-`);
without it each run makes its own. A run that ended without an answer says the key
it used, and running the same command again with that key buys nothing again. The
report holds the key under `idempotency_key`.

## `gen --provider cloud`: one still

```bash
sprite-gen gen --provider cloud --prompt "..." --out DEST.png [--character SLUG]
    [--transparent] [--chroma-key green|magenta] [--direction VIEW]
    [--quality LEVEL] [--aspect-ratio 1:1] [--ref CLOUD_STILL.png]
    [--report REPORT.json] [--yes | --dry-run] [--idempotency-key KEY] [--json]
```

`gen` hands the request to the cloud and runs none of its local pipeline: the cloud
draws the still and stores it. It draws a square still on a flat chroma background,
green unless `--chroma-key magenta` (for a character that is green itself), and
delivers it as drawn: the cloud keys nothing.

- Without `--transparent` the picture is published as it came, on its chroma
  background, as a verified PNG.
- With `--transparent`, a picture with no transparent pixel is keyed here on the key
  the cloud named (`chroma_key`), by the engine's own matte (`chroma.key_transparent`),
  and the cut-out is published. One whose background is not that key is not keyed
  (the matte would take the figure with the ground) and nothing is published. A
  picture that comes back transparent already is not keyed again. The result is held
  to the engine's judgment of an alpha band: none is not published, and a transparent
  part that is small or off the border is published and said on stderr.

| Flag | On the cloud |
|---|---|
| `--prompt`, `--prompt-file`, `--out`, `--report` | as on every provider; the prompt is sent as written, 1 to 2000 characters |
| `--character SLUG` | the cloud character the still belongs to (1 to 40 of `a-z`, `0-9`, `_`, `-`, a letter or digit at each end). Its first still is its standing still |
| `--transparent` | sent as `transparent`, and the chroma background keyed here (above) |
| `--chroma-key green\|magenta` | the background it is drawn on, sent as `chroma_key`; left out, the cloud's green |
| `--direction VIEW` | the view, sent as `direction` (`side`, `front`, `back`, `front_diagonal`, `back_diagonal`); left out, the cloud's `side`. The cloud writes that view's sentence itself, so none is added to the prompt |
| `--quality` | sent when given: `low`, `medium`, `high`, `xhigh` or `max`; left out, the cloud's `medium` |
| `--aspect-ratio` | `1:1` alone, sent when given |
| `--ref` | one, and a still the cloud made: it is named by its job (see the receipt below) |
| `--yes`, `--dry-run`, `--idempotency-key` | [no silent spend](#no-silent-spend) |
| `--json` | accepted on every provider: the report on stdout is one JSON object already |
| `--model`, `--resolution`, `--size`, `--mask`, `--alpha-mode`, `--decontam`, `--facing-fix`, `--trim-alpha`, `--layout-guide`, `--white-check`, `--keep-session`, `--workdir` | refused by name before anything is sent: each steers the local pipeline, which the cloud does not run |
| `--facing`, `--handed`, `--body-plan` | refused by name before anything is sent: the still request has no field for them, and a second view sentence in the prompt would contradict the cloud's |

An `--aspect-ratio` other than `1:1`, `--quality auto` and a prompt over 2000
characters are refused before anything is sent, as the cloud would refuse them.
`--chroma-key` on a local provider is the key it always was: magenta unless named.

`--character`, `--yes`, `--dry-run` and `--idempotency-key` are the cloud's alone. On
a local provider each is refused by name before the provider runs.

The still is waited for, up to 600 seconds. One still being drawn when the wait
runs out goes on in the cloud: nothing is published, the run exits 1 and names the
`--idempotency-key` that fetches it, and the same command under that key buys
nothing again.

The report is `"kind": "sprite-gen-cloud-still-report"` with `provider` `cloud`,
`out`, `job_id`, `charged_credits`, the `quote`, the `idempotency_key`, the
`receipt`, the `chroma_key` the cloud drew it on, `keyed` (whether that background
was taken out here) and, with `--transparent`, the `alpha` verdict.

### The receipt beside a cloud still

The cloud's CLI API takes no upload. `anim --still` and `gen --ref` name a still by
the job that made it, so a file on disk has to say which job that was. `gen
--provider cloud` writes that beside the picture, as `<out>.cloud.json`: the origin,
the job, the character, the `chroma_key` it was drawn on, whether it was `keyed`
here, and the published picture's sha256.

A still passed to `--still` or `--ref` is refused, with nothing sent, when it has no
receipt, when its bytes are not the ones the receipt was written for (the cloud
would work from its own copy, not the edited one), and when it was made at another
origin than the one signed in at. Keep the receipt with the picture when moving it.

## `anim --provider cloud`: motion clips on MAGI-2

```bash
# one state, from the character's standing still or from a still the cloud made
sprite-gen anim --provider cloud --character caryl --state Run --prompt "a jogging run cycle"
    [--still concept/caryl.png] [--kind loop|oneshot|phased] [--duration 4]

# a bridge between a frame of one state and a frame of another
sprite-gen anim --provider cloud --character caryl --bridge IdleToRun --from Idle:last --to Run:first --prompt "pushes off into a run"
sprite-gen anim --provider cloud --character caryl --bridge Turn --from Idle:first --to Idle:mirror:first --prompt "turns around"

# several of both, quoted together and confirmed once
sprite-gen anim --provider cloud --character caryl --spec anim_plan.json
```

Every clip is MAGI-2. `--model` takes `magi_2` alone and is the default;
`--duration` is whole seconds, 4 by default, from 4 to 30 (another length is
refused before anything is sent).

- **A state** (`--state NAME`) starts from a still: `--still PATH`, one the cloud
  made, or, without it, the character's standing still (its first still; a
  character with none is refused by the cloud with `invalid_base_id`). `--kind`
  says how it plays: `loop` (default), `oneshot` or `phased`.
- **A bridge** (`--bridge NAME --from STATE[:ANCHOR] --to STATE[:ANCHOR]`) starts
  from frames of the two states it joins, so it takes no `--still`, and both states
  must have frames to play (else the cloud refuses it with `state_not_ready`). An
  anchor is `first`, `last` or `frame:N`, and `mirror:` before it takes that frame
  turned over. Left out, a bridge leaves its first state at `last` and enters the
  next at `first`.
- `--prompt` says what the motion is, 1 to 2000 characters. The cloud requires it,
  so a clip without one is refused before anything is sent.
- A state's or bridge's name is a letter, then up to 31 letters, digits and `_`: it
  becomes a folder of the export and a state of the game's animator.

The clips are waited for (`--wait`, the default), each up to `--timeout` seconds
(900). `--no-wait` returns once they are queued. A clip still being made when the
wait runs out goes on in the cloud; the run says its job, exits 1, and names the
`--idempotency-key` that waits for it again and buys nothing twice. A clip that
failed is not made by its key again: the key answers with the same job, and the run
says the cloud's reason (`error`, `error_message`).

The report is `"kind": "sprite-gen-cloud-anim-report"`: the `quote` and one entry
in `items` for each clip, with its `type` (`state` or `bridge`), `name`,
`idempotency_key`, `state_id` or `transition_id`, `job_id`, `board_url` and
`status`. The exit code is 0 only when every clip is `succeeded` (or, with
`--no-wait`, taken by the cloud and not ended: `queued` or `running`).

Nothing is drawn or cut here. The frames are cut, looked at and approved on the
board (`sprite-gen open`) and come to the project with `sprite-gen pull`.

### The spec file

```json
{
  "character": "caryl",
  "still": "concept/caryl.png",
  "duration": 4,
  "states": [
    {"name": "Idle", "prompt": "breathing idle"},
    {"name": "Attack1", "kind": "oneshot", "prompt": "a wide slash", "duration": 6, "still": "concept/caryl_attack.png"}
  ],
  "bridges": [
    {"name": "Turn", "from": "Idle:first", "to": "Idle:mirror:first", "prompt": "turns around"},
    {"name": "IdleToRun", "from": "Idle", "to": "Run", "prompt": "push off into a jog"}
  ]
}
```

| Key | What it holds |
|---|---|
| `character` | optional; when there, it is `--character` or the spec is refused |
| `still` | optional: the still every state starts from unless it names its own; left out, the character's standing still |
| `model` | optional; `magi_2` or the spec is refused |
| `duration` | the length of every clip that names none, 4 to 30 |
| `states[]` | `name`, `prompt`; optional `kind`, `still`, `duration` |
| `bridges[]` | `name`, `from`, `to`, `prompt`; optional `duration` |

A clip's own value comes before the file's and the file's before the flag's
(`--still`, `--duration`). Paths are read from the spec file's folder. A key the
table does not name is refused, as is one name used twice. `--kind`, `--from`,
`--to` and `--prompt` describe one clip and are refused with `--spec`.

The price of the whole spec is asked and said as one sum, and confirmed once. Each
clip is bought under its own key, `<key>-<state|bridge>-<name>`, so a spec run
again under the same `--idempotency-key` buys nothing twice. When the cloud refuses
one clip, the clips after it are not sent (`not_sent`) and the run exits 1.

A bridge over a state of the same spec waits for it: the states are bought first,
the ones a bridge joins are waited for, and then the bridges are bought (the rest
are made side by side meanwhile). With `--no-wait` nothing is waited for, so the
cloud refuses such a bridge with `state_not_ready`; the same command under the same
`--idempotency-key` once the states are done buys the bridge and nothing again.

## What a refusal says

A refusal is the status and the cloud's code, on stderr:
`pull: the cloud refused GET /api/cli/characters/caryl/bundle: 409 bundle_empty (...)`.
Where the code alone does not say what to do, the line says it, with the fields the
refusal carries:

| Code | What the line adds |
|---|---|
| `insufficient_credits` (402) | too few credits; nothing was bought |
| `idempotency_key_reused` (409) | the key was given to another request (another prompt, character, state, length or route) and answers that one alone; run it without `--idempotency-key` or under a new one |
| `invalid_base_id` (400) | no still to film from: pass `--still`, or give the character its standing still first |
| `still_not_ready` (409) | the still is still being drawn |
| `state_not_ready` (409) | which state (`state_id`) has no frames to play yet and why (`reason`: `clip_running`, `clip_failed`, `clip_gone`, `no_clip`, `no_frames`) |
| `bundle_empty` (409) | nothing to pull: no state has frames, or with `--only-approved` none is approved; approve one on the board |
| `result_expired` (410) | until when the result was kept (`expires_at`) |

Every answer of the cloud's carries `"ok": true`; a success answer without it (another
service at the origin, a proxy's page) is not used, and the run exits 1.

## `open`: the animator board

```bash
sprite-gen open [--character SLUG] [--state NAME] [--print-url]
```

It prints the board's address and opens it in the browser: the board of the origin
signed in at, a character's with `--character`, one state of it with `--state`. It
calls nothing, since the browser has its own sign-in. `--print-url` prints and opens
nothing.

## `pull`: the approved frames into the project

```bash
sprite-gen pull --character SLUG --out DIR [--sprites-out DIR] [--only-approved]
    [--with-normals] [--dry-run] [--json]
```

`--out` is the character's animation folder in the game project (in Unity,
`Assets/.../Anim/<character>`). The pull:

1. asks for the bundle (`GET /api/cli/characters/:slug/bundle`), downloads the zip
   and checks it against the sha256 the cloud named. The download address is the
   bundle as it was asked for: when the character is edited after that, the cloud
   answers it 409 `bundle_changed`, and the pull asks for the bundle again, once (a
   second change ends the run with nothing changed);
2. reads the zip in memory and holds it to the export contract before anything is
   written (below);
3. builds the new folder beside `--out`: the bundle's files, the normal maps with
   `--with-normals`, the record of what it wrote, and the files of the old folder
   the pull did not write;
4. swaps the folder in whole, so the project never holds half of an export;
5. with `--sprites-out`, lays the base still there, keyed off its chroma
   background, and merges the pivots.

A failure at any step before the swap leaves the project as it was. `--dry-run`
does steps 1 and 2 and says what the rest would change.

### The export contract

The bundle is the tree the game project's importer reads:

```
anim.json                    the character and its states
<State>/<state>_NN.png       each state's frames, at the paths anim.json names
effects_manifest.json        optional
pivots.json, <slug>.png      optional: the base still (on its chroma background) and its pivot, for --sprites-out
```

`anim.json` is read by Unity's `JsonUtility`, which reads no nested array and no
dictionary, takes a field of another type as its default without a word, and skips
a field its class does not declare. So the pull checks every declared field and
refuses a bundle that would import wrongly in silence:

| Field | Held to |
|---|---|
| `character` | the slug that was pulled |
| `height`, `ppu` | positive numbers |
| `pure_motion` | true or false |
| `states` | a list of states, not empty, each name once |
| a state's `name`, `clip` | text; the name not empty |
| `files` | a flat list of frame paths inside the folder, each one in the bundle and a PNG |
| `loop` | true or false |
| `pivot` | two numbers |
| `fps` | a positive number |
| `phase_marks`, `foot_speeds` | where there: a flat list of numbers |
| `footfalls` | where there: a flat list of whole numbers |
| `after` | where there: a flat list of state names |
| `ground_speed` | where there: a number |

A field the importer's classes do not declare is let through. A zip entry that
leaves the folder (`..`, an absolute path), a link, and an entry the contract does
not name are never written; the first two refuse the bundle.

### What the swap keeps

A game engine keeps its own files in the folder: Unity writes a `.meta` beside every
asset, and the clips and controllers it builds. The swap takes the files an export
wrote and leaves the rest.

- **The export's files** are the ones the last pull recorded in
  `.spritegen-sync.json`, or, in a folder exported another way, the frames its
  `anim.json` names. A frame's normal map (`_n.png`) counts with its frame. These
  are replaced by the new bundle's; the ones the new bundle does not hold are
  removed.
- **Every other file is kept** where it was, with its bytes: `Idle.anim`,
  `caryl.controller`, a note.
- A `.meta` goes with what it is the meta of. The `.meta` of a frame that is gone,
  and of a state folder that is gone, is removed; the `.meta` of a frame that stays
  is kept, so its import settings and its GUID stay.

`.spritegen-sync.json` records the character and its id (the bundle's `character`
object), the cloud's revision and the bundle's sha256, when it was pulled, and every
file the pull wrote. `--dry-run` reports the
same four lists a pull does: `added`, `updated`, `removed`, `kept`.

Two folders are refused before anything is asked: one that holds another
character's export, and one that is not empty and holds neither
`.spritegen-sync.json` nor `anim.json` (the pull replaces the folder it is given, so
a folder that is not an export is not taken for one). The folder's name is the
character Unity's importer reads; a `--out` named otherwise is said as a warning.

### `--sprites-out`: the base still and the pivots

The base still (`<slug>.png`) and its pivot belong to the project's stills folder,
not the animation folder. With `--sprites-out DIR` the still is laid there and the
bundle's pivots are merged into the `pivots.json` already there: every key it has is
kept, in its place, and the bundle's keys are added or updated. A `pivots.json` that
is not an object stops the pull before anything is written. Without `--sprites-out`
neither is written, and the report names them under `skipped`.

The frames come with their background out; the base still comes on the chroma key
it was drawn on. The bundle's answer says so: `base_still` names its file, its
`chroma_key` and `"keyed": false` (or is `null` where the character has no base
still). The pull keys it here, as `gen --transparent` keys a still, before it is laid
and before its normal map is drawn, so the still is a cut-out and the map has a
silhouette to bend (drawn from the opaque still it would be flat). A still whose
background is not the key `base_still` names, a key the pull does not know, and a
`base_still` the zip does not hold stop the pull before anything is written. The
report's `base_still` holds its file, its key and `keyed_here`.

### `--with-normals`: normal maps drawn here

`--with-normals` draws a tangent-space normal map (`<name>_n.png`) beside every
frame, and beside the base still with `--sprites-out` (from the still keyed here). It runs on this machine, on
Pillow and NumPy alone, and costs no credit.

A painted sprite is flat, so a 2D light has nothing to light. Two heights are added
up: the distance from the silhouette's edge bent into a quarter circle (limbs and
cloth become round, and past 30 pixels the body faces the camera), and the
painting's own luminance, band-passed (plate edges, folds and hair strands stand
out; wide painted shading is taken out). The map is x right, y up, z toward the
camera. Under full transparency it is the flat normal, and the same frame always
gives the same map, so a pose that holds does not shimmer.

The numbers are those of the game project the export contract was written against.
A frame whose standing body is 380 px tall is drawn at scale 1; the lengths scale
with `ppu × height` of `anim.json` for frames, and with the picture's height for
the still.

## The requests each verb sends

Every call goes to the origin signed in at, with `Authorization: Bearer <access
token>` and no cookie. A success is JSON with `"ok": true` (a first paid start is
202, the same request again under its key 200, with one body); a refusal is
`{"ok": false, "error": "<code>"}` with its status, and the line the verb prints
names both ([what a refusal says](#what-a-refusal-says)).

| Verb | Request | Body or query |
|---|---|---|
| `login` | browser: `GET /oauth/cli/authorize` | `code_challenge`, `code_challenge_method=S256`, `redirect_uri=http://127.0.0.1:<port>/callback`, `state`, `coupon` when given |
| `login` | `POST /api/cli/token` (no bearer) | `{"grant_type": "authorization_code", "code", "code_verifier", "redirect_uri"}` |
| any, to refresh | `POST /api/cli/token` (no bearer) | `{"grant_type": "refresh_token", "refresh_token"}` |
| `whoami` | `GET /api/cli/me` | |
| `gen`, `anim` | `POST /api/cli/quote` | `{"kind": "still", "quality"?, "count"}`; `{"kind": "state_clip"\|"bridge_clip", "model": "magi_2", "duration", "count"}` |
| `gen` | `POST /api/cli/stills` + `Idempotency-Key` | `{"prompt", "transparent", "character_slug"?, "quality"?, "aspect_ratio"?, "direction"?, "chroma_key"?, "ref_base_id"?}`; the answer names the `chroma_key` |
| `anim --state` | `POST /api/cli/characters/:slug/states` + `Idempotency-Key` | `{"state_name", "kind", "still_job_id"?, "prompt", "model", "duration", "loop"}`; no `still_job_id`: the character's standing still |
| `anim --bridge` | `POST /api/cli/characters/:slug/transitions` + `Idempotency-Key` | `{"name", "from_state", "from_anchor", "to_state", "to_anchor", "prompt", "model", "duration"}` |
| `gen`, `anim` | `GET /api/cli/jobs/:id` | until `succeeded` or `failed` |
| `gen` | `GET <result_preview_url>` | the still's bytes, on its chroma background |
| `pull` | `GET /api/cli/characters/:slug/bundle` | `only_approved=true\|false`, `format=unity`; the answer names the `character` (`id`, `slug`, `name`) and the `base_still` |
| `pull` | `GET <bundle_zip_url>` | a signed address: fetched with no bearer when it is on another host; a 409 `bundle_changed` asks for the bundle again, once |

`logout` and `open` send nothing.

## Exit codes

| Code | When |
|---|---|
| 0 | done |
| 1 | refused or failed: not signed in, a flag that cannot be honoured, a refusal from the cloud, a job that failed or is still being made, a bundle that fails a check |
| 2 | a spend that nobody confirmed (no `--yes` and nobody at the terminal, or `n` at the question), with nothing bought; also argparse's own usage errors |

## What it takes from sprite-gen

The cloud verbs are new routes to a picture and a folder, not new rules. Where the
engine already answers a question they ask, they ask that function; a part that is
their own says why.

| Part | Taken from | Owner of the rule |
|---|---|---|
| Where the sign-in file is kept | `workflow.preferences.config_dir`, taken out of `settings_path` unchanged so the saved defaults and the sign-in read one rule | [user-workflow.md](user-workflow.md) |
| The sign-in file written whole, for its owner | `spec.runio.atomic_write_text` (a temporary file made by `mkstemp`, then `os.replace`) | — |
| One refresh at a time across processes | `spec.runio.publish_guard`, the engine's exclusive file lock | [run-contract.md](run-contract.md) |
| Every JSON request and its answer read whole | `gen.xai.http_json`; a request with no token (the token trade) sends no `Authorization`, and `auth_on_redirect=False` keeps the token off a request the answer redirects to | [gen.md](gen.md) |
| A request with no answer, and its reason | `gen.xai.TransportError`, `NO_ANSWER`, `no_answer_reason`, `read_whole` | [gen.md](gen.md#a-refused-request-sent-again) |
| The wait before a request is sent again; the statuses a download is asked again on | `gen.retry.backoff`, `gen.retry.GET_AGAIN` | [gen.md](gen.md#a-refused-request-sent-again) |
| The still published as a verified PNG | `gen.base.publish_png` | [gen.md](gen.md) |
| Whether a picture has a transparent background | `gen.chroma.alpha_verdict`, which `classify_raw_alpha` reads a raw by | [gen.md](gen.md#transparent-output--strategy-per-provider) |
| Whether a picture is on the chroma key the cloud named | `frames.cutout.key_recognised`, the chroma engine's own reading of a background | [gen.md](gen.md#transparent-output--strategy-per-provider) |
| A cloud still's and the base still's chroma background taken out | `gen.chroma.key_transparent`, the matte a local chroma-keyed `--transparent` runs (`cloud.still.key_background` calls it on a temporary copy) | [gen.md](gen.md#transparent-output--strategy-per-provider) |
| A frame is a PNG | `gen.base.PNG_MAGIC` | — |
| The folder built beside `--out` | `spec.runio.new_stage` | [run-contract.md](run-contract.md) |
| The stills folder's files written as a set | `spec.runio.atomic_write_set` | — |
| `--out` and `--sprites-out` are not one inside the other | `spec.runio.same_folder`, `inside_folder` | — |
| `run(**kwargs)` | `util.cli_kwargs.namespace_from_kwargs` | — |
| The printed report | `gen.base.print_json` | [gen.md](gen.md) |
| NumPy | `sprite_gen._deps` | [interpreter.md](interpreter.md) |
| The verb table, the help's groups, the machine-readable list | `cli.COMMANDS`, `_modules`, `workflow.capabilities` (`CLOUD_CALLS`) | [capabilities.md](capabilities.md) |

What is new, and why nothing in the engine answered it:

| Part | Why it is its own |
|---|---|
| The loopback PKCE sign-in, the token file and the rolling refresh (`cloud.login`, `cloud.session`) | Every other provider runs on its own CLI's login or on a key in a variable; none signs in itself or keeps a token |
| A paid request sent again under its `Idempotency-Key` (`cloud.client.call`) | `gen.retry` never sends again a request that may have been taken, because no provider there holds a buy to a key. The cloud does, so sending again is what makes a lost answer safe. The wait is `retry.backoff` |
| A download that sends the token to one origin alone (`cloud.client.fetch`) | The providers' downloads send their key or nothing; here the same call may be the cloud's own address or a signed one elsewhere. It is built from `xai.read_whole` and `NO_ANSWER`, as theirs are |
| The gate, the quote and the confirmation (`cloud.spend`) | The local routes say that a call is billed (`announce_api_billing`); none can ask its price first, and none asks a question |
| The receipt beside a still (`cloud.still`) | No other route has to name a picture by a job: they send the file |
| `anim` and its spec (`cloud.anim`) | A new verb: `video` and `video-set` make a clip and cut it here, `anim` asks the cloud for a character's state and cuts nothing |
| The `anim.json` check (`cloud.pull.check_anim`) | The contract is the game importer's; the engine reads no `anim.json` |
| The swap that keeps the files it did not write (`cloud.pull`) | The engine's own swaps replace a run folder that is all theirs; a game project's folder also holds the engine's files |
| The normal maps (`cloud.normals`) | The engine drew none. The numbers are the game project's own script, so a pull and that script draw the same map |
