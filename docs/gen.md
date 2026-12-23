# `sprite-gen gen` — provider-backed image generation (engine SSoT)

> Owns: `sprite-gen gen` / `gen-set`: providers, default resolution, the provider order and what a default codex that cannot run turns into, what a `--mask` means and who takes one, the Codex home a codex call runs on (`CODEX_HOME`, an account pool's account, `~/.codex`) and the one move of a call refused for its usage limit, the model a codex generation runs on (its driver) and the model codex reads a picture on, transparency strategy per provider, the billed knobs (`--quality`, `--resolution`), Higgsfield's two routes (its CLI login, then its API key), Antigravity on the `agy` CLI login and the terms it runs under, Nano Banana 3 on the Gemini API, where every direct provider call goes (`SPRITE_GEN_<PROVIDER>_BASE_URL`) and turning subscription logins off (`SPRITE_GEN_LOGINS`), when a refused provider request is sent again (every direct provider call), row usage · Index: [docs/README.md](README.md)

Generation is a first-class engine module (`sprite_gen/gen/`). One call = a prompt (+ optional reference images) → one **verified** PNG on
disk, with an optional transparent output whose strategy is decided per provider
(native alpha or deterministic chroma keying).

Providers are the backends the maintainer uses day to day. Others (OpenRouter,
fal, BytePlus, …) are absent because nobody here uses them, not because of a design objection; a contributed provider is welcome when its author will keep
maintaining it ([#37](https://github.com/aldegad/sprite-gen/issues/37)). A backend
whose terms forbid reaching a subscription login from third-party software is not
added, however it is invoked. Antigravity was declined on that ground
([#36](https://github.com/aldegad/sprite-gen/pull/36)) and added once its terms permitted
running its own CLI from another program
([Antigravity](#antigravity--the-agy-cli-login)).

| Provider | Backend | Auth | Billing | Output truth | Transparency strategy |
|---|---|---|---|---|---|
| `codex` | codex `image_gen` | ChatGPT OAuth | your ChatGPT subscription | inline base64 in the session rollout jsonl, decoded deterministically | **`native`** — image_gen returns a real alpha channel when asked |
| `grok` | direct Imagine `/images/generations` or `/images/edits` | Grok login (preferred) or `XAI_API_KEY` | your SuperGrok Imagine quota; console credit only on the key route | inline bytes decoded and re-encoded as a verified PNG | `chroma` — Imagine returns JPEG only; generate on a key and matte it out |
| `openai` | direct Images `/v1/images/generations` or `/v1/images/edits` | `OPENAI_API_KEY` | **billed per call** — for servers and SaaS | inline base64 decoded and published as a verified PNG | **`native`** — `background: transparent` returns a real alpha channel |
| `higgsfield` | the official `higgsfield` CLI, or without its login the REST API (`POST /<model>`) | `higgsfield auth login` (preferred) or `HF_API_KEY_ID` + `HF_API_KEY_SECRET` / `HF_CREDENTIALS` | your Higgsfield subscription credits; prepaid API credit, **billed per call**, only on the key route | the finished job's file, downloaded and published as a verified PNG | `chroma` — one answer for every model it runs; generate on a key and matte it out |
| `antigravity` | the official `agy` CLI's `image-generator` subagent (`generate_image`) | the `agy` login, nothing else | your Antigravity plan's quota | the file the subagent's session record names, inside the call's own conversation folder, published as a verified PNG | `chroma` — it saves a JPEG; generate on a key and matte it out |
| `gemini` | the Gemini API's `/v1beta/interactions`, Nano Banana 3 | `GEMINI_API_KEY` | **billed per call** | inline base64 decoded and published as a verified PNG | **`native`** — `background: transparent` returns a real alpha channel |
| `gflow` | `gflow-cli` (`gflow image t2i` / `gflow image i2i`) | the `gflow` Google Flow session (`gflow auth login`), nothing else | your Google Flow account credits | the file `gflow --json` reports as `local_path`, decoded and published as a verified PNG | `chroma` — Flow returns RGB/JPEG; generate on a key and matte it out |

The strategy is declared **once**, on the adapter (`Provider.transparency`), and is
the only place that says what a backend can do. See
[Transparent output](#transparent-output--strategy-per-provider).

`--provider cloud` is none of these providers and none of this page: it hands the
request to the opt-in SpriteGen cloud, which draws the still on the credits of a
`sprite-gen login`, after the price was asked and confirmed. It runs only when
named. It is never a default, `gen-set`, `logo` and rerolls do not take it, and a
run on a provider above reads no cloud sign-in and calls no cloud. Its flags, its
refusals and its report are in [cloud.md](cloud.md#gen---provider-cloud-one-still).

## Subscription first — `openai` runs only when you chose it

`codex`, `grok`, `antigravity`, `gflow` and `higgsfield` (on its CLI login) run on a subscription the user already pays for. `openai`
reaches the same family of GPT image models over the REST API with nothing but a
key — which is what a headless container (a Modal worker, CI, a SaaS backend) can
have, and where an interactive ChatGPT login cannot exist — and every call is
billed against that key. So it is registered, documented, and runs **only when the
user chose it**:

- it runs when `--provider openai` names it, when it is the user's own answer
  for a default codex that cannot run ([below](#when-codex-cannot-run--ask-or-what-you-chose)),
  or when the user made it their own default: `SPRITE_GEN_DEFAULT_PROVIDER=openai`, or a
  saved image provider (`sprite-gen defaults save --kind image --image-provider openai`),
  which the guided flow (`sprite-gen workflow`) reads; `gen` without `--provider` reads
  the environment variable alone, never the saved image provider;
- it is never the hard default, and nothing reaches it unasked. A default openai with no
  `OPENAI_API_KEY` stops naming the variable, as a named one does; it falls to no other
  provider and the codex-unavailable answer does not apply to it;
- the guided flow's question (`sprite-gen workflow`) never offers it as the image
  provider; a user who gives it to the guide or has saved it is still asked the billing
  question each time, and the guide offers it once, as one answer to "codex cannot run
  here — what now?", billing named;
- having `OPENAI_API_KEY` in the environment changes no route by itself;
- every call it does make prints one stderr line naming the charge *before* the
  request leaves.

`gemini` keeps the same rule ([Gemini API](#gemini-api--nano-banana-3)): it runs when named, or
where the user put it themselves (`SPRITE_GEN_DEFAULT_PROVIDER`, a provider order), and no
question offers it.

If you are one person generating sprites, use `codex` or `grok`. `higgsfield` runs
the way `grok` does: on its CLI login first and on its key only without one
([Higgsfield](#higgsfield--its-cli-login-first-its-api-key-without-one)). It is not the
hard default and the guided flow does not offer it; `--provider higgsfield` or
`SPRITE_GEN_DEFAULT_PROVIDER=higgsfield` chooses it. `antigravity` runs on its login only
([Antigravity](#antigravity--the-agy-cli-login)). It is not the hard default either, but the guided
flow offers it as the image provider and as an answer to a codex that cannot run, so both can be
saved (`sprite-gen defaults save --kind image --image-provider antigravity`,
`--codex-unavailable antigravity`). `gflow` is chosen the same way as `higgsfield`
(`--provider gflow`, `SPRITE_GEN_DEFAULT_PROVIDER=gflow`, or in a [provider order](#provider-order))
and runs on its CLI login only ([Google Flow](#google-flow--the-gflow-cli-login)).

## Default provider selection

`--provider` is **optional**. When omitted, the backend is resolved by a fixed
precedence:

1. **`SPRITE_GEN_DEFAULT_PROVIDER`** env var (a provider's name) — one provider. An unknown
   value fails loud.
2. **`SPRITE_GEN_PROVIDER_ORDER`** env var — a [provider order](#provider-order). Set together
   with the variable above, the call stops naming both.
3. **The saved provider order** (`sprite-gen defaults save --provider-order …`), unless
   `SPRITE_GEN_CODEX_UNAVAILABLE` is set: that variable means codex, then its choice.
4. **`codex`** — the hard default (GPT `image_gen`).

A resolved default of `codex` that cannot run here turns into what the user chose
for that ([below](#when-codex-cannot-run--ask-or-what-you-chose)). Any other provider
`SPRITE_GEN_DEFAULT_PROVIDER` names (`SPRITE_GEN_DEFAULT_PROVIDER=grok`) has no
fallback — down, it fails loud at generation time.

An **explicit `--provider`** is always honored verbatim — it is never overridden by
the choice below. An explicitly named provider that is down fails loud (the provider
adapter raises; a named codex whose usage is used up fails with codex's own words,
exit 1), preserving the operator's stated intent.

Every generation reports which backend actually ran: `provider` (the real
backend), `provider_resolved_from` (`explicit` / `SPRITE_GEN_DEFAULT_PROVIDER` /
`SPRITE_GEN_PROVIDER_ORDER` / `saved-provider-order` / `hard-default` /
`fallback-from-<the first provider of the order>`), and `provider_fallback` when a
default that could not run was switched to the next.

### Provider order

```bash
sprite-gen defaults show            # its `revision` is the next line's
sprite-gen defaults save --provider-order codex,antigravity --expected-revision REVISION
sprite-gen defaults clear --setting provider_order --expected-revision REVISION
```

A saved order is for calls that name no provider: the first provider of it that can run
here makes the picture. **With none saved nothing changes: a call runs on codex, and a
codex that cannot run asks at once (exit 75).**

- **"Cannot run" is two things**, found before anything is drawn or billed: the provider
  is not signed in (no login, or no key), or what it may use is used up (the codex usage
  limit, Antigravity's quota, an OpenAI key's spent credit or limit, the Gemini API's
  prepaid credit or daily quota, a Higgsfield API balance). Each adapter raises
  `base.ProviderCannotRun` for these. **Any other failure ends the call where it is**: a
  refused prompt, a flag that provider does not take, a login that cannot be read, a
  timeout. Higgsfield on its CLI login does not say "out of credits" in a way that is
  documented, so a refused create there is such a failure.
- **Each switch is one stderr line**: who could not run and why, who runs now, whose order
  it was. A provider billed per call prints its charge line as always. The report keeps
  `provider_fallback`, with `tried` (each provider and why) where more than one could not run.
- **After the last one the call asks**, as below (exit 75). The line's JSON then also holds
  `tried`, and `choices` leaves those out.
- **What may be in it**: every provider here, each once. `openai` and `gemini` bill every
  call, and `grok`, `codex` and `higgsfield` can bill a key when that is how they are signed
  in: they run from an order because you put them there. `cloud` is refused by name: each
  still's price is asked and confirmed, so it runs only when `--provider cloud` names it.
- **It replaces `--codex-unavailable`.** Both say what comes after codex, so saving one
  removes the other. A saved `--codex-unavailable antigravity` is read as
  `codex,antigravity`, then the question; `ask`, or nothing saved, as codex alone.
- `--provider` reads no order: the named provider runs or fails.
- **Guided image requests** name their provider themselves from the saved image provider.
  To have them follow the order too, save `order` as that provider:
  `sprite-gen defaults save --kind image --image-provider order --expected-revision REVISION`.
  The guide then checks the access of the first one that can run, and the pipeline's
  `image_provider` is `order`: call `gen` with no `--provider`.

## Codex accounts from an account pool

When `CODEX_HOME` is unset, `kuma` (the Kuma Studio CLI) is on `PATH`, and `SPRITE_GEN_ACCOUNT_POOL` is not `off`, sprite-gen asks Kuma Studio's account pool which Codex account to use (`sprite_gen/gen/codex_accounts.py`). The pool owns accounts and usage; sprite-gen keeps neither.

| Condition | Codex home used | Refusal moved |
| --- | --- | --- |
| `CODEX_HOME` set (non-empty) | `CODEX_HOME` as given | No |
| `CODEX_HOME` unset, `kuma` on `PATH`, pool enabled | Home from `kuma` (`null` means `~/.codex`) | Once |
| `CODEX_HOME` unset, no `kuma` or `SPRITE_GEN_ACCOUNT_POOL=off` | `~/.codex` | No |

When `CODEX_HOME` is set, sprite-gen uses it as given and never asks the pool or moves the call. Empty `CODEX_HOME` is refused.

Otherwise, sprite-gen runs `kuma engine-account call-home codex --json` for an account id and home (absolute path, or `null` for `~/.codex`), setting `CODEX_HOME` only for a path. If that account is already spent (100% usage before reset, or a usage-limit refusal since its last reading), the pool moves the call before answering so no `codex exec` call hits a known refusal, logging e.g. `[gen] codex: account default is spent (sevenDay, resets 2026-12-10T07:28:24.000Z); the account pool runs the call on account account-c`.

If `codex exec` still refuses for its usage limit on a pool account, sprite-gen calls `kuma engine-account call-refused codex --account <id> --started-at <epoch ms> --json` once. When moved, stderr prints `[gen] codex: account default hit its usage limit; the account pool runs the call again on account account-b` and the call runs again once; a second refusal is not handed back. If no account has room (`moved: false`), stderr prints `[gen] codex: account X hit its usage limit and the account pool has no other account with room (no-room)` and the call ends via the codex-unavailable path below (`cause: usage-limit`, codex's `reason`, exit 75). A named `--provider codex` also exits 75 and ignores `SPRITE_GEN_CODEX_UNAVAILABLE` and saved defaults.

`SPRITE_GEN_ACCOUNT_POOL` accepts `on` (default when unset or empty) or `off`; other values are refused with a message naming them. If `kuma` fails, times out after 30 s, or returns invalid JSON (missing account, non-absolute home, or another engine), sprite-gen logs `[gen] codex: the account pool did not answer (<why>); the call runs on the default Codex home` and runs unmoved on `~/.codex`.

In `--report` JSON, `extra.account` holds the pool's account id when chosen by the pool, and `extra.account_moves` lists `{"from", "to", "cause"}` entries (`spent` with `window` and `resets_at`, or `usage-limit`). Vision checks (`--facing`) run on the pool's home without moving on refusal.

## When codex cannot run — ask, or what you chose

A call that names no provider (`gen`, `logo`, `gen-set`, `video-set`'s mid-step
redraw) runs on codex. When codex **cannot run here** it does not switch on its own.
A call that names `--provider codex` and whose usage is used up wherever it may
run also asks instead of failing with exit 1; it is never switched to another
provider, and the saved choice below is not read for it. Codex cannot run when

- **it is not signed in** (`cause: login`): `codex_provider.codex_login` — the CLI is
  not on PATH, `codex login status` fails or does not answer, or exits non-zero.
  Known before anything is generated.
- **its usage is used up** (`cause: usage-limit`): `codex exec` ends on one of the
  errors codex itself classes as its usage limit, read from what it says
  (`codex_provider.usage_limit`). With an account pool, this applies after the
  pool's one move, when no account with room is left. Known only after `codex exec`
  ran, so for a call that names no provider the same choice applies there: the call
  runs again on the chosen provider.

What happens then is the user's choice, one of four:

| Choice | What a call that names no provider does |
|---|---|
| `ask` (the default) | Nothing is generated. One stderr line `sprite-gen ask codex-unavailable: {…}` and **exit 75**: the line's JSON holds `cause`, `reason` (the reading's own words), `question`, and `choices` — the flag that runs each answer (`--provider openai`, `--provider grok`, `--provider antigravity`; `video-set`: `--still-provider …`), `stop` null. With a [provider order](#provider-order) it comes after the last provider. The agent asks the user ([SKILL](../SKILL.md#when-codex-cannot-run--exit-75)). |
| `grok` | Runs on grok. One stderr line says codex could not run, why, and whose choice grok was; the report keeps `provider_fallback` (`from`, `to`, `cause`, `reason`, `default_source`, `chosen_by`). |
| `openai` | Runs on the OpenAI API, billed per call: the same switch line and `provider_fallback`, and the charge line every `openai` call prints. |
| `antigravity` | Runs on the `agy` CLI login: the same switch line and `provider_fallback`. A flag it does not take (`--quality`, `--resolution`, `--facing` with `--ref`, `--alpha-mode native`, a fourth `--ref`, a `--model` that `agy models` does not list) is refused by name, as on `--provider antigravity`. |

The choice is read in this order, only when codex cannot run:
`SPRITE_GEN_CODEX_UNAVAILABLE` (`ask` / `grok` / `openai` / `antigravity`, an unknown
value fails loud), then the saved one (`sprite-gen defaults save --codex-unavailable …`, in the
[one settings file](user-workflow.md#one-settings-owner); `chosen_by: saved`), then
`ask`. The guided flow asks it once and saves it.

`gen-set` and `video-set` run `gen` per row or item with its output in a log. A
child that asked does not fail its row in silence: the set stops with the same
question and exit 75 once the rows under way have ended (a `gen-set` starts no
further stage; a `video-set` lets its other items finish, as they need no codex), its
report and `table.md` keep the question (`asked`), and the line names the set's own
flag. Rerun the set with the answer's flag; finished rows and items are reused.

## The codex driver model

A codex generation is a `codex exec` session that calls `image_gen` once. `image_gen`
draws the picture; the session's own model (the driver) only makes that one call. So
the driver is a light model at medium reasoning effort, named on every call
(`--model` and `-c model_reasoning_effort=…`) over the login's own `config.toml`,
whose model and effort are what an interactive codex session runs on and may be the
heaviest there is. The built-in driver is `gpt-6.1-terra` at `medium` effort
(`codex_provider.DRIVER_MODEL`, `DRIVER_EFFORT`), the one place it is written.

Which driver runs, in this order:

1. `--model ID` on the call (`gen`, `gen-set`, `logo`, and so every path through the
   codex provider) — the model; the effort stays the saved or built-in one.
2. The saved one: `sprite-gen defaults save --codex-model MODEL` and
   `--codex-effort low|medium|high|xhigh|max` (in the
   [one settings file](user-workflow.md#one-settings-owner)); `sprite-gen defaults
   clear --setting codex_model` (or `codex_effort`) removes it.
3. The built-in one.

The report keeps what ran: `model` and `extra.driver` (`model`, `effort`,
`model_from` and `effort_from`: `--model`, `saved` or `built-in`). `sprite-gen
defaults show` prints `codex_driver`, the driver a call with no `--model` runs on
with the saved settings, and `sprite-gen capabilities` prints the same beside the
built-in one (docs/capabilities.md), so another tool can read and show it.

A driver codex does not run fails naming it. codex refuses a model the login does
not serve (`The '<model>' model is not supported when using Codex with a ChatGPT
account.`, exit 1); the call ends with that line, the driver, where it came from
and how to change it, and nothing runs again on codex's own default model or on
another provider. A driver that runs but is not offered `image_gen` ends with the
empty-session failure, which names the driver too. A settings file that cannot be
read stops a codex generation before codex runs, as a saved driver in it is not
replaced by the built-in one in silence.

Measured on codex 0.169.1 with three requests (a plain image, one with `--ref`, one
with `--transparent`), each driver drawing all three:

| Driver | `image_gen` called | Seconds (plain / ref / transparent) | Input tokens, 3 calls (uncached) | Output | Reasoning |
|---|---|---|---|---|---|
| `gpt-6-astra`, `medium` (a login's config) | 3 of 3 | 23.6 / 29.8 / 38.3 | 158,111 (46,367) | 416 | 0 |
| `gpt-6.1-terra`, `low` | 3 of 3 | 24.1 / 27.4 / 38.7 | 178,779 (56,795) | 307 | 0 |
| `gpt-6-luna`, `low` | 3 of 3 | 26.3 / 34.3 / 41.3 | 154,348 (63,852) | 529 | 0 |

Each light driver called `image_gen` once per request and every image was made. The
tokens are mostly codex's own instructions, nearly the same on each model, so what a
call costs of a plan's usage is mostly the driver's rate, which is why a light model
is named. `gpt-6.1-terra` is built in: as fast as the heavier model, while
`gpt-6-luna` was about a tenth slower and read more uncached input.

It runs at `medium`, not `low`: on three other requests (a character, a scene, one
with `--ref`) drawn twice each, `gpt-6.1-terra` at `low` passed `image_gen` the
prompt without its last line in 2 of 6 calls, and `gpt-6.2-astra` at `xhigh`
rewrote a line of it in 4 of 6. `gpt-6.1-terra` at `medium`, on the same three once
each: `image_gen` called 3 of 3, the prompt passed as written 3 of 3, 34.7 / 35.5 /
36.0 seconds, no reasoning tokens.

The driver is told to pass `image_gen` the caller's prompt as written, its last line
included: the prompt sits between two markers, and the text between them is what to
pass (`codex_provider._build_prompt`); sprite-gen does not change the prompt itself.
What it passed is read from the session record, the `prompt` of the `image_gen` call
in the code the driver ran, and the report keeps the verdict in `extra.prompt_passed`:
`verdict` `same` or `differs` (the surrounding whitespace aside) with `asked_chars`
and `passed_chars`, or `unknown` with a `reason` when the record holds no such call
or its prompt is not one string written out. Other text is said on stderr in one line
(`[gen] codex: the driver passed image_gen other text than the prompt (N characters
asked, M passed); the image is kept`); the call does not fail, and the image, drawn
from what was passed, is kept.

The model codex reads a picture on is not the driver. The facing check
(`inspect_facing`) and a logo's text check (`inspect_image`) read on `gpt-6-sol` at
`high` effort (`facing_vision.CODEX_READ_MODEL`, `CODEX_READ_EFFORT`; docs/logo.md),
named on the call. A read is the verdict a gate acts on (a wrong facing mirrors the
sprite); the driver only calls a tool. On four side views of known facing (two
drawn, two mirrored) both `gpt-6-sol` at `high` and `gpt-6.1-terra` at `low` read
all four right; four plain side views do not show a light model reads a diagonal or
a back view as well, so reads stay on the read model.

## Direct Grok calls and authentication

`sprite-gen gen --provider grok` → `GrokProvider` → xAI Imagine API. The same
path works from any agent engine; no Grok Build subprocess is started.
The default is `grok-imagine-image-2.0`. `--model` selects an **image API model**,
not a Grok Build reasoning model.

Image and video calls share `sprite_gen/gen/xai.py` for credentials and JSON
transport. See
[authentication and expiry](video.md#setup--pick-one-credential)
for setup. No Grok executable is needed during generation with a valid credential.
No agent or credential fallback is started on failure; a refusal xAI documents as a request not
taken (429) is sent again, nothing else is ([a refused request sent again](#a-refused-request-sent-again)).

API contracts: [image generation](https://docs.x.ai/developers/model-capabilities/images/generation),
[image editing](https://docs.x.ai/developers/model-capabilities/images/editing),
[multi-image editing](https://docs.x.ai/developers/model-capabilities/images/multi-image-editing).

## Direct OpenAI calls and authentication

`sprite-gen gen --provider openai` → `OpenAIProvider` → the OpenAI Images REST API.
No `codex` CLI, no browser sign-in, no subprocess: the whole credential is
`OPENAI_API_KEY`, read from the environment at call time and never written
anywhere. Unset, the run stops naming the variable and where to get a key; set but
empty, it says so. It never falls back to the codex ChatGPT login or to another key;
a refusal OpenAI documents as a request not taken is sent again, nothing else is
([a refused request sent again](#a-refused-request-sent-again)) — and see
[subscription first](#subscription-first--openai-runs-only-when-you-chose-it) for why
nothing routes here on its own.

The default model is `gpt-image-2.6-flare`, the one OpenAI names for new integrations
(`gpt-image-2.5-flare` until 2026-12-18); `--model` selects another gpt-image model.

**Size.** `--aspect-ratio` picks one of the fixed sizes in `openai_provider.SIZES`
(`1:1` is `1024x1024`, `16:9` is `1536x864`, the longest side 1536). `--size
WIDTHxHEIGHT` asks for an exact size instead, and is the way to 4K: both sides
multiples of 16, neither over 3840, the ratio within 1:3 to 3:1, and 655,360 to
8,294,400 pixels, so `3840x2160` and `2160x3840` are the largest
(`openai_provider.check_size`, from OpenAI's image-generation guide, 2026-12-18; it
applies to edits as well). A size outside that, or one given with an `--aspect-ratio`
of another shape, is refused before the key is read. The layout guide is drawn in
the size's shape. OpenAI calls sizes above `2560x1440` experimental on GPT-Image-2.5.
A 4K picture costs more than a 1024 one: OpenAI bills image output by token
($30 per million on gpt-image-2.5 and 2.6; a model can use a different number of tokens for one
picture at the same quality), and the report's `usage` says what one
call used. Only openai takes `--size`; every other provider, the cloud included, refuses it
before anything is sent. New images use `POST /v1/images/generations` (JSON); attaching `--ref` uses
`POST /v1/images/edits`, which takes **multipart/form-data** with the references as
repeated `image[]` parts in the order given (up to 16). A reference that is not a
readable PNG, JPEG or WebP fails before upload, and parts are named by position, not
by the local filename.

API contract: [OpenAI Images](https://developers.openai.com/api/images/).

## Higgsfield — its CLI login first, its API key without one

`sprite-gen gen --provider higgsfield` → `HiggsfieldProvider` → `sprite_gen/gen/higgsfield.py`,
which `video --provider higgsfield` runs through too ([video](video.md#higgsfield)). Two
routes, in the order every provider keeps:

1. **The official `higgsfield` CLI** (`npm install -g @higgsfield/cli`), signed in to your
   own subscription with `higgsfield auth login`. The binary signs itself in; sprite-gen
   never reads, stores or forwards its token. `higgsfield account status --json` says
   whether a login is here: exit 0 is signed in, exit 2 is no login, and any other answer
   is refused rather than guessed (CLI 1.1.20). It spends your subscription credits and
   prints no charge line.
2. **Only when no login is here: the REST API on an API key**, `Authorization: Key
   <id>:<secret>`, from `HF_API_KEY_ID` + `HF_API_KEY_SECRET` or `HF_CREDENTIALS`
   (`<id>:<secret>`). This is prepaid API credit, **billed per call**, so one stderr line
   names the charge and what it is priced on before the request leaves. Half a pair, an
   `HF_CREDENTIALS` with no `:`, or both forms naming two different keys is refused.

A login that is here but fails (a refused create, an expired session) is never traded for
the key, and a key in the environment changes no route while a login is here.
`SPRITE_GEN_LOGINS=off` asks the binary nothing ([below](#subscription-logins-off)).
Higgsfield's terms (section 11, "Developer Access") cover use through its CLI and API from
scripts and agents. The account is yours: keep the key out of code and do not share it.

**What a model takes is read before anything is bought.** On the login, `--model` names a
CLI job type (`higgsfield model list --image`), and its declaration comes from `higgsfield
model get <job type> --json`. The REST API has no model listing, so on the key `--model`
names one of the endpoints whose pages were read (`higgsfield.API_MODELS`). A CLI job type
listed in `higgsfield.API_JOB_TYPES` names its endpoint there; `magi_2` is the one entry
(`sand/magi-2/image-to-video`).
`--aspect-ratio`, `--quality` and `--resolution` are sent as the model's own parameters of
those names, and only when given. A model that does not declare one, or not that value,
refuses the flag before the call. So does a `--ref` on a model that takes no references or
fewer than were given. A video job type named to `gen` is refused.

| Route | Default model | Why |
|---|---|---|
| CLI login | `gpt_image_2_6` | GPT Image 2.6 costs 0.75 credits at its own defaults (`low`, `1k`). It takes the whole shared `--quality` vocabulary, `--resolution 1k` and `2k`, and references, and returns PNG (`higgsfield generate cost`, 2026-12-01). |
| API key | `xai/grok-imagine-image-2.0` | GPT Image has no documented REST endpoint. This one takes `--aspect-ratio`, `--quality low\|medium`, `--resolution 1k\|2k` and up to ten references. `z-image/turbo` is the other choice. |

One job is create, wait, download. On the CLI that is `higgsfield generate create <job type>
--<param>=<value> ... --json` (the binary uploads each `--ref` itself), then `higgsfield
generate wait <id> --json`. On the API it is `POST /<endpoint>` with an `Idempotency-Key`,
then `GET /requests/<id>/status` every three seconds. A local reference is uploaded first
(`POST /files/generate-upload-url`, then a `PUT` of its bytes). `nsfw` (a moderation block),
`failed` and `canceled` end the run naming the job. The bytes downloaded are the truth and are
published as a verified PNG. A refusal of 429 on the key is sent again
([below](#a-refused-request-sent-again)).

The report's `extra` keeps `auth_source` (`higgsfield-login` / `higgsfield-api-key`),
`transport` (`higgsfield-cli` / `higgsfield-api`), the `job_id`, the result's `host` and the
knobs sent. It never keeps a token, a signed upload URL or the result URL, whose path names
your account.

**No vision call.** Higgsfield makes pictures and has no call that reads one back. So the
facing check (`--facing` with a `--ref`) is refused before the call, and `logo` marks its
text check `unverified`. Transparency is `chroma`
([below](#transparent-output--strategy-per-provider)).

### What the Higgsfield provider reuses and what it adds

| Reused from the engine | For |
|---|---|
| `base.logins_on`, `env_api_key`, `provider_binary`, `provider_subprocess_env`, `announce_api_billing` | the login-first order, the key's variables, finding and running the binary, the charge line |
| `base.publish_png`, `GEN_TIMEOUT_SECONDS`; `gen`'s verification and `chroma.key_transparent` | publishing the picture, and `--transparent` |
| `address.url`, `address.fetched` | every API URL and the result's download through `SPRITE_GEN_HIGGSFIELD_BASE_URL` |
| `retry.ask`, `backoff`, `too_late`, `GET_AGAIN`, `tail` | a POST sent again only on 429, the polls and downloads, the deadline |
| `xai.http_json` (now with an auth scheme and extra headers), `time_left`, `read_whole`, `TransportError`, `no_answer` | the JSON transport |
| `refusal.redact`, `said`, `identifier`, `provider_code`, `CONTENT_POLICY` | refusal lines with keys and URL queries masked |
| `video._is_mp4`, `_staged`, `_ask_again`, `GenerationUnfinished`, `VideoResult`, `_require_still`, `read_held` (via `_publish_report`) | the clip side ([video](video.md#higgsfield)) |
| `video.batch.run_logged` | `video-set`'s clips through `video --provider higgsfield` |

| Written new | What it does |
|---|---|
| `higgsfield.login`, `api_key`, `resolve_credential`, `rejected_fix`, `announce` | the two routes and their refusals |
| `higgsfield.Spec`, `API_MODELS`, `API_JOB_TYPES`, `default_model`, `model_spec`, `params_for`, `check_media` | what a model takes, read before the purchase |
| `higgsfield.run_job`, `wait_job`, `_cli_create`, `_cli_wait`, `_api_create`, `_upload`, `_api_wait`, `_download`, `JobUnfinished` | one job on either route |
| `higgsfield_provider.HiggsfieldProvider` | the `gen` adapter |
| `video._generate_higgsfield`, `_resume_higgsfield`, `_validate_higgsfield`, `_higgsfield_clip`, `_publish_clip`, `_grok_only` | `video` / `video-resume` on Higgsfield, extend and edit refused |
| `video.batch` `--video-provider`, `--video-model` | `video-set` passing them to each clip |

## Antigravity — the `agy` CLI login

`sprite-gen gen --provider antigravity` → `AntigravityProvider` → `sprite_gen/gen/antigravity.py`.
It makes and edits pictures through the official Antigravity CLI (`agy`), on the login the
binary itself holds (run `agy` with no arguments to sign in). sprite-gen never reads, stores
or forwards its token. There is no second route: the child runs without `GEMINI_API_KEY`,
`GOOGLE_API_KEY` and `AGY_ADC_AUTH`, which agy can run on instead and which bill per use,
and with `SPRITE_GEN_LOGINS=off` the provider is refused and `agy` is not run. Everything
below was measured with agy 1.5.20 on 2026-12-01, except where it says otherwise.

**Terms.** Read them before you use this with your account. Section 6 of the
[Antigravity terms](https://antigravity.google/terms) (read 2026-12-01, the page shows no
date) permits "running the unmodified Antigravity harness through its supported
interfaces", and names "calling it as a tool or subagent from another harness" and "using
the Antigravity CLI in headless mode". It forbids using its OAuth tokens outside the
official runtime, modifying or bypassing the runtime, making the harness "a raw model proxy
for an external agent loop or inference backend", and sharing or reselling one person's
entitlement. It says a violation may suspend Antigravity access, with an appeal, and not
the wider Google account. Google's [FAQ](https://antigravity.google/docs/faq), read the
same day, does not match: it still says that wrapping `agy` inside third-party coding
agents or applications "is not supported under consumer plans", and that using third-party
software to access Antigravity is a violation. This provider runs the unmodified binary in
its headless mode for the person signed in, on their own machine. It is not for a service
that makes pictures for other people.

**The login is asked first.** `agy models` answers exit 0 with the models the login may
run, and exit 1 with "Please sign in" without one. Any other answer is refused rather than
guessed. `agy -p` without a login opens a browser and waits, so it is never run before
`agy models` has answered.

**One picture.** Only agy's built-in `image-generator` subagent has the picture tool,
`generate_image`. The driver, the model `agy -p` runs on, only hands it the task, so it is
the lightest one listed: `gemini-4-hydrogen-low`. `--model` names another that `agy models`
lists, and any other is refused before the run. Antigravity chooses the picture model
itself. Left alone, the subagent writes its own prompt and tries up to three times, so the
task asks for exactly one call with your prompt as it is. The prompt goes in on stdin
(`--input-format stream-json`). A picture took 22 to 57 s.

The agent works in a new, empty folder that holds copies of the `--ref` images and nothing
else. `--dangerously-skip-permissions` is not used: without it, print mode denies shell
commands, and a picture needs none. `--sandbox` is on.

**What is true is the record and the bytes.** agy ends exit 0 and `SUCCESS` even when no
picture was made, and tells the failure in prose, so nothing a model says is read.
`generate_image` saves a JPEG in the conversation's own folder, and the subagent's session
record (`transcript_full.jsonl`) holds each call's arguments, its status and the file it
saved. `transcript.jsonl`, the record agy's event names, cuts long arguments. The picture
is the last one the record marks done, and it is published as a verified PNG only when

- its file is inside this call's own conversation folder and decodes as an image;
- the call was passed exactly the `--ref` images asked for, in order;
- the call was passed the `--aspect-ratio` asked for.

Otherwise the call fails and nothing is published. A prompt that was passed on changed is
kept and said on stderr, as on codex: `extra.prompt_passed` holds the verdict.

| Flag | On Antigravity |
|---|---|
| `--ref` | up to three, with the `--layout-guide` counted; a fourth is refused before the run |
| `--aspect-ratio` | `1:1` `2:3` `3:2` `3:4` `4:3` `9:16` `16:9`; with none, the tool's own default. `1:1` came back 1024x1024, `16:9` 1376x768, `3:4` 896x1200 |
| `--quality`, `--resolution` | refused: the tool has neither |
| `--transparent` | `chroma`: a JPEG has no alpha. The prompt names the key background, as for grok |
| `--facing` with `--ref` | refused before the run: this provider has no vision call. `logo` marks its text check `unverified` |

**Failures.** agy's own time limit (exit 3, `print_timeout`) and a run that does not end are
timeouts, and `gen` retries those once. A used-up quota is said as one and switches to no
other provider. It is recognised by the `RESOURCE_EXHAUSTED` status or by agy's own
messages, which were read from the binary and its changelog; no quota was used up to see
one. Any other failure is said in agy's words. Keys, URL queries, email addresses and the
home folder's path are masked in all of them.

**What a picture leaves behind.** After a picture is published, its own conversation is
removed: `agy conversations clean --yes <id>` takes it off agy's list, and the two
`brain/` folders that command leaves are deleted after it. `--keep-session` keeps them, and
so does a failed call, for a look at what went wrong. When they cannot all be removed, the
picture is kept, stderr says so and `extra.session_cleaned` is false. The report's `extra`
also holds `auth_source` (`antigravity-login`) and `image_calls`. `session_id` is the
conversation's id, and the report holds no agy path.

**No clips.** Antigravity has no video tool. `video`, `video-extend`, `video-edit`,
`video-resume` and `video-set --video-provider` refuse `antigravity`, naming grok and
higgsfield.

### What the Antigravity provider reuses and what it adds

| Reused from the engine | For |
|---|---|
| `base.logins_on`, `LOGINS_OFF`, `provider_binary`, `provider_subprocess_env` | logins off, finding the binary, the child's environment |
| `base.publish_png`, `GEN_TIMEOUT_SECONDS`, `GenTimeoutError`; `gen`'s verification, its one retry and `chroma.key_transparent` | publishing the picture, the time limit, and `--transparent` |
| `codex_provider.passed_prompt` (now with the tool's name) | `extra.prompt_passed` |
| `refusal.redact` | keys and URL queries masked in what agy said |
| `gen`'s `vision` check, `logo.route_of` | `--facing` with `--ref` refused before the run; a logo's calls counted as subscription |

| Written new | What it does |
|---|---|
| `antigravity.models` | the login and the models it may run, asked before anything else |
| `antigravity.draw` (`_task`, `_calls`, `_run_failed`, `_refused`) | one run, its record read and checked, its failures |
| `antigravity.clean` | this call's conversation removed |
| `antigravity.child_env`, `_masked` | no key that bills per use; emails and the home path masked |
| `antigravity_provider.AntigravityProvider` | the `gen` adapter: flags refused, references copied, the driver model checked |
| `video.clip_provider`, `ANTIGRAVITY_NO_CLIPS` | the clip verbs' refusal |

Not used: `address`, `retry` and `announce_api_billing`, since sprite-gen sends no HTTP request
here and no key is billed.

## Gemini API — Nano Banana 3

`sprite-gen gen --provider gemini` → `GeminiProvider` → `sprite_gen/gen/gemini_provider.py`.
One `POST /v1beta/interactions` on `GEMINI_API_KEY` with the model `gemini-nano-banana-3`,
as [Google documents it](https://aistudio.google.com/docs/image-generation) (read
2026-12-21). It is **billed per call**, and the model has no free tier: a key whose project
has no billing, or whose prepaid credit is spent (HTTP 402 `payment_required`), draws
nothing.

Checked on the live API (2026-12-21): an edit of two references with a mask, at 1K and `1:1`.
Transparency, 2K and a picture from words alone are written to Google's documents and not
yet checked there.

The list price is $0.0336 for a 1K picture and $0.0504 for a 2K one, and the
input and thinking tokens on top ([pricing](https://aistudio.google.com/docs/pricing),
2026-12-21); the report's `usage` says what one call used.

It runs only when you chose it: named, or put by you in `SPRITE_GEN_DEFAULT_PROVIDER` or a
[provider order](#provider-order). A key in the environment changes no route.

| Flag | On the Gemini API |
|---|---|
| `--ref` | up to 14, PNG, JPEG or WebP, sent in the order given |
| `--mask` | the first `--ref` tagged `base_image`, the mask `mask` ([masks](#--mask--what-of-the-first-reference-may-change)) |
| `--aspect-ratio` | `1:1` `1:4` `1:8` `2:3` `3:2` `3:4` `4:1` `4:3` `4:5` `5:4` `8:1` `9:16` `16:9` `21:9`; with none, the API's own: the input picture's shape, else square |
| `--resolution` | `1k` (the API's default) or `2k` |
| `--transparent` | `native` (`background: transparent`); with a `--ref`, `chroma`, as on every native provider |
| `--quality`, `--size`, `--model` (another) | refused before the call |
| `--facing` with `--ref` | refused before the call: no vision call here. `logo` marks its text check `unverified` |

`store: false` goes with every request, so Google keeps no copy of it for later
retrieval. The API keeps one by default. The report's `extra` holds `auth_source`
(`GEMINI_API_KEY`), `transport` (`gemini-api`), `usage` and what was asked. Keep the key
in your secret store and hand it to the one command that needs it
(`GEMINI_API_KEY=… sprite-gen gen …`, or your store's own "run with" command): sprite-gen
reads it from the environment at call time and writes it nowhere.

| Reused from the engine | For |
|---|---|
| `base.env_api_key`, `announce_api_billing`, `publish_png`, `GEN_TIMEOUT_SECONDS` | the key, the charge line, publishing the picture, the time limit |
| `base.read_reference` (taken out of the openai and grok adapters, which now call it) | reading a `--ref` |
| `gen.edit_mask` | the mask, sent as it is |
| `address.url`, `xai.http_json`, `retry.ask`, `refusal.read`, `said` | the address, the transport, what is sent again, refusal lines with the key masked |

Written new: `gemini_provider.request_body` (the documented request), `_pictures` (the
pictures of the answer's `model_output` steps, not those of its thinking; the last is
published) and the adapter itself.

## `--mask` — what of the first reference may change

```bash
sprite-gen gen --provider gemini --ref desk.png --ref mug.png --mask mask.png \
  --prompt "Replace only the mug in the first image with the one of the second …" --out out.png
```

**One meaning on every provider**: an opaque black and white picture of the first `--ref`'s
size, **white (brightness 128 and over) where that picture may change, black where it is
kept**. The adapter turns it into its own service's form. Refused before anything is sent:
a mask with no `--ref`, of another size, with no white, or with transparent pixels (a mask
made for OpenAI marks the change by transparency and could be read here as its opposite).
The report keeps `extra.mask` (`path`, `sha256`, `editable_pct`).

| Provider | `--mask` | Does it bind the model? |
|---|---|---|
| `gemini` | sent as it is, tagged `mask` | documented as a hard mask: edits are restricted to the white, black stays. The first `--ref` must be at least 512 px on each side, at most 8:1 and within the API's 2K budget |
| `higgsfield` | on the CLI login with `--model nano_banana_3`: uploaded with `higgsfield upload create`, then `--mask` | the same model. Every other Higgsfield model is refused: several declare a mask, and none documents which side is redrawn. The API key route has no mask |
| `openai` | as a PNG whose transparent part is what may change (`images/edits` `mask`) | **no**: OpenAI calls it guidance the model may not follow to its exact shape. Expect the kept part to be redrawn |
| `codex`, `grok`, `antigravity`, `gflow` | refused by name | their picture tools take none. Say in the prompt what may change and what stays |
| `cloud` | refused by name | |

- Give `--aspect-ratio` the base picture's own shape, or the result will not lie over it.
- A service may blend the edge of a mask and encode the whole picture again. Where the kept
  part must be exact to the pixel, paste it back from the base.
- Draw the mask wider than the thing replaced when the new thing may be larger.

| Reused | Written new |
|---|---|
| `util.light_mask.read` (taken out of `breathe`'s `--hold-mask` family, which now calls it): light is 128 and over, as everywhere in the engine | `gen.edit_mask`: the checks against the first `--ref`, which no other mask has |
| each adapter's own request | `openai_provider.alpha_mask`; `higgsfield._cli_upload` |

## Google Flow — the `gflow` CLI login

`sprite-gen gen --provider gflow` → `GflowProvider` → `sprite_gen/gen/gflow.py`, which
`sprite-gen video --provider gflow` and `video-resume --provider gflow` run through too
([video](video.md#google-flow)). It drives Google Flow through `gflow` (`gflow-cli`), on the
Google session the binary itself holds (`gflow auth login`). sprite-gen never reads, stores or
forwards cookies, session tokens or signed `fife_url` download links. `GFLOW_CLI_LLM_API_KEY`
is dropped from the child environment so no external prompt-rewriting key is billed behind a
request, and with `SPRITE_GEN_LOGINS=off` the provider is refused without running `gflow`.

**Terms and account safety.** `gflow-cli` is an independent third-party CLI driving a signed-in
`flow.google.com` session rather than a Google-published API client; review Google's terms for
Flow / Google Labs and `gflow docs account-safety` before running automated batches on a
personal account. Because `gflow` shares one browser profile lease per profile, `gen-set` and
`video-set` serialize `gflow` workers (`concurrency = 1`) and set `GFLOW_CLI_LEASE_WAIT_SECONDS`
so parallel processes never collide on the profile directory or burst Flow's WAF.

**Catalog and session are checked first.** Before any generation command runs, `gflow models list --json`
validates `--model`, `--aspect-ratio` and `--ref` counts against Flow's declared catalog at zero
credits, `gflow auth list --json` resolves the target profile (`GFLOW_CLI_PROFILE` when set, else
the default profile), and `gflow auth status --profile <name>` verifies the live session cookies
without opening a browser. `SPRITE_GEN_GFLOW_PROJECT` pins an existing Flow `--project` UUID across
calls when set. In a [provider order](#provider-order), missing logins, inactive sessions and
unbilled quota/cooldown refusals raise `base.ProviderCannotRun` so the call advances to the next
provider (and `workflow.access.probe_access("gflow")` checks the login without drawing).

| Flag | On Google Flow (`gflow`) |
|---|---|
| `--model` | any image model or alias in `gflow models list` (default `nano2`, plus `nano-pro`, `nano2-lite`, `nano3`, `image4`); naming a video model is refused before running |
| `--ref` | up to the model's declared `ref_cap` (`nano2` / `nano-pro`: 10, `nano3`: 14, `nano2-lite` / `image4`: 3), `--layout-guide` included |
| `--aspect-ratio` | `1:1` `16:9` `9:16` `4:3` `3:4`; when omitted, inferred from the last `--ref` (e.g. `16:9` for a horizontal row layout guide in `gen-set`) or `1:1` on text-to-image |
| `--quality`, `--resolution`, `--size`, `--mask` | refused: `gflow image` exposes none of these |
| `--transparent` | `chroma`: Flow returns JPEG/RGB images without alpha, which `publish_png` re-encodes losslessly to PNG before chroma keying |
| `--facing` with `--ref` | refused before the run: `gflow` has no vision call. `logo` marks its text check `unverified` |

## Provider addresses

sprite-gen calls five providers over HTTP itself, with no SDK. Each provider's calls go
to one base address, and one environment variable replaces it. The variable is read
when each request is made, not at import, so a process that sets or changes it after
importing the engine is followed. Unset, empty or blank is the documented address, as
before. Any other value must be an `http://` or `https://` address with no query or
fragment, or the call stops naming the variable.

| Provider | Variable | Default | Calls |
|---|---|---|---|
| OpenAI | `SPRITE_GEN_OPENAI_BASE_URL` | `https://api.openai.com/v1` | `gen --provider openai` images and edits, its vision checks (facing, the logo's text) |
| xAI | `SPRITE_GEN_XAI_BASE_URL` | `https://api.x.ai/v1` | `gen --provider grok` images and edits, its vision checks, the video facing check, `video` / `video-extend` / `video-edit` requests and polls, `video-resume` polls, the clip's download |
| Anthropic | `SPRITE_GEN_ANTHROPIC_BASE_URL` | `https://api.anthropic.com/v1` | `pixel-draw` messages, Message Batches, a batch's results file |
| Higgsfield | `SPRITE_GEN_HIGGSFIELD_BASE_URL` | `https://api.higgsfield.ai` | on its API key only: `gen --provider higgsfield` and `video --provider higgsfield` uploads, requests and polls, `video-resume --provider higgsfield` polls, the result's download |
| Gemini | `SPRITE_GEN_GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | `gen --provider gemini` images and edits |

The value is the API root with its version path, as the default is (Higgsfield's has none): a request for
`/images/generations` goes to `<value>/images/generations` with the same method,
headers and body it would have sent to the provider. The verbs that run others as
child processes (`gen-set`, `video-set`, the curation view's reroll and in-between
buttons) pass the environment on, so their children follow it too.

A URL the provider hands back to be fetched points at the provider's own hosts: the
finished clip xAI names, the results file of an Anthropic Message Batch, and the picture
or clip a Higgsfield job on the key made. With the
provider's variable set it is fetched through the same base, as
`GET <value>/sprite-gen/fetch?url=<the URL, percent-encoded>`, with the headers it
would have carried: the clip first without a token and once more with the bearer
token after a 401 or 403, the results file with the API key, Higgsfield's result with
none. A relay that forwards
the provider's API forwards these too, so a sandbox with no network of its own needs
nothing else. Without the variable the URL is fetched where it points, as before.

The variables reach the engine's own calls. A subscription login (`codex`, `claude`,
`agy`, the `higgsfield` CLI) runs in its own binary on its own network and does not read them; with
`SPRITE_GEN_LOGINS=off` none is used ([below](#subscription-logins-off)). The one
place that builds these URLs is `sprite_gen/gen/address.py`, and no other module
names a provider's address (`tests/gen/test_provider_address.py`).

Whoever sets a variable sends that provider's key, or the grok login's token, to the
address it names. Leave them unset unless a relay you run is there.

## Subscription logins off

`SPRITE_GEN_LOGINS=off` reads no subscription login, so every provider call runs on
its API key, as in a container that holds a key and no login. Unset or empty is `on`,
the order as before; any other value stops the call naming the variable.

| Route | `on` (unset) | `off` |
|---|---|---|
| xAI (`gen --provider grok`, the video verbs, Grok vision) | the grok login file first (`~/.grok/auth.json`, `GROK_HOME`); `XAI_API_KEY` only without one | `XAI_API_KEY`; the login file and `GROK_HOME` are not looked at |
| Anthropic (`pixel-draw`) | `claude auth status` first; `ANTHROPIC_API_KEY` only without a subscription login, and for `--batch` | `ANTHROPIC_API_KEY`; `claude` is not run |
| codex (`gen --provider codex`, its vision checks) | `codex login status`, then `codex exec` | not usable: `codex login status` is not run; a default codex [asks, or runs what you chose](#when-codex-cannot-run--ask-or-what-you-chose), naming `SPRITE_GEN_LOGINS=off`; `--provider codex` stops |
| Higgsfield (`gen` / `video` / `video-resume --provider higgsfield`) | `higgsfield account status` first; `HF_API_KEY_ID` + `HF_API_KEY_SECRET` or `HF_CREDENTIALS` only without a login | the key; `higgsfield` is not run |
| Antigravity (`gen --provider antigravity`) | `agy models`, then `agy -p` | not usable: `agy` is not run, and the call stops naming `SPRITE_GEN_LOGINS=off` |
| Google Flow (`gen` / `video` / `video-resume --provider gflow`) | `gflow models list`, `gflow auth list` and `gflow auth status`, then `gflow image` / `video` / `download` | not usable: `gflow` is not run, and the call stops naming `SPRITE_GEN_LOGINS=off` |
| OpenAI (`gen --provider openai`), Gemini (`gen --provider gemini`) | the key; there is no login | the same |

Each key keeps its own rule either way: set but empty is refused naming it, and a
missing key stops the call naming the key (and, with `off`, the variable). A login
that is there is never traded for the key while logins are on.

## A refused request sent again

One rule for every direct provider call — the OpenAI, Grok and Gemini image calls here, the
facing check, the clip request and polls of the video verbs (docs/video.md), the
Anthropic transport of `pixel-draw` (docs/pixel-draw.md), and Higgsfield on its key
(429, its documented "nothing created or charged") — in `sprite_gen/gen/retry.py`:

- **A POST is sent again only when its provider documents the answer as a request it
  did not take.** That request made nothing, so asking again buys nothing twice.

## CLI

```bash
sprite-gen gen \
  [--provider codex|grok|openai|higgsfield|antigravity|gemini|gflow] # optional; default = SPRITE_GEN_DEFAULT_PROVIDER env → your provider order → codex; when none can run it asks (exit 75). openai and gemini bill per call; higgsfield on its key does
  --prompt "…"            # or --prompt-file PROMPT.txt
  --out DEST.png \
  [--ref REF.png ...]     # repeatable; Grok accepts up to five references, openai up to sixteen, higgsfield what the model declares, antigravity up to three, gemini up to 14, gflow what the model declares (3..14)
  [--mask MASK.png]       # openai, gemini, higgsfield with --model nano_banana_3: white = what of the first --ref may change
  [--transparent [--alpha-mode auto|native|chroma] [--chroma-key magenta|green]] \
  [--white-check CHECK.png] \
  [--aspect-ratio 1:1]    # every provider but codex (ignored), e.g. 1:1 or 16:9; grok single-ref edits inherit the source ratio; openai maps it to a gpt-image size; higgsfield sends it when the model takes it; antigravity takes seven ratios, gemini fourteen, gflow five (1:1 16:9 9:16 4:3 3:4)
  [--quality low|medium|high|xhigh|max|auto] # billed effort; openai takes the range, grok takes auto/low/medium, higgsfield what the model declares
  [--resolution 1k|1.5k|2k]  # grok output-size tier, priced with --quality; higgsfield sends it when the model takes it; gemini 1k or 2k
  [--size WIDTHxHEIGHT]   # openai only: an exact size up to 3840x2160 (sides multiples of 16, ratio 1:3 to 3:1); every other provider refuses it
  [--model ID]            # grok and openai: the image model; higgsfield: a CLI job type on the login, a documented endpoint on the key; gflow: an image model or alias (`gflow models list`, default nano2); codex and antigravity: the driver model for this call
  [--layout-guide [figure]]  # attach the one-slot figure layout guide (bare flag)
  [--direction side|front|back|front_diagonal|back_diagonal [--facing right|left]] # add the engine's view sentence
  [--handed "the black smartwatch=left wrist" ...]  # with --direction: where an item on one side is in that view
  [--body-plan quadruped | --body-plan "the horse=quadruped" ...]  # with --direction: the view for that body
  [--report REPORT.json] \
  [--keep-session]        # codex: keep the rollout jsonl; antigravity: keep the agy conversation
```

Backward-compatible wrapper: `$SPRITE_GEN_ROOT/.venv/bin/python $SPRITE_GEN_ROOT/scripts/generate_sprite_image.py …` (same args).

- **Non-transparent**: the raw PNG (background included) is copied to `--out`.
- **`--transparent`**: publishes a clean RGBA PNG using the provider's transparency
  strategy (below). Either way a result with no transparent area, or any transparent
  pixel that still carries non-zero RGB, **fails loudly before the output or success
  report is published** (No Silent Fallback).
- The pre-process raw is preserved next to the destination as `<out>.raw.png` for audit.
- `--report` writes a `sprite-gen-image-report` JSON: provider, prompt, out/raw paths,
  `raw_bytes`, `elapsed_seconds`, `session_id` (codex, antigravity), an `alpha` block
  (`strategy` + the measured stats), the `chroma` stats when chroma keying ran, plus the provider `extra` block
  (`auth_source`, `transport`, `endpoint`, and the knobs the request actually
  carried).

- **`--direction`** adds the view sentence a sprite still is drawn with (`still_view_text`; a side or
  diagonal view also takes `--facing`, a front or back view refuses it) and records `extra.view`.
  **`--body-plan`** (with `--direction`; `quadruped`, `legless`, or `"<figure>=<plan>"` per figure of a
  scene) says that view without the feet, chest, hips, shoulders and shoes a person's still is drawn
  with, ending in what the body stands on; see
  [video-pipeline](video-pipeline.md#a-body-that-is-not-a-person----body-plan).
  **`--handed`** adds, per item, which of the character's own sides it is on and where that side is in
  the view; with it, `--facing-fix mirror` is refused and `regen` never mirrors. See
  [video-pipeline](video-pipeline.md#handedness--an-item-on-one-side).

## `--quality` and `--resolution` — the two billed knobs

They are one shared vocabulary; what a backend can honour is a per-provider
capability, declared in its adapter:

| Provider | `--quality` | `--resolution` |
|---|---|---|
| `codex` | refused — `image_gen` exposes no effort dial | refused |
| `grok` | `auto` `low` `medium` | `1k` `1.5k` `2k` |
| `openai` | `auto` `low` `medium` `high` `xhigh` `max` | refused — a gpt-image `size` comes from `--aspect-ratio` |
| `higgsfield` | what the model declares (`gpt_image_2_6`: all six; `xai/grok-imagine-image-2.0` on the key: `low` `medium`) | what the model declares (`gpt_image_2_6`: `1k` `2k`; on the key `1k` `2k`) |
| `antigravity` | refused — `generate_image` has none | refused |
| `gemini` | refused — the model has none | `1k` `2k` |
| `gflow` | refused — `gflow image` has none | refused |

- **Omitted = the provider's own default.**
- **A level a provider cannot honour fails before the call.** It is never dropped
  from a body you are about to pay for, and never downgraded to whatever the
  backend felt like returning (No Silent Fallback). "Refused" above is a loud error
  naming the flag, not a silently ignored argument.
- **grok prices an image on the pair**, so `2k` + `medium` costs more than `1k` +
  `low`. The resolution names are **tiers, not pixel counts**: the service decides
  the pixels. Nothing here derives a size from the name.
- Every call that spends API credit rather than a subscription prints the knobs it
  is being billed on in the same stderr line as the charge.

## Transparent output — strategy per provider

Each adapter declares the one
strategy it can execute, and `--alpha-mode auto` (the default) follows it:

| Strategy | Who | What happens | Refused when |
|---|---|---|---|
| `native` | `codex` (**first choice**), `openai` and `gemini` (`background: transparent`) | On codex the transport prompt asks image_gen for a genuinely transparent background; on openai the request carries `background: transparent` with `output_format: png`, which the API answers with a real alpha channel. Either way the decoded PNG's alpha is **measured**: no alpha band or `alpha_zero_pct: 0.0` refuses to publish, RGB under alpha 0 is scrubbed, partial alpha (1–254) is left as produced and reported as `partial_alpha_pct`. | The model drew a checkerboard / flat background (RGB image) — nothing can recover alpha from that, so the run fails instead of silently keying. |
| `chroma` | `grok`, `higgsfield`, `antigravity` and `gflow` (only option), `codex` with `--alpha-mode chroma` | Generate on a `#FF00FF` (or `#00FF00`) background — pick the key by subject colour (magenta subjects → green key) — and matte it out. Gradients and texture within that chroma family are supported. | `alpha_zero_pct: 0.0` after keying, nothing of the picture left (99.9 % or more keyed), or stale RGB under alpha 0; and, before keying, a background painted as a transparency checkerboard or in a colour with no chroma (below). |

- **`auto` steps down to `chroma` when `--ref` is attached**, on every native provider. The decision is made before
  the model runs, printed to stderr, and recorded as `alpha.strategy_source:
  "refs-attached"` (`provider-default` / `explicit` otherwise). `--alpha-mode native`
  still forces native alpha with refs — and fails loud on an RGB result.
- **The step down asks for its key.** A planned key needs a key background in the
  prompt, so the engine adds the `--chroma-key` key's line
  (`chroma.KEY_BACKGROUND_TEXT`, the sentence a clip's mid-step redraw also ends on)
  to a prompt that names no key, and leaves a prompt that does as it is — no second
  line. A prompt that names the other key is left on it: the matte reads the key off
  the borders. Write the key as "a magenta background" or "#FF00FF": "no green screen"
  reads as naming green, and "a background of pure magenta" is not read
  ([prompt-assembly](prompt-assembly.md#known-faults-kept-for-now)).
  `alpha.key_background` records `{"injected": true|false, "key": …}`,
  stderr says which, and the report's `prompt` is the prompt sent. Only `auto`'s step
  down adds the line: `--alpha-mode chroma` is the caller's own key and prompt, and a
  native run asks for alpha instead.
- **A ref run whose raw already has a transparent background is not keyed.** The key
  is planned before the model runs, but the raw is read before it is applied
  (`chroma.classify_raw_alpha`): a raw with an alpha band, at least 5 % of its pixels
  at alpha 0 and at least half of its one-pixel border at alpha 0 is `real-alpha`, and
  it is published on its own alpha through the `native` check
  (`alpha.strategy: "native"`, `alpha.strategy_source: "refs-attached-raw-alpha"`).
  A raw with no alpha band or no alpha-0 pixel — a drawn
  checkerboard, a key background, an opaque RGBA — is `no-alpha` and keyed
  (`strategy_source: "refs-attached"`), but a painted checkerboard is refused before
  keying (below). Alpha 0 that misses either bar is `ambiguous`:
  keyed, with a `warning` in the report and on stderr. The verdict and its
  numbers are in `alpha.raw_alpha` on every ref run that planned the key. The check
  belongs to `auto`'s step down only — `--alpha-mode chroma` keys whatever comes back.
  The judgment of the alpha band is one function,
  `chroma.alpha_verdict`: [`pixel-draw`](pixel-draw.md#gates)'s G3 asks it of every frame
  it drew (a sprite or icon frame must be `real-alpha`, a tile `no-alpha`).
- **A painted transparency checkerboard is refused before keying.** Asked for a key
  background, a model sometimes paints the grey and white checkerboard that editors show
  behind transparent pixels instead. The matte reads the key off the borders, so it reads
  the checkerboard and keys nearly the whole image away: a sheet keyed that way has
  nothing left to cut. A caller generates again.
- **A background with no chroma is refused before keying.** Asked for a key background, a
  model sometimes draws on white (or grey, or black). The matte works on chroma alone, where
  white, grey and black are one colour, so keyed on that reading it took the figure's whites,
  greys and outlines with the background and published a fully transparent picture (exit 0).
  The border reading the matte keys on (`extract.detect_background_key_ycc`) is judged by
  `extract.achromatic_key`, the matte's own rule ([chroma-alpha](chroma-alpha.md#chromamode-ycbcr--chrominance-plane-matting-opt-in)),
  and such a background stops the run with `the background is #FDFDFD, a colour with no chroma
  … not the green key the image was asked for`. The other key, and a shaded or pale key, are
  keyed as before. A raw whose background is already transparent (`chroma.alpha_verdict`:
  `real-alpha`) has no painted background to refuse: `--alpha-mode chroma` keys it on the
  declared key, so its outlines and greys stay.
- **A keyed picture with nothing left is refused.** 99.9 % or more of it keyed (the measured
  matte's bar for no subject left, `measured_matte.FULL_BACKGROUND_SHARE`) stops the run with
  `keying left nothing of the picture`, as `alpha_zero_pct: 0.0` does at the other end.
- `--alpha-mode chroma` on codex is for prompts that already carry a key background: the native request is **not** added to the prompt
  and the raw is keyed like a grok run.
- `--alpha-mode native` on a `chroma`-only provider **fails loud before any model
  call** — a strategy the backend cannot execute is not a fallback candidate, and
  native → chroma never happens silently either (the prompt shapes are different).

## Sprite-row usage

In the atlas pipeline the rows of a prepared run are generated by
`sprite-gen gen-set --run-dir <run>`: every non-mirrored state, `--concurrency` 6 at a
time, each row with the identity ref the run declares (`base-source.*`, or the accepted
direction anchor for a direction-contract action row — `sprite_gen.curate.anchor` owns
that choice) plus its layout guide, into `raw/<state>.png`. Each row gets
`reports/gen-set/<state>.json`, the batch writes `reports/gen-set/table.md` and
`set.report.json`, existing rows are reused unless `--force`, a direction run generates
its anchors before its rows and stops when an anchor failed, and the exit code is
non-zero when any row failed. `--provider` (`codex`, `grok` or `openai`) is honoured verbatim;
unspecified, it resolves exactly as `gen` does (above): a switch to the provider chosen for a
codex that cannot run is recorded per row with the row's `auth_source`, and rows that asked stop
the set with the question ([above](#when-codex-cannot-run--ask-or-what-you-chose)). Each row's
output goes to its log, but a row's billing line and a provider switch also print on the
terminal as they happen, so a metered row is never announced only in a file.

One row by hand is the same call `gen-set` makes: `--provider codex` (or `grok`) with
`prompts/<state>.txt`, writing `raw/<state>.png`.
The row prompts are `prepare`'s. For a body that is not one biped,
`prepare --body-plan quadruped` (or `legless`, or `"<figure>=<plan>"` per figure) writes every row
without a part the body lacks and says what it stands on
([sheet rows](video-pipeline.md#the-sheet-rows--prepare---body-plan)).
The row prompts still carry the request chroma key on the background and frame
extraction removes it downstream — rows are generated **without** `--transparent`, so
the native strategy does not apply to them.
The correction loop (`sprite-gen correction-loop --provider-command …`) can drive this
`gen` command as its regeneration step so inspect → score → hint → regenerate closes
against a real provider.

## Speed

Pick per need: grok for speed, codex
for tighter prompt adherence.

## `--layout-guide` — room above the head and under the feet

A single still drawn from words tends to fill its frame top to bottom. Animated in place
(a walk bobs, a jump rises), the head then touches the top of the frame. `--layout-guide`
draws the one-slot form of the row guide `prepare` writes for every row and attaches it
after any `--ref`:

- the frame, its inner safe box at the row guide's margin, and the centre line;
- an orange **crown line** and a teal **floor line**, each one margin *inside* the safe
  box. On the box's own edges a crown line
  leaves hair and hats to fill the room above it, and a floor line reads as a frame
  edge that the feet float above.

The prompt gains a paragraph saying what each line means: the anatomical top of the
skull on the orange line (hair, hats, raised limbs and props ignored, but kept inside
the box), the supporting soles on the teal line, the two lines as scale and height
rather than artwork, and nothing of the guide itself in the output. The guide is drawn
for `--aspect-ratio` (square without one) and the report records the cell it used in
`extra.layout_guide` (size, safe margins, `crown_y`, `floor_y`); the report's `refs` are
still the caller's own.

The guide is an attached image, so it changes the call: openai sends it to
`/images/edits` and bills it as image input, grok sends it as a reference, and
`--transparent` steps down to chroma keying as it does for any `--ref`. How closely a
model follows the guide differs from model to model, so measure the one you use
(`--model`) on your own subjects before relying on it.

## `--trim-alpha` — the bottom edge is the foot line

A generated transparent still carries an unpredictable band of empty alpha under the
feet and around the sides; two stills placed on the same floor line then stand at
different heights, and a still swapped for a strip cell (whose feet sit on the cell
bottom) jumps. `--trim-alpha` (only with `--transparent`) crops the published PNG to the
bbox of its opaque pixels (alpha ≥ 8) after the transparency step, so the image's bottom
edge *is* the ground-contact line. The subject is never cut — only fully transparent
margin goes — and the report records `extra.trim_alpha` with the `bbox`, `before` /
`after` sizes and the `margin_px` removed on each side. The `.raw.png` beside the output
is untouched.

