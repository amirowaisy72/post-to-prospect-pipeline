# LeadHunter - notes for Claude (read this first)

## Who/how
- Owner: Amir (Pakistan). Writes Roman Urdu. Will hand the tool to a team later.
- **Replies to the owner: SHORT, simple Roman Urdu. ONE step per message.** Never dump many steps.
- **Do the work yourself**: edit files, run commands/tests in the terminal, then report briefly. The owner does NOT copy-paste or replace files by hand. Commit to local git when a step is done; do not push unless asked.
- UI text in the app is ENGLISH only (commit 45eab21). Chat with the owner stays Roman Urdu.
- Facebook-account safety matters: no risky automation; analysis must not touch Facebook/browser.
- Project rules also live in AGENTS.md (do not hand-edit generated files like src/routeTree.gen.ts; do not rewrite pushed history).

## What the app is
Frontend: React/TanStack Start (`src/`, bun, `bun run dev`, :8080, vitest). Data layer = `src/lib/store.tsx` (browser storage), rules in `src/lib/leadhunter-service.ts`.
Agent: Python FastAPI (`agent/`, :8001, SQLite `agent/leadhunter.db`, Playwright single browser thread). `start.bat` launches both. Extension (`extension/`) collects Facebook posts. Installer in `installer/`.
AI Analysis = pick scraped groups/pages + free-text query -> AI finds people (post authors AND commenters, one lead per person). Code: `agent/analysis_engine.py`, `agent/analysis_api.py`, `src/routes/analysis.tsx`, `src/routes/analysis/$runId.tsx`, `src/components/analysis-bits.tsx`, `src/lib/analysis-client.ts`.

## Owner's goals (priority order)
1. **QUALITY leads only.** Nothing may go to Leads automatically. Results are candidates; the owner adds them himself (auto-add was removed in the last step; keep it that way).
2. **SPEED at scale.** Daily new data keeps growing (target: hundreds of thousands to millions of people). One query on 300 people took ~1 hour with llama3.1:8b. Query time must NOT grow with data size.
3. **PC must not hang** while AI runs.
4. The system must learn from his training/feedback and follow it. Works for ANY kind of people (not only YouTube).

## His PC (measured)
Windows, 15.9 GB RAM, CPU only (GPU ~1 GB, unusable), everything must run LOCAL (Ollama; no cloud/Gemini for heavy work).
Ollama models installed: qwen2.5:1.5b, qwen2.5:3b, llama3.1:8b, nomic-embed-text.
Measured (`agent/bench.py`): per-person judge 1.5b=3.6s, 3b=5.9s, 8b=14.5s (short prompt); nomic-embed-text via Ollama = 14.5 texts/s (too slow to embed millions). With the real judge prompt: 1.5b ~11s, 3b ~22s, 8b ~56s per person.

## Evidence / tools in agent/
- `gold_export.py` -> makes `gold_label.html` (50 real people, owner labels Good/Not a lead) -> `gold_labels.json` (46 labeled: 6 good, 40 not).
- `gold_eval.py [models...]` runs the REAL `analysis_engine._judge` on those labels, prints recall/precision, caches in gold_eval_cache.json (keyed by model|PROMPT_VERSION). Query used: "People who need help or guidance with YouTube (growing, monetizing, automating)".
- Results with judge v4 (compact who/fit prompt): qwen2.5:3b recall 33% (2/6), precision 67%; qwen2.5:1.5b recall 17%, precision 25%. Old strict "wants_to_buy" judge: recall 0%.
- KEY OBSERVATION: many true leads got `who=seeker fit=strong score=90` yet `match=False`. Suspected cause: the `quote_verified` rule in `_judge` (small models do not copy the quote exactly). Fix this first (e.g. fuzzy-verify the quote or fall back to the person's real text instead of rejecting).

## Plan agreed with the owner
- Phase 0 (done): auto-add to Leads removed.
- Phase 1 (in progress): fix judge recall (quote check), reach good precision/recall on the gold set; make it faster (small ctx, short output, 1.5b for screening, 3b only for finalists, one request at a time, low CPU priority / fewer threads so the PC does not hang).
- Phase 2: scalability. Index once at ingest, not per query: SQLite FTS5 recall (keywords incl. Roman Urdu variants made once per query by the LLM) -> a few thousand candidates -> embeddings only for those, cached forever (nomic-embed-text) -> rerank -> small LLM only on top ~100, stop as soon as the daily quantity is reached. Daily workflow: saved query + incremental scoring of only NEW people; owner opens "today's candidates".
- Phase 3: learn from feedback: shortlist/reject decisions + training answers become examples/rules per query; measure every change with the gold set (never guess quality).
- Always measure before/after on the gold set and report numbers. Add tests (agent/tests, pytest) for logic changes.

## BitBrowser backend (optional, added 7 Dec 2026, branch `feature/bitbrowser`)
- The agent can drive Facebook accounts from BitBrowser profiles instead of its own Chromium: `agent/bitbrowser.py` (Local API client, stdlib only) + backend switch in `agent/browser.py` + `GET/POST /agent/bitbrowser`.
- Config lives in the agent settings: `browser.backend` (`chromium` default / `bitbrowser`), `bitbrowser.apiUrl` (default `http://127.0.0.1:54345`), `bitbrowser.profiles` (account -> BitBrowser profile id). No BitBrowser/Facebook credential is ever stored; sign-in is still by hand in the BitBrowser window.
- Only ONE BitBrowser profile is open at a time (PC RAM 15.9 GB) — work for another account closes the current profile first. An unmapped account fails plainly, never silently falls back to Chromium. Safety caps, review gates and judge logic are untouched.
- NOT yet checked end-to-end on a real PC with BitBrowser (unit tests only, `agent/tests/test_bitbrowser.py`) — that check is still to do before relying on it. Do not push the branch until the owner says so.

## Practical notes
- Run Python tests: `cd agent && python -m pytest tests -q`.
- Ollama runs on CPU: long evals (20+ min) are OK to run, but tell the owner the PC may be slow meanwhile.
- Bump `PROMPT_VERSION` in analysis_engine.py whenever prompts change (old verdicts are then re-checked).
