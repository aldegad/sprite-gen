# `sprite-gen capabilities`: what the engine can do, for a machine to read

> Owns: `sprite-gen capabilities`: the machine-readable list of every verb and argument, read off the CLI's parser, the providers each verb may call and be billed by, and the provider address and login variables · Index: [docs/README.md](README.md)

```bash
sprite-gen capabilities > capabilities.json
```

It prints one JSON line and takes no arguments. An agent driving the engine reads
it once instead of running `--help` for every verb. It is about a quarter of the
bytes of the top-level help and every verb's and old name's `--help` together (piped,
at the default width).

Every verb and every argument is read off the parser the CLI runs (`cli.COMMANDS`
and the parser built from it). A verb or flag added to the CLI is listed with
nothing else written, and an argument `--help` hides is not listed either. The one
fact the parser does not hold is which providers a verb may call. That is the table
`PROVIDER_CALLS` in `sprite_gen/workflow/capabilities.py`, the only place it is
written, with `CLOUD_CALLS` beside it for the verbs that call the opt-in cloud. `tests/workflow/test_capabilities.py` checks the list against the parser and
against every verb's printed options.

## The document

| Key | What it holds |
|---|---|
| `kind` | `sprite-gen-capabilities` |
| `version` | the installed package's version (`unknown` from a bare checkout) |
| `providers` | per provider (`openai`, `xai`, `anthropic`, `higgsfield`, `gemini`): `base_url_env` (the variable that moves its calls), `base_url` (the documented address used when it is unset), `key_env` (its API key), and `key_env_pair` where the key may also be given as two variables, its id and its secret (`higgsfield`: `HF_API_KEY_ID`, `HF_API_KEY_SECRET`); docs/gen.md, [provider addresses](gen.md#provider-addresses). And `cloud`, the opt-in SpriteGen cloud, which has no key and no address variable: `base_url` (the documented origin) and `login` (`sprite-gen login`, which signs in at it or at `--origin`); [cloud.md](cloud.md) |
| `logins_env` | `SPRITE_GEN_LOGINS`, where `off` turns subscription logins off ([subscription logins off](gen.md#subscription-logins-off)) |
| `codex_driver` | the model and effort a codex generation runs on with no `--model`: `model`, `effort`, `model_from` and `effort_from` (`saved` or `built-in`), and `built_in` (`model`, `effort`); [the codex driver model](gen.md#the-codex-driver-model) |
| `verbs` | every verb, in the order of `sprite-gen --help`'s table |

The document says what the engine can do, not how this process is set up: a variable
set in the environment does not change it. The one exception is `codex_driver`, read
from the saved settings so a tool can show the driver in effect; a settings file that
cannot be read stops the command.

Each verb:

| Key | What it holds |
|---|---|
| `domain` | its group in `sprite-gen --help` (`sprite_gen/_modules.py`) |
| `description` | the line `sprite-gen --help` prints for it |
| `providers` | the providers it may call over HTTP; absent when it calls none |
| `paid` | whether running it may be billed by a provider: true for every verb that calls one, except `video-resume`, which asks for a clip an earlier run bought, and the cloud's `login`, `whoami` and `pull`, which buy nothing |
| `old_names` | earlier names that still run it (`video-follow` for `video-sway`) |
| `args` | its arguments, in the order `--help` lists them |
| `exclusive` | groups of which at most one is given: `one_of` (argument names), `required` when one must be |
| `commands` | its own sub-verbs (`rife install`), each with `description`, `args` and `exclusive` |

Each argument holds only what applies:

| Key | What it holds |
|---|---|
| `name` | its long spelling (`--out`), or its name for a positional one |
| `aliases` | its other spellings (`-o`, `--no-loop`) |
| `positional` | true for a positional argument |
| `type` | `path`, `int`, `float`, `flag` (takes no value), or the name of the reading function the parser uses (`grid` for `COLSxROWS`, `region`, `box`, ...); absent for text |
| `nargs` | how many values, as argparse says it (`*`, `?`) |
| `repeat` | true when it may be given more than once |
| `default` | its default; a flag's only when it is not off |
| `required` | true when it must be given |
| `choices` | the values it takes |

Paths are written with `/`. A verb's argument meanings, units and examples are in
its `--help` and its doc ([docs/README.md](README.md)).

## The providers each verb may call

| Verb | Providers | Paid |
|---|---|---|
| `gen`, `gen-set`, `logo` | `openai` (`--provider openai`), `xai` (`--provider grok`), `higgsfield` (`--provider higgsfield` on its API key), `gemini` (`--provider gemini`); codex, `agy` (`--provider antigravity`), `gflow` (`--provider gflow`) and the `higgsfield` CLI run on their own logins | yes |
| `pixel-draw` | `anthropic` | yes |
| `curation` | `xai` (the reroll and in-between buttons on grok; codex on its own login) | yes |
| `video`, `video-set` | `xai`, `higgsfield` (`--provider higgsfield`, `video-set --video-provider higgsfield`); `gflow` (`--provider gflow`, `video-set --video-provider gflow`) runs on its own CLI login | yes |
| `video-extend`, `video-edit` | `xai` | yes |
| `video-resume` | `xai`, `higgsfield` (`--provider higgsfield`); `gflow` (`--provider gflow`) on its own CLI login | no |
| `gen` | also `cloud`, by `--provider cloud` alone (credits, after the price was asked and confirmed) | yes |
| `anim` | `cloud` (credits, after the price was asked and confirmed) | yes |
| `login`, `whoami`, `pull` | `cloud` | no |

Every other verb calls no provider; of the cloud's own, `logout` and `open` call none.
