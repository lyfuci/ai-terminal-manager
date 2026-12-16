# AGENTS.md — for any agent working in this repo (Claude Code / Codex / Pi / humans)

One line: **atm is a tmux session manager for AI CLIs** — it merges Claude Code / Codex / Pi / Gemini / opencode / Antigravity (`agy`) / Grok Build / MiniMax Code (`mcode`) / Kimi Code / Oh My Pi (`omp`) / Copilot CLI / CodeBuddy history into one
list and drops a session into a chosen pane, plus a persistent sidebar to swap between running panes. No GUI, no layout
sync, no tmux private protocol. Positioning and trade-offs: `README.md`.

## Layout

```
src/atm/            product code (src layout, zero runtime deps, Python >= 3.11)
  harnesses.py      centralized built-in AI CLI registry (HarnessSpec + derived views, lazy adapter loading; MUST NOT import tmux.py)
  sources/          one adapter per CLI: discover() -> Iterator[FileRef], parse(ref) -> SessionEntry | None
                    opencode, agy, and mcode use SQLite: they synthesise `<db>#<session_id>` FileRefs, connections are mode=ro
  index.py          aggregation + cache; MUST NOT import tmux.py (keeps the door open for other backends)
  cleanup.py        explicit opt-in archiving / deletion of file-backed sessions (`atm cleanup` for one-shot batches, `atm delete`/`rm` and TUI `^D` for user-selected sessions); MUST NOT import tmux.py
  titles.py         live AI pane title resolver (/proc + session metadata); MUST NOT import tmux.py
  dispatch.py       resume command construction + cgroup memory gate (auto-sized) + dispatch into a pane;
                    also reads back cgroup pressure so `atm doctor` can say a session is being throttled
  toolchain.py      live-load adaptive build toolchain env optimizer (`atm env` + launch/dispatch injection; MUST NOT import tmux.py)
  sys_tune.py       explicit opt-in system anti-thrash setup (`atm sys-tune`: adaptive zram0 + earlyoom + sysctl + rollback; MUST NOT import tmux.py)
  restore.py        resurrect save file -> restore plan; the boot-restore gate (never overwrites a busy pane)
  tmux.py           every tmux interaction; public CLI only
  install.py / persist.py / guard.py   ~/.tmux.conf key block / resurrect+continuum block / aggregate slice
                    persist.py also owns a SEPARATE boot-restore hook block, deliberately independent of the
                    plugin block, because that block is skipped when the user manages tpm and restore.on-boot must
                    still take effect there
  tmuxopts.py       ~/.tmux.conf common-options block (atm config tmux.*)
  conflicts.py      finds lines OUTSIDE atm's blocks that set the same options; atm reports, never edits them
  config.py         ~/.config/atm/config.toml: every tunable VALUE (memory.*, keys.*, tmux.*, restore.*, harness.*); `atm <builtin|custom>`
  sync.py           after a config save: rewrite the affected block / unit and apply live. install = ACTIONS only
tests/              pytest; tmp_path fixtures ONLY — never read real session data
docs/usage*.md      usage (en/cn/ja); docs/reference.md (Chinese) full options, measured numbers, JSONL formats
research/           research log and experiments, not packaged; README*.md = why it's built this way / pitfalls
```

## Commands

```bash
uv run --frozen pytest                 # full suite (--frozen is mandatory: bare `uv run` rewrites index URLs in uv.lock)
uv run --frozen ruff check .           # lint (research/ is excluded)
uv run --frozen ruff format --check .
uv run --frozen atm doctor             # data sources / tmux / persistence / memory gate in one pass
atm update --check                     # how the installed atm was installed + whether PyPI has a newer release
atm -vv <cmd> / ATM_DEBUG=1 <cmd>      # per-file / per-tmux-command debug on stderr; ATM_DEBUG also shows tracebacks
uv build                               # wheel + sdist; sdist excludes research/ (only-include)
```

## Hard rules (violations get sent back)

1. **Session data is read-only during indexing and browsing.** `~/.claude/projects/`, `~/.codex/`, `~/.pi/agent/sessions/`, `~/.gemini/tmp/`,
   `~/.gemini/antigravity-cli/`, `~/.local/share/opencode/opencode.db`, `~/.grok/`, `~/.minimax/`, `~/.kimi-code/`,
   `~/.omp/`, `~/.copilot/session-state/`, `~/.codebuddy/projects/` belong to the CLIs.
   `index`, `list`, `doctor`, and `restore` are strictly read-only; browsing in `pick` and `sidebar` is also read-only.
   The only opt-in mutating paths are:
   - `atm cleanup` (preview/dry-run by default; requires `--archive` or `--delete` + confirmation/`--yes`), which may only archive or delete **file-backed one-shot/demoted** sessions — never regular interactive sessions and never manually named sessions.
   - Manual deletion/archiving via `atm delete` / `atm rm <id...>` (interactive confirmation required unless `-y`) and `^D` on a history row in `pick` / `sidebar` (always two-step confirmed; sidebar `^D` never kills running panes), which may delete or archive user-selected **file-backed** sessions (including regular and named sessions).
   Neither path may ever modify shared SQLite databases (`opencode`, `agy`, `mcode`). Tests use `tmp_path` fixtures only.
2. **tmux through the public CLI only.** Never read or write `/tmp/tmux-<uid>/*` sockets; never parse anything but
   the documented control-mode (`-CC`) text protocol.
3. **tmux experiments on a real machine use `tmux -L <name> -f /dev/null` — both flags — and `kill-server` when done.**
   `-L` alone still sources the user's `~/.tmux.conf`; with `@continuum-restore on` that restores their whole saved
   layout into your test server, and the extra server silently disables their autosave. Never touch the default
   server. Details: `.claude/skills/tmux-experiment/SKILL.md`.
4. **Defensive parsing.** The reverse-engineered session formats are not published contracts. Tolerate unknown
   types / missing fields / dirty lines; one bad record must never take down the index.
5. **The index layer does not depend on tmux.** `index.py` and everything below it (model / harnesses / sources / cache / jsonl)
   never import `tmux.py`.
6. **Never upload session data.** atm is a local tool.
7. **Performance claims need measurements.** Numbers come from `research/experiments/`; impressions are labelled as such.
8. **Zero runtime dependencies.** stdlib first; a new dependency needs a reason (atm cold-starts inside `display-popup`).

## Conventions

- Branch from latest `main`; commit prefixes `feat:` / `fix:` / `docs:` / `test:` / `chore:`; PR body has three
  sections: motivation / summary of changes / how it was verified.
- **Docs come in three languages.** `README*.md`, `docs/usage*.md`, `research/README*.md` each exist as en / cn / ja —
  change one, change all three. `docs/reference.md` is Chinese only.
- **Version lives in three places:** `pyproject.toml`, `src/atm/__init__.py`, the root package in `uv.lock`.
  Release procedure: `.claude/skills/release/SKILL.md`.
- Session entries are the named type `SessionEntry`, never bare dicts. When discussing "remembering state", say which
  layer: L1 visual / L2 process / L3 conversation (defined in `research/README.md`).
- TDD: a failing test first for new features; a reproducing test first for bug fixes.
- Adding a new CLI session source only needs an adapter under `src/atm/sources/`, a `Source` member in `model.py`, and one `HarnessSpec` entry in `src/atm/harnesses.py` — follow `.claude/skills/add-session-source/SKILL.md`.
- **User-facing strings are Chinese in source and translated via `_()`** (`src/atm/i18n.py`). Wrap every new `print` / `help=` / error message in `_()`, add EN and JA rows to `src/atm/i18n_catalog.py` — `tests/test_i18n.py` fails on a missing translation or a placeholder mismatch. Log messages and `--json` field names are not translated.
- Anything that modifies the user's global environment (`~/.tmux.conf`, systemd units, `~/.config/atm`) must be:
  marker-delimited / backed up before writing / idempotent / uninstallable / hands off the user's own content.

## Known pitfalls (read before touching related code)

`research/README.md` → "Known pitfalls". Highlights: tmux 3.4 escapes `\x1f` to the literal `\037`; the tmux server's
PATH is a snapshot from when it started; tmux-resurrect saves the *child* process command line; an empty save file kills
a freshly started server; continuum silently skips its autosave hook when another server exists; `MemoryHigh` throttles
rather than kills (sizing it from a kill-rate study froze a session for good), and systemd reads `-` in a slice name as
cgroup path hierarchy. Every one was measured.

## Out of scope

A resident daemon / GUI (architecture forks A/B are undecided, not rejected); tmux wire protocol; uploading session
data; putting claude/codex into `@resurrect-processes` (mass simultaneous relaunch ate all memory — the 2026-08-12
incident). `atm restore` refills panes instead: serial, memory-gated, never over a busy pane; its opt-in
`restore.on-boot` hangs off resurrect's post-restore hook (its own marker block, so it works whoever owns tpm) and
stands down when the gate or free memory is missing.
