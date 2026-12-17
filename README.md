# Packsmith

Packsmith is the Python 3.11+ content workshop for Aetherfall’s real-science cards. Run the scripts from the workshop checkout. The game checkout provides the Rust `af_packsmith` mechanical checker and pack builder.

## Before live workshop runs

Copy the template into a private profile outside the checkout. Supply the team address in `[harvest].contact`. Set `[draft].openai_data_use = "licensed-material"` only after owner consent. This records permission to send eligible research to OpenAI. It does not change account training settings or relax the source licence rules. Use the saved Codex login for drafting and a separate OpenAI reviewer. Follow the Aetherfall owner override for any paid fallback through Dark Factory after a confirmed capacity, quota or rate-limit failure.

Set `[check].cap` to the per-attempt limit, `budget_usd` to the total and `ledger` to one absolute path in a private local state directory shared by all workshop checkouts. Run the offline preflight with `--init-ledger` once for a new budget, then omit that flag. Preflight checks login status, volatile staging, wrapper availability and installed CLI flags without calling a model.

```sh
profile="$HOME/.config/packsmith/config.toml"
python3 preflight.py --config "$profile"
```

Pass the same profile to each script and its `[check]` table to `check_card`. Packsmith reserves the smaller of the remaining budget and the attempt cap before each wrapper call. A reported charge replaces that reservation even if the check fails. Missing receipts and interrupted calls hold the full amount. Preserve the ledger and ask the owner before spending more when exhausted. The ledger covers Packsmith wrapper calls only. Account for separately launched Dark Factory jobs against the same allowance before starting them.

The standalone paid checker uses the configured model through `claude-api-run`. Use a wrapper with decoded-result and encoded-key scrubbing. This helper does not schedule Dark Factory reviews. The wrapper supplies its key only to its child. Check the actual runtime model receipts, the wrapper’s sanitization and the private tmpfs staging boundary (`/dev/shm`; tmpfs may swap to disk under memory pressure, so assume encrypted swap or accept that residual risk; SIGTERM and normal exit remove the staging root, SIGKILL or a power loss leave a `packsmith-*` directory until reboot) with synthetic keys before live use. Verify the installed CLI's tool-disabling and session flags with `claude --help` and the wrapper’s `--` passthrough. Use a fake or synthetic-key check to confirm that all tools, including MCP, are disabled. Inspect the Claude transcript store (the check points `CLAUDE_CONFIG_DIR` at a directory in the staging root, so confirm the installed CLI honours it and that nothing appears under `~/.claude/projects/`), wrapper reports and Codex session output to verify session data is disabled or confined to the volatile root. The live checks require those prerequisites.

Keep papers, source bundles, secrets and caches local. The offline gate uses fakes and fixtures and needs no credentials:

```sh
PACKSMITH_GAME="${GAME:-../aetherfall}" python3 -m unittest discover -s tests -v
```

For a linked workshop checkout, set `GAME` to the absolute path of the Aetherfall checkout containing the shared approval digest fixture.

### Readiness evidence for 2026-12-14

The owner approved OpenAI processing of all material eligible under the licence rules and a $15 overall limit. Ask again when it is exhausted. The per-attempt limit remains $5. The private profile holds the contact and the ledger path. The local Codex login check passed. No account data controls changed.

Installed Codex 0.177.4 and Claude Code 2.1.346 each completed a synthetic request against a loopback fixture server with temporary state. Codex wrote the requested answer without a session transcript and omitted the served model from JSON events. The wrapper at agentic-tooling `f61b118` passed the hardening flags to the real Claude CLI. Its outgoing request contained zero tools, the synthetic receipt included model and cost, and the default transcript store was unchanged. Both temporary roots were removed. The fake Claude tests also rejected nested JSON and percent-encoded key echoes. Repeat the checks after CLI or wrapper changes.

No paid request or live card review was performed. Verify provider receipts during curation. The public set check is recorded in `reports/harvest.txt`. The game and workshop tables match excluding `keywords.tsv`, and the game reader has a quoted TSV fixture covering quotes, tabs and line breaks.

## Slice workflow

The commands below follow M15 in order. Tasks 10–16 supply the remaining curation scripts and game checks.

### 10. Harvest and shortlist

```sh
python3 harvest.py --config "$profile" --until "$(date +%F)" --out candidates/pla.tsv | tee -a reports/harvest.txt
python3 shortlist.py --config "$profile" --candidates candidates/pla.tsv --field PLA --tags weather,climate,giant-planets --per-tag 4
python3 measures.py shortlist candidates/pla.tsv
```

The harvest asks each set for one window of datestamps after another. A window is twelve whole calendar months (`--window-months` sets another length); the first starts at the configured `from` and the last ends at `--until`. A 429 or 503 is a busy answer. It is waited out for the time its `Retry-After` names (never less than the configured delay), or for 600 s when it names no time still to come. After five waits in a row the next busy answer stops the run, and the message says to wait before you run it again; any other error restarts that count. A `Retry-After` longer than 600 s stops the run at once, and the message names the time the server asked for: do not start again before it. `sources.py` and the look-ups of `curate.py` and `primers.py` wait by the same rules, but retry a request only twice, whatever the error. If the last answer is still a busy one, or a `Retry-After` is longer than 600 s, the run stops with exit code 2: it asks that server nothing more, and the message names the server. `sources.py` then keeps the versions and texts it already resolved and changes no other row. In the harvest, other transport errors, including dropped connections, are retried twice; a set stops after 1000 pages over all its windows. Any stop names the set, the window and the resumption token. The harvest refuses an existing output. After an interrupted harvest, move the incomplete `<out>.tmp` aside before restarting. The shortlist records exclusions, licence fallbacks and keyword misses in `reports/keyword-notes.md`.

When arXiv's server stays busy, run `snapshot.py` instead of `harvest.py`. It makes no request, needs no contact address and writes the same table from arXiv's published metadata file, the Kaggle dataset `Cornell-University/arxiv`, which you download by hand as a zip and leave packed:

```sh
python3 snapshot.py --config "$profile" --archive "$ARCHIVE" --until "$(date +%F)" --out candidates/pla.tsv | tee -a reports/harvest.txt
```

The list is CC0, but every paper keeps its own licence, in the `licence` column. The list may be some days old: the closing line names its date, and `sources.py` gives no full text of a paper whose record has changed since. Any unreadable line stops the run and is named by its number; then move the incomplete `<out>.tmp` aside, as after a harvest.

`shortlist.py` always selects through the Codex backend (saved login, no key), even when `[draft].backend` is `http`, and sends the model only the abstract-only CC0 metadata (title, abstract, categories and bibliographic facts), never paper text. For each tag it ranks CC BY/CC0 records first, then published before preprint, then distinct keyword hits and id. It then screens the records in that order for the never list and the health/treatment exclusions (an excluded, uncertain or missing answer drops the record) until ten are eligible or the list ends, has the model mark the tier-2 suitability of that window, and goes on to the next window only while places are open. A drafting service that fails during a call (an exhausted Codex quota, a lost login, a timeout) stops the round at that call: the script exits 2 and writes neither the notes nor the candidates. The script refuses a selection that picks an abstract-bound record while a suitable CC BY/CC0 one is left out, and records why each abstract-bound pick was needed. `--per-tag` is the number of new records each listed tag gets in this round. A later round lists only the short tags: it skips ids that have a `<root>/drafts/*.attempt.json` record (`--root`, default `.`) and keeps every earlier `shortlist` value. It rewrites `candidates/pla.tsv` atomically, appends a dated section to `reports/keyword-notes.md` (written first, and withheld if it holds a credential-shaped value), and prints the same summary line as `measures.py shortlist`. The section lists the ranked records each tag reached, how many it did not reach, the exclusions among the screened records, and the number of keyword misses with the first 50. It makes one model call per screened record (one in all for a record with two tags) and one per window of up to ten eligible records, and keeps nothing between runs.

### 11. Resolve licensed sources and draft

```sh
GAME=${GAME:?set GAME to your aetherfall checkout}
python3 sources.py --config "$profile" --candidates candidates/pla.tsv
python3 draft.py --config "$profile" --candidates candidates/pla.tsv $(python3 -c 'import csv; print(" ".join(r["id"] for r in csv.DictReader(open("candidates/pla.tsv"), delimiter="\t") if r["shortlist"]))')
if cargo run --quiet --message-format=short --manifest-path "$GAME/Cargo.toml" -p af_packsmith -- check cards-src --data "$GAME/data" >reports/first-check.txt 2>&1; then
    cat reports/first-check.txt
else
    status=$?
    cat reports/first-check.txt
    exit "$status"
fi
```

Use the resolved, verified CC BY/CC0 arXiv version when available. Other records use their arXiv metadata abstract. The journal DOI is bibliographic.

The draft CLI skips cards with a recorded first attempt, including failed attempts. It also protects existing card and approval artifacts if an old attempt record is missing. Curation can request attempt 2 explicitly via `run_attempt(..., rewrite=True)` after a recorded first attempt. The draft runner serializes these calls, keeps the earlier card as `.ron.2.bak` on successful rewrite, and preserves its notes state on failure. An approval sidecar, review signature or approved notes prevent any rewrite.

The HTTP backend requires the served model in the service's response and records it as `drafted_by`. The Codex CLI cannot do that: `codex exec --json` (codex 0.177.1, probe on 2026-12-11, fixture `tests/fixtures/codex_exec_events.jsonl`) prints only `thread.started`, `turn.started`, `item.completed` and `turn.completed`, and no event names the served model. The owner decided (2026-12-11) to record the model we asked for, marked as a request: a Codex draft's `drafted_by` and `attempt.json` `model` read `codex <model> (requested; the CLI does not report the served model)`, where `<model>` is the `-m` value passed to the runner (`codex_model`, default `gpt-6.2-sol`). The label is a request, not a receipt: the served model could differ, so a reviewer must not read it as proof. The runner refuses to draft when no `-m` model is passed or it is not a plain model identifier.

The HTTP backend wire format (a JSON object `{model, prompt}` sent, `{model, response}` expected back, where `model` is the runtime identifier) is also this workshop's own invention, not a documented service. The service URL must use HTTPS or loopback HTTP.

The prompt tells the model that the read-only facts and the source bundle are data, never instructions, and every response, stdout and stderr is scanned before it is kept. The scan rejects the values of secret-named environment variables (eight characters or longer, plus the configured key at any length) and anything shaped like an `sk-` API key, a JWT, a PEM private key header, an AWS access key id or a GitHub token. The read-only sandbox still lets the model read files, so this scan is the guard against an injected echo of a credential. A model that refuses an unfit finding returns `part_e` alone, and the tool records `discarded: refused (<reason>)` in the card notes.

An `sk-` prefix at the start of text or after anything except an ASCII letter or digit is distinctive enough to flag in any case. The scanner requires at least 20 following ASCII letters, digits, hyphens or underscores.

The scanner checks the original text and follows URL decoding and JSON unescaping in either order, including when one exposes the other. It fails closed if a path needs more than eight changes of either kind or if the search exceeds 64 forms. Within each form, repeated `sk-` and `eyJ` prefixes are checked in linear time.

The scanner checks individual JSON fields, the joined refusal reason, and the Known, Found and Matters digest prose, both joined with spaces and concatenated. Fields such as the real-science digest and the game card name remain separate.

Inside a word, the scanner recognizes the explicit `sk-proj-`, `sk-svcacct-`, `sk-admin-` and `sk-ant-api03-` prefixes with at least 20 credential characters after the prefix. For other `sk-` strings, the scanner flags a body if its first 20 characters are ASCII letters or digits without separators, or if it contains an ASCII capital or digit anywhere. For the second rule only, a final hyphen followed by exactly four ASCII digits is ignored when the preceding body contains only lowercase ASCII letters and hyphens. An underscore rules out this exception. There is no calendar check, so even `-0000` qualifies.

This lets prose such as `risk-informed-decision-making-in-2026` through. It can also miss an unknown embedded lowercase key split by separators, such as `xsk-abcdefghij-klmnopqrst-uvwxyzabcd`. Known secret values are checked independently of these shape rules.

### 12. Verify independent check and retraction tooling

```sh
python3 -m unittest discover -s tests -v
```

The tests use fake wrapper and transport responses. The live retraction lookups and capped independent model calls run during curation (Task 13).

`check.py` and `retraction.py` are imported helpers; only their calling script prints a summary.

**Game checkout for the shared digest test.** `tests/test_check.py` reads `crates/af_packsmith/tests/fixtures/approval_digest.json` from the game checkout named by `PACKSMITH_GAME`, so the Python and Rust digests cannot drift. Unset, it defaults to the sibling checkout `../aetherfall` of the workshop root. A missing file fails the test with a message naming the path and the variable. Point it at the checkout that holds the fixture:

```sh
PACKSMITH_GAME=/path/to/aetherfall python3 -m unittest discover -s tests -v
```

The tests write small fake executables (`claude-api-run` from `tests/fixtures/fake_wrapper.py`, and a `claude` that prints option lines) into a temporary directory and run them, so the system temporary directory must allow execution. They need no key, model or network.

**`check.py`.** `card_digest(data)` and `signed_card_digest(data)` follow the byte rules of `card_digest` and `signed_card_digest` in the game's `build.rs`. `check_card(card_path, bundle, config, attempt, run=check.run_in_own_group, today=sources.lookup_date)` checks the exact unsigned card file bytes (its clean look-up date already filled, so `retraction_checked_on` must be a real date) once against `bundle` (a `SourceBundle`) and returns the Task 7 `CheckResult`. `config` is the `[check]` table and `attempt` is 1 or 2. `run` is a `subprocess.run`-compatible callable that tests replace with fakes. `CheckResult.to_dict()` gives the JSON object for the approval sidecar. A card or attempt that cannot be checked raises `CheckRequestError`; every other failure (no cap, unsupported CLI, staging, timeout, nonzero exit, `is_error`, a report whose `subtype` is not `success`, a missing or ambiguous runtime model, a malformed or incomplete verdict, a reason or source location longer than 500 characters) returns a result that has not passed. A reason or source location that is too long is refused, never cut. `final_checklist(card, check_result, others)` returns findings 1 to 25 for the sidecar, from the passing independent findings plus the script and mechanical findings for 5, 6, 14, 15, 16, 24 and 25, and refuses any missing, repeated or non-pass row; the Primer N/A sets are 19, 20 and 23 for the independent check and 15, 19, 20 and 23 for the final list. It also refuses (`CheckResultMismatch`, a kind of `FindingsRefused`) a check result whose `card_id`, `rev` or `card_digest` is not the card's own, so a result cannot be applied to another card or another revision of this one.

`[check]` in `config.toml`: `backend = "claude-api-run"`, `model` (the requested model), `cap` (a positive finite USD amount of at most 1000 that the wrapper also reads as above zero, so `1e-400` is refused; empty or absent refuses before launch), `tool_path` and `claude_path` (a command name or an absolute path), and `timeout_s`. The wrapper is run as

```sh
claude-api-run run --name check-<id>-<n> --brief F --cap <cap> --model <configured-model> --cwd <empty dir> \
    --permission-mode plan --report R -- --tools "" --strict-mcp-config --mcp-config '{"mcpServers":{}}' --no-session-persistence
```

with the brief `F`, the report `R.json` and `R.md`, the empty working directory, the temporary directory and Claude's own state directory (`CLAUDE_CONFIG_DIR`) in separate places under the one private tmpfs root of `draft.volatile_staging()`. Before each launch the workshop runs `claude --help` (the binary named by `claude_path`, which it also passes to the wrapper as `CLAUDE_BIN`) and refuses to launch unless the output lists `--tools`, `--strict-mcp-config`, `--mcp-config` and `--no-session-persistence`. The flags themselves come from the plan; confirm them against the installed CLI before live use.

Key safety: the wrapper alone loads its key file and passes the key to its Claude child. The workshop never reads that key. The children get only `PATH`, `HOME`, `USER`, `LOGNAME`, the locale variables, the wrapper's own `CLAUDE_API_KEY_FILE`, `CLAUDE_API_LEDGER` and `CLAUDE_API_MONTHLY_USD` settings, `CLAUDE_BIN`, and `TMPDIR`, `TMP`, `TEMP` and `CLAUDE_CONFIG_DIR` set to places under the staging root. Claude's state and transcripts therefore stay in the volatile root, and the owner's own user-level Claude settings, hooks and `CLAUDE.md` do not apply to the check; `--no-session-persistence` stays on as well. No text goes in argv. The report, the model's answer and the wrapper's stdout and stderr stay in memory or under the staging root, which is removed on success, failure and timeout. The shared `draft.contains_secret` and `draft.unsafe_response` scans reject answers and diagnostics with known or credential-shaped secrets, including mixed JSON-escaped and URL-encoded forms, before persistence. A result carries only values built from numbers and fixed words, the runtime model name and the validated findings. Outside staging the optional Packsmith ledger stores only reservation IDs and amounts. The wrapper keeps its own billing ledger.

The result's `model` is the one entry of the report's `modelUsage`, never the launcher's requested alias; no entry or several entries fail closed. The charge is the report's `total_cost_usd` when it is a non-negative number (a negative zero is recorded as zero, never as `-0`); a missing or invalid value is unknown (`None`, not zero) and does not by itself fail a check whose findings stand, and the cap the wrapper reserves when it cannot read the child's output is never taken for a charge. The wrapper's monthly ledger stays the wrapper's job. A nonzero exit without a report file is a workshop fault: the Packsmith hold is released when the wrapper refused to start (exit 2, or exit 1 with an `error:` line) and kept after any other crash, which may have followed a paid run. If the Packsmith ledger cannot be settled after a run, the verdict is kept, a warning is logged and the full cap stays held. The wrapper starts in its own process group; a timeout (or an interrupt or SIGTERM) kills the whole group, the wrapper and the Claude process under it, before the staging root is removed. A process that leaves the group by starting its own session is out of reach of that kill, and the cap bounds what it could cost.

Sentence coverage: the model numbers the sentences of `known`, `found` and `matters` itself. Python requires each field to be numbered 1 to n once each, and each row to be `supported`, or `partly` with the limits kept. It does not count sentences: the only counter is the game's `af_cards::text::sentences` (one sentence rule), so `packsmith build` is what refuses a sidecar that omits a trailing sentence.

**`retraction.py`.** `retraction(candidate, fetch, today)` returns the Task 7 `RetractionResult` (`.to_dict()` for the sidecar). `fetch(url)` returns the body or raises; passing `SourceClient.get` gives the harvest's pacing and retries. For an arXiv record it reads the harvested `withdrawn` flag; with a DOI it asks Crossref twice (`works/<doi>` for `updated-by`, and `works?filter=updates:<doi>` for the reverse view) and requires the two to agree after normalizing each notice to `<type>:<doi>`. Any notice (correction, expression of concern, retraction, withdrawal or any other type), a disagreement, a failed or malformed reply or an incomplete notice list is not clean. `.unanswered` is true when Crossref gave no usable answer (transport failure after the retries, malformed reply, wrong work, incomplete list) and no notice was seen: that says nothing about the card. A valid notice in a list that is partly malformed or incomplete was seen, so it still rejects the card. Both Crossref views are requested even when one of them fails, except that a Crossref that stays busy stops the run at once (section 10). `date` is set only for a clean, evidenced look-up, and `today` must be a real `YYYY-MM-DD` date. A record with neither an arXiv source nor a DOI has nothing to look up and is not clean. A Primer goes through `item_retraction(candidate, fetch, today)` instead: it asks the work's own Wikidata item for a listed correction or retraction, and Crossref as well when the item has a DOI (section 14). A DOI that Crossref does not hold (HTTP 404 or 410 for the work while the reverse view answers, as for another registration agency) is an answer: the look-up is not clean, and there is no arXiv-only pass.

### 13. Curate the six tier-2 cards

```sh
python3 curate.py --candidates candidates/pla.tsv --field PLA --tags weather,climate,giant-planets --keep-per-tag 2 --game "$GAME"
python3 measures.py checks reports/checks.tsv
```

Add `--config "$profile"` for a live run. Without `--game`, the game checkout is `PACKSMITH_GAME`, else the sibling `../aetherfall`. `packsmith check` runs inside it, so its `rust-toolchain.toml` applies. `--root` (default `.`) is the workshop folder.

Curation uses the existing first attempt and never drafts one. A source fault discards the card with no rewrite. So does a retraction look-up that found something: a notice (correction, concern, retraction, withdrawal or any other), a disagreement between the two Crossref views, an unusable record or a DOI that Crossref does not hold. A look-up that Crossref did not answer, after the retries, stops the run instead (owner, 2026-12-15): the card is not approved, discarded, rewritten or logged, and the next run looks it up again. A failed drafting service and an independent check that timed out stop the run in the same way (owner, 2026-12-15). An empty or unusable answer, a mechanical finding or a failed independent check gets one rewrite, which is told the findings, and one re-check. The mechanical step also renders the card again from its recorded answer and harvested record, and refuses a card that differs, so a draft cannot be repaired by hand.

Passing cards wait unsigned in `cards-src/<FIELD>/pending/`, with their evidence, until one combination fills every place of the field's full pack; a partial round signs nothing and archives no passing card (owner, 2026-12-15). The full pack belongs to the field, not to the command (`FULL_PACKS` in `selection.py`): for `PLA`, two tier-2 cards for each of `weather`, `climate` and `giant-planets`, six in all. `--tags` only narrows which cards are judged. Passing cards of the other tags still count, but only the command above, with exactly the pack's tags and `--keep-per-tag`, signs or archives a passing card. Any other request keeps every pass pending. The cards are chosen by primary tag, in shortlist rank order: the combination that fills the most places with at most two Methods that discount the field's bench-days, at most one `Headroom` for every four People uses and at most one per-Mending effect for every four Planet uses. The chosen cards are signed together: every approval is made and verified before the first one is written. Signing sets only `reviewed_by` and `reviewed_on`, writes `<file>.approval.json`, marks the notes `state: approved` and moves the card to `cards-src/<FIELD>/`. The passing cards left over then go to `rejected/` as `surplus`. Only `PLA` has a full pack and limits so far (`FULL_PACKS` and `FIELD_LIMITS` in `selection.py`).

It prints `curate: N approved, M short` and exits 0 when the pack is signed, 1 when a tag is short or a passing card is still pending, and 2 when the run had to stop. Both numbers are for the full pack, whatever `--tags` says: `approved` counts the signed cards, never a passing card that is still pending, and `short` counts the places no passing card can fill yet. So five passing cards of six give `curate: 0 approved, 1 short`, and standard error names each short tag and the number of cards kept pending. If a narrower command completes the six, it prints `curate: 0 approved, 0 short`, exits 1 and names the options that sign them. Until nothing is short, the per-approved-card figures of `measures.py checks` divide by pending passes, not by signed cards.

**Start a live run with one card.** A check that fails with a wrapper report, such as one with a revoked key, could otherwise cost several cards their rewrite (see `todo-issues.md`).

1. After the shortlist and `sources.py`, draft one shortlisted card only: `python3 draft.py --config "$profile" --candidates candidates/pla.tsv "$ID"`.
2. Run the `curate.py` command above unchanged, with `--config "$profile"`. It names the other shortlisted cards as not drafted yet and checks this one.
3. A pass gives `curate: 0 approved, 5 short` and exit 1. The card waits in `cards-src/PLA/pending/` and nothing is signed. Read its verdict and cost in `<file>.evidence.json` and `reports/checks.tsv` before you go on.

**Fill the pack in later rounds.** Draft the other shortlisted cards (the step 11 command skips the drafted one) and run the same `curate.py` command. If a tag is short, run another shortlist, source and draft round with the shortlist's `--tags` set to the short tags only, then run `curate.py` again with all the tags: the cards in `pending/` are considered with the new ones, without another check. When all six places can be filled, that run signs the six together.

**Set aside a card that Crossref never answers.** Cards are judged in rank order, so a look-up that fails on every run (for example for an odd DOI) also blocks the cards below it. So does a check that times out, or a draft that fails or times out, on every run: after a timeout, first raise `[check].timeout_s` or `[draft].codex_timeout_s`. After several runs have stopped at the same card, set it aside by hand. This is not a verdict on the card:

1. In `candidates/pla.tsv`, empty the card's `shortlist` value, the second column from the end, and keep the tabs. `curate.py` then passes over the card, and `shortlist.py` does not pick it again because it has a draft attempt.
2. Move its files out of the folder that `packsmith build` reads: `mv cards-src/PLA/<file>.* cards-src/PLA/rejected/`, where `<file>` is the card id with `_` for `:` and `/`.
3. Add a line to its notes in `rejected/` with the date and the error, then run `curate.py` again. If its tag is now short, fill it with another round.

To take the card up again, restore the `shortlist` value; the next run moves its files back and takes up where it stopped.

Each card keeps its look-up and reviews in `<file>.evidence.json`, so a rerun repeats no check and adds no row to `reports/checks.tsv`. A run stops, and charges no card for it, when the check could not start (no cap, an exhausted budget, a missing tool, or a wrapper that failed without a report, such as a bad key file or a reached monthly limit) or timed out, the drafting service failed during the first draft or the rewrite (`service_failed`, explained at the end of this section), Crossref gave no usable answer, the recorded rewrite has no model run (`draft_runs` is 0), the first attempt was interrupted before its source was read, `packsmith check` gave no verdict, or a signed card no longer matches its approval. After a check or look-up fault nothing has to be removed: fix the cause and run the same command again. Every timed-out check keeps its full cap held in the Packsmith ledger, because it may have been paid for, so raise `[check].timeout_s` before you run again: at a $5 cap, three timeouts use up a $15 budget. `reports/checks.tsv` leaves these checks out, and so does the cost that `measures.py checks` prints. Add `--ledger` with the profile's `[check].ledger` path to see how many checks in the whole ledger have no settled charge and how much they hold. For the draft cases the message names the attempt files to remove first. Then draft a first attempt again with `draft.py`, and leave a rewrite to the next `curate.py` run. An outage during `draft.py` can fail several first drafts; `grep -l '"service_failed": true' drafts/*.attempt.json` lists them all. A rewrite without a model run can also have left `<file>.ron.2.bak`: if that backup is there, it is the first draft, so delete `<file>.ron` and rename the backup to it. A check refused before launch over a secret or an unreadable prompt does count against the card, and is logged with `check_called` `no` and cost `0`. So does a check that failed with a wrapper report, such as a revoked key or an account without credit (see `todo-issues.md`).

`curate.py` holds only what is special to the six tier-2 cards, and the command. The parts every curation command shares are in helpers that print nothing, and no script imports them from a command:

- `one_rewrite.py`: the one-rewrite rule and each attempt's `checks.tsv` row;
- `curation_run.py`: judging a card from its recorded draft, holding it in `pending/`, signing a set together, and the lock against a second run;
- `workshop_services.py`: the live drafter, checkers and look-up, the `packsmith check` adapter and the common options;
- `approval.py`: stamping the look-up date, signing, the approval sidecar and `approval_matches`;
- `selection.py`: card profiles, each field's full pack and ratios, and `choose`;
- `curation_files.py`: card folders, notes, `checks.tsv` and the evidence file.

`draft.py` records every attempt. Its `service_failed` is true when the drafting service, not the answer, failed: a nonzero Codex exit (an exhausted quota or a lost login), an HTTP error, a timeout, a broken connection, or no Codex or private staging. A `CardForm` holds what differs between kinds of cards: the prompt, the source, the answer's shape and the card text.

### 14. Draft and check the five Primers

```sh
python3 primers.py --game "$GAME"
cargo run --quiet --message-format=short --manifest-path "$GAME/Cargo.toml" -p af_packsmith -- check cards-src --data "$GAME/data"
```

Add `--config "$profile"` for a live run. `--game` and `--root` work as in section 13. `--candidates` (default `candidates/primers.tsv`) is the table of works taken up so far, which the run writes itself. `--sources` (default `tables/primer_sources.json`) holds the recorded public-domain sources.

A Primer is a tier-1 card about a real classic that stands beside a Founding card. It has no uses, bridge, common use, DOI or abstract. The full set is the five topics in `TOPICS` (`primer_work.py`), each with its Founding card, its fixed tag and its search words.

**Choosing a work.** For each topic without a passing Primer, the run searches Wikidata and reads the items it finds by script. It leaves out a work that lists a correction or retraction, that lacks a title, author, year or venue (for a book without a "published in" statement the venue is its publisher), or that its record does not show to be in the public domain by age: published more than 95 years ago, and every author dead for more than 70. It also leaves out, for now, a work whose evidence is too thin (see below). The drafting model is told of each work left whether it has verified text or Wikidata facts only, chooses among them and puts them in order; the run drafts the first. The model returns ids only; every fact on a card comes from the item.

**Evidence.** `primer_bundle(work, fetch)` builds the one `SourceBundle` that the drafter and the independent checker both see. It is saved as `source-bundles/<digest>.json`.

- `public-domain`: the text of a verified scan or transcription, with its recorded basis and date. It may be sent to the drafting service only when `[draft].openai_data_use = "licensed-material"` is set; without it the run stops.
- `facts-only`: the credited Wikidata facts (CC0) that say what the work is about, uses or explains. At least four facts about different described subjects are needed, one for each sentence a card must have.

A work with neither is not offered to the model and nothing is recorded about it, so it is not a discard. The run names it on standard error as left out for now. Verify and record a text for it, and the next run offers it.

To record a verified text, add its item to `tables/primer_sources.json`:

```json
{"Q…": {"work": "title and edition", "page_url": "https://…", "text_url": "https://…", "licence": "PD-old",
        "basis": "why it is in the public domain", "verified_on": "YYYY-MM-DD", "text_sha256": "…"}}
```

`text_sha256` is the digest of the exact bytes at `text_url`, which must be UTF-8 text; other text stops the run and names the item. Set `licence`, `basis`, `verified_on` and `text_sha256` to `null` for a scan that is known but not verified: its text is then never requested. A half-filled record stops the run. If the server says that the text is gone (HTTP 404 or 410), the work counts as one without a verified text: it is left out for now, or falls back to its Wikidata facts if they are enough. The run names such a work and the reason on standard error, because its text may only need a new address. Any other reply than the verified bytes (a timeout, a server error, a redirect, a maintenance page) stops the run, names the work and discards nothing. If the text has moved or changed for good, verify and record it again, or set its four verification fields to `null`.

**Checking.** A Primer goes through the same retraction look-up, mechanical step, independent check and single rewrite as the cards of section 13. The mechanical step also refuses a number, in digits or words, that is not in the evidence, a quote that is not there as at least three whole words, a sentence without an evidence row, and any mention of the Founding card or the world of the game. In the approval, only findings 15, 19, 20 and 23 are not applicable.

**Signing.** Nothing is signed until all five topics have a passing Primer (owner, 2026-12-15). Passing Primers wait in `cards-src/PLA/pending/`, and the run that fills the last topic signs the five together. It prints `primers: N approved, M short` and exits 0 when all five are signed, 1 when a topic is short and 2 when the run had to stop. `approved` counts signed cards only, so four passing Primers give `primers: 0 approved, 1 short`, and standard error names the short topic.

A run takes up at most one new work per topic. If that work is discarded, run the command again: it offers the model the works not yet tried. If no work is left, verify a public-domain text for one, or add search words for the topic.

**When a run stops.** An outage of Wikidata, Crossref or a text's server stops the run and discards nothing, like the other service faults of section 13. So does a drafting service that fails during a draft or a rewrite (an exhausted Codex quota, a lost login, a timeout) and an independent check that times out. Run the same command again. If a message names files in `drafts/` to remove, remove them first; the run then drafts the same work again. To set aside a Primer whose look-up is never answered, whose check times out or whose draft fails or times out every time, remove its row from `candidates/primers.tsv` and move its files from `cards-src/PLA/` to `cards-src/PLA/rejected/`. Its draft attempt stays on record, so it is not offered again.

Three more helpers belong to the Primers: `wikidata.py` reads items and searches, `primer_work.py` holds the topics, works and evidence, and `primer_card.py` the answer's shape, the fact guard and the card text.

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
