# Packsmith

Packsmith is the Python 3.11+ content workshop for Aetherfall’s real-science cards. Run the scripts from the workshop checkout. The game checkout provides the Rust `af_packsmith` mechanical checker and pack builder.

## Before live workshop runs

The owner supplies a team contact in `[harvest].contact`, a positive USD cap per run in `[check].cap`, and the saved Codex login used by the default GPT-6.2 Sol drafter. Record the Codex account’s no-training setting or the H42 accepted risk limited to CC0 abstracts and CC BY/CC0 full text. Other model-bound material waits for data-use confirmation. The owner resolved the seven V3 9.5 questions.

The independent checker uses Claude Opus through `claude-api-run` from agentic-tooling commit `671887f` or a descendant retaining the decoded-result scrubbing fix. The wrapper supplies its key only to its child. Check the actual runtime model receipts, the wrapper’s sanitization and the private RAM-backed staging boundary with synthetic keys before live use. Verify the installed CLI's tool-disabling and session flags with `claude --help` and the wrapper’s `--` passthrough. Use a fake or synthetic-key check to confirm that all tools, including MCP, are disabled. Inspect the Claude transcript store (normally under `~/.claude/projects/`), wrapper reports and Codex session output to verify session data is disabled or confined to the volatile root. The live checks require those prerequisites.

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

The harvest refuses an existing output. After an interrupted harvest, move the incomplete `<out>.tmp` aside before restarting. The shortlist records exclusions, licence fallbacks and keyword misses in `reports/keyword-notes.md`.

### 11. Resolve licensed sources and draft

```sh
GAME=${GAME:?set GAME to your aetherfall checkout}
python3 sources.py --candidates candidates/pla.tsv
python3 draft.py --candidates candidates/pla.tsv $(python3 -c 'import csv; print(" ".join(r["id"] for r in csv.DictReader(open("candidates/pla.tsv"), delimiter="\t") if r["shortlist"]))')
cargo run --manifest-path "$GAME/Cargo.toml" -p af_packsmith -- check cards-src --data "$GAME/data" | tee reports/first-check.txt
```

Use the resolved, verified CC BY/CC0 arXiv version when available. Other records use their arXiv metadata abstract. The journal DOI is bibliographic.

The draft runner requires an actual model/version receipt. The offline Codex fixture supplies a structured receipt. Live Codex needs a verified CLI or adapter that exposes the provider's runtime model/version in the event stream. A run with a missing or ambiguous receipt remains shortlisted. The HTTP backend sends a JSON object with `model` and `prompt` and expects `model` (the runtime identifier) and `response` (the answer text). The service URL must use HTTPS or loopback HTTP.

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
cargo run --manifest-path "$GAME/Cargo.toml" -p af_packsmith -- check cards-src --data "$GAME/data"
```

### 15. Build and verify the pack

From the game checkout, use approved card sources and matching evidence. Set `DATE` to the build date and reuse it for both builds.

```sh
WORKSHOP=${WORKSHOP:?set WORKSHOP to this packsmith checkout}
DATE=$(date +%F)
cargo run -p af_packsmith -- check "$WORKSHOP/cards-src"
cargo run -p af_packsmith -- build "$WORKSHOP/cards-src" --out packs/slice --version 0.1.0 --title "Aetherfall slice" --date "$DATE"
R=$(mktemp -d)
cargo run -p af_packsmith -- build "$WORKSHOP/cards-src" --out "$R/slice" --version 0.1.0 --title "Aetherfall slice" --date "$DATE"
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

After M16 merges, use the game’s `m15-ship-pack` worktree. Identify the recordings that use the test pack with `cargo run -q -p af_headless -- test-pack --out target/test-pack` and the printed hash. Run `cargo run -p af_headless -- draws --tag <tag> --seeds 0..999` for each slice tag against the shipped pack. Run `cargo test -p af_headless --test draws` and the home recording tests after switching them to the shipped pack. After the shipped-pack switch, run `cargo run -p af_headless -- home-rerecord --all`, the pure-crate tests and the queued game gate and walk specified in the M15 plan.
