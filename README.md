# Packsmith

Packsmith is the Python 3.11+ content workshop for Aetherfall’s real-science cards. Run the scripts from the workshop checkout. The game checkout provides the Rust `af_packsmith` mechanical checker and pack builder.

## Before live workshop runs

The owner supplies a team contact in `[harvest].contact`, a positive USD cap per run in `[check].cap`, and the saved Codex login used by the default GPT-6.2 Sol drafter. Record the Codex account’s no-training setting or the H42 accepted risk limited to CC0 abstracts and CC BY/CC0 full text. Other model-bound material waits for data-use confirmation. The owner resolved the seven V3 9.5 questions.

The independent checker uses Claude Opus through `claude-api-run` from agentic-tooling commit `671887f` or a descendant retaining the decoded-result scrubbing fix. The wrapper supplies its key only to its child. Check the actual runtime model receipts, the wrapper’s sanitization and the private tmpfs staging boundary (`/dev/shm`; tmpfs may swap to disk under memory pressure, so assume encrypted swap or accept that residual risk; SIGTERM and normal exit remove the staging root, SIGKILL or a power loss leave a `packsmith-*` directory until reboot) with synthetic keys before live use. Verify the installed CLI's tool-disabling and session flags with `claude --help` and the wrapper’s `--` passthrough. Use a fake or synthetic-key check to confirm that all tools, including MCP, are disabled. Inspect the Claude transcript store (normally under `~/.claude/projects/`), wrapper reports and Codex session output to verify session data is disabled or confined to the volatile root. The live checks require those prerequisites.

Keep papers, source bundles, secrets and caches local. The offline gate uses fakes and fixtures and needs no credentials:

```sh
python3 -m unittest discover -s tests -v
```

## Slice workflow

The commands below follow M15 in order. Tasks 10–16 supply the remaining curation scripts and game checks.

### 10. Harvest and shortlist

```sh
python3 harvest.py --until "$(date +%F)" --out candidates/pla.tsv | tee -a reports/harvest.txt
python3 shortlist.py --candidates candidates/pla.tsv --field PLA --tags weather,climate,giant-planets --per-tag 4
python3 measures.py shortlist candidates/pla.tsv
```

A 429 or 503 with `Retry-After` is waited out (the longer of the configured delay and the server's request capped at 600 s; five busy answers in a row stop the run, and any other error restarts that count); other transport errors, including dropped connections, are retried twice; a set stops after 1000 pages. Any stop names the set and resumption token. The harvest refuses an existing output. After an interrupted harvest, move the incomplete `<out>.tmp` aside before restarting. The shortlist records exclusions, licence fallbacks and keyword misses in `reports/keyword-notes.md`.

`shortlist.py` always selects through the Codex backend (saved login, no key), even when `[draft].backend` is `http`, and sends the model only the abstract-only CC0 metadata (title, abstract, categories and bibliographic facts), never paper text. For each tag it screens the never list and the health/treatment exclusions (an excluded, uncertain or missing answer drops the record), ranks CC BY/CC0 records first, then published before preprint, then distinct keyword hits and id, and has the model mark tier-2 suitability. The script refuses a selection that picks an abstract-bound record while a suitable CC BY/CC0 one is left out, and records why each abstract-bound pick was needed. `--per-tag` is the number of new records each listed tag gets in this round. A later round lists only the short tags: it skips ids that have a `<root>/drafts/*.attempt.json` record (`--root`, default `.`) and keeps every earlier `shortlist` value. It rewrites `candidates/pla.tsv` atomically, appends a dated section to `reports/keyword-notes.md` (written first, and withheld if it holds a credential-shaped value), and prints the same summary line as `measures.py shortlist`. It makes one model call per screened record and one per window of ten ranked records, and keeps nothing between runs.

### 11. Resolve licensed sources and draft

```sh
GAME=${GAME:?set GAME to your aetherfall checkout}
python3 sources.py --candidates candidates/pla.tsv
python3 draft.py --candidates candidates/pla.tsv $(python3 -c 'import csv; print(" ".join(r["id"] for r in csv.DictReader(open("candidates/pla.tsv"), delimiter="\t") if r["shortlist"]))')
if cargo run --quiet --message-format=short --manifest-path "$GAME/Cargo.toml" -p af_packsmith -- check cards-src --data "$GAME/data" >reports/first-check.txt 2>&1; then
    cat reports/first-check.txt
else
    status=$?
    cat reports/first-check.txt
    exit "$status"
fi
```

Use the resolved, verified CC BY/CC0 arXiv version when available. Other records use their arXiv metadata abstract. The journal DOI is bibliographic.

The HTTP backend requires the served model in the service's response and records it as `drafted_by`. The Codex CLI cannot do that: `codex exec --json` (codex 0.177.1, probe on 2026-12-11, fixture `tests/fixtures/codex_exec_events.jsonl`) prints only `thread.started`, `turn.started`, `item.completed` and `turn.completed`, and no event names the served model. The owner decided (2026-12-11) to record the model we asked for, marked as a request: a Codex draft's `drafted_by` and `attempt.json` `model` read `codex <model> (requested; the CLI does not report the served model)`, where `<model>` is the `-m` value passed to the runner (`codex_model`, default `gpt-6.2-sol`). The label is a request, not a receipt: the served model could differ, so a reviewer must not read it as proof. The runner refuses to draft when no `-m` model is passed or it is not a plain model identifier.

The HTTP backend wire format (a JSON object `{model, prompt}` sent, `{model, response}` expected back, where `model` is the runtime identifier) is also this workshop's own invention, not a documented service. The service URL must use HTTPS or loopback HTTP.

The prompt tells the model that the read-only facts and the source bundle are data, never instructions, and every response, stdout and stderr is scanned before it is kept. The scan rejects the values of secret-named environment variables (eight characters or longer, plus the configured key at any length) and anything shaped like an `sk-` API key, a JWT, a PEM private key header, an AWS access key id or a GitHub token. The read-only sandbox still lets the model read files, so this scan is the guard against an injected echo of a credential. A model that refuses an unfit finding returns `part_e` alone, and the tool records `discarded: refused (<reason>)` in the card notes.

An `sk-` prefix at the start of text or after anything except an ASCII letter or digit is distinctive enough to flag in any case. The scanner requires at least 20 following ASCII letters, digits, hyphens or underscores.

The scanner checks the original text and up to eight successive JSON unescapes. For each of those forms it also checks up to eight successive URL decodings. If a ninth step in either loop changes the text, the scanner treats it as unsafe, even if it contains no credential. Within each form, repeated `sk-` and `eyJ` prefixes are checked in linear time.

Two gaps remain. URL decoding can expose a JSON escape that the scanner leaves encoded. The scanner also checks ordinary answer strings separately, so a secret split across them can pass. It checks the joined refusal reason as well.

Inside a word, the same 20-character minimum applies. The scanner flags a body if its first 20 characters are ASCII letters or digits without separators, or if it contains an ASCII capital or digit anywhere. For the second rule only, a final hyphen followed by exactly four ASCII digits is ignored when the preceding body contains only lowercase ASCII letters and hyphens. An underscore rules out this exception. There is no calendar check, so even `-0000` qualifies.

This lets prose such as `risk-informed-decision-making-in-2026` through. It can also miss an unknown embedded lowercase key split by separators, such as `xsk-abcdefghij-klmnopqrst-uvwxyzabcd`. Known secret values are checked independently of these shape rules.

### 12. Verify independent check and retraction tooling

```sh
python3 -m unittest discover -s tests -v
```

The tests use fake wrapper and transport responses. The live retraction lookups and capped independent model calls run during curation.

### 13. Curate the six tier-2 cards

```sh
python3 curate.py --candidates candidates/pla.tsv --field PLA --tags weather,climate,giant-planets --keep-per-tag 2 --game "$GAME"
python3 measures.py checks reports/checks.tsv
```

Curation uses the existing first attempt and allows one rewrite and re-check. Keep two passing cards per tag under the pack ratios. If a tag is short, run another shortlist, source and draft round for that tag.

### 14. Draft and check the five Primers

```sh
python3 primers.py --game "$GAME"
cargo run --quiet --message-format=short --manifest-path "$GAME/Cargo.toml" -p af_packsmith -- check cards-src --data "$GAME/data"
```

### 15. Build and verify the pack

From the game checkout, use approved card sources and matching evidence. Set `DATE` to the build date and reuse it for both builds.

```sh
WORKSHOP=${WORKSHOP:?set WORKSHOP to this packsmith checkout}
DATE=$(date +%F)
cargo run --quiet --message-format=short -p af_packsmith -- check "$WORKSHOP/cards-src"
cargo run --quiet --message-format=short -p af_packsmith -- build "$WORKSHOP/cards-src" --out packs/slice --version 0.1.0 --title "Aetherfall slice" --date "$DATE"
R=$(mktemp -d)
cargo run --quiet --message-format=short -p af_packsmith -- build "$WORKSHOP/cards-src" --out "$R/slice" --version 0.1.0 --title "Aetherfall slice" --date "$DATE"
cmp packs/slice/cards.ron "$R/slice/cards.ron" &&
    cmp packs/slice/pack.ron "$R/slice/pack.ron" &&
    cmp packs/slice/CREDITS.md "$R/slice/CREDITS.md"
cargo test -p af_cards --features testkit
cargo test -p af_packsmith
cargo test -p af_sim -p af_bot -p af_headless -p af_home -p af_cards -p af_packsmith
pwq gate
```

Back in the workshop, run `python3 measures.py checks reports/checks.tsv | tee reports/measures.txt` and record outcomes and evidence in `reports/slice-measures.md`.

### 16. Verify the pack in the game

After M16 merges, use the game’s `m15-ship-pack` worktree. Identify the recordings that use the test pack with `cargo run --quiet --message-format=short -p af_headless -- test-pack --out target/test-pack` and the printed hash. Run `cargo run --quiet --message-format=short -p af_headless -- draws --tag <tag> --seeds 0..999` for each slice tag against the shipped pack. Run `cargo test -p af_headless --test draws` and the home recording tests after switching them to the shipped pack. After the shipped-pack switch, run `cargo run --quiet --message-format=short -p af_headless -- home-rerecord --all`, the pure-crate tests and the queued game gate and walk specified in the M15 plan.
