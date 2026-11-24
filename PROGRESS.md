# PROGRESS (continue from here if limit runs out)
- [x] Part 0 audit (see below)
- [x] Part 1 Leads cleanup: 1 hide Inbox leads + "In Inbox (N)" tab; 2 shortlist/reject/status filter/Shortlisted page removed; 3 stale first message regenerated before chat start (never hand-edited)
- [x] Part 2 Language: 4 EN/ZH switch + one translation layer DONE (src/lib/i18n.tsx, i18n-zh.ts); pages wrapped so far: Leads, Inbox, Dashboard, sidebar/header, Sync All, lead sheet. Remaining pages to wrap: see "Not done". 5 AI message language (EN/ZH, else English) DONE
- [x] Part 3: 6 Chat script removed from Inbox; 7 full script in "What to talk about" (first message + replies) + hard safety rules in code (agent/safety.py)
- [x] Part 4: 8 Inbox 3-pane full-height; 9 optimistic send, typing indicator, light polling (/chat/threads?recent=), paged older messages (/chat/messages)
- [x] Part 5: 10 Sync All (agent /sync-all, UI button + progress + Stop); 11 priority browser queue (chat first), scrape yields between posts, job queue
- [x] Part 6: Dashboard (agent /dashboard/stats), cards, funnel, today, recent activity with links, per-account table
- [x] Finish: 17 full test run + build + end-to-end smoke test (fake Facebook) done; 18 report given

## Decisions (ambiguities I resolved)
- Leads with old status "rejected"/"completed" stay in the database but are hidden from Leads and never started (no UI to change status any more).
- Legacy opening messages (saved before prompt versions existed) are rewritten only when they were a plain template or asked the person for advice (cannot tell old hand edits apart otherwise).
- Sync All = scrape new posts (20 per source) of every joined source, one by one. Existing posts are not re-synced.
- Collect (find new groups) jobs do not yield to chat mid-run (only scrape/sync yield between posts); chat waits for a collect run to finish.
- Dashboard numbers: sources/posts/people/analysis/chat from the agent database; Leads from the app store (they live in the browser). Needs the agent running.

## Part 0 audit - what I found and fixed
- BUG FIXED: analysis_engine had a leftover stub `feedback_vectors -> ([], [])` that silently switched off the effect of Good / Not-a-lead on ranking. Removed; regression test added. (Not-a-lead people were already excluded; judge examples stay OFF because the gold-set measurement said they lowered recall.)
- Nothing enters Leads automatically: verified, and a guard test (`no-auto-leads.test.ts`) fails if another file ever calls saveLeads.
- PC must not hang: one local-AI request at a time (chat first) now also covers AI Analysis judging + embeddings (`local_llm.background_slot`); Ollama already runs at below-normal priority with one core free; all LLM work is off the request threads.
- Speed: the judge already caches by person fingerprint, puts the shared prompt first (prompt cache), uses 160 output tokens and ranks by embeddings. I did NOT change judge prompts/models without a gold-set measurement (needs a long Ollama run).

## Not done / needs owner
- Visual check of the new Inbox / Dashboard in a real browser (I could only test logic + build + HTTP, not look at it). Please look at it once.
- Real Facebook / Messenger / Ollama were not used in my smoke test (a fake Facebook was used); the real flow is for the owner's test.
- Collect (finding new groups) does not yield to chat in the middle of a run; Scrape / Sync / Sync All do.
- Some composed texts (template strings with several values, texts that come from the AI or from the agent's error messages, lead reasons) stay English in Chinese mode.
- Judge examples (Good / Not-a-lead examples inside the judge prompt) are still OFF (gold-set measurement). Owner decision whether to re-measure.
- The running agent (port 8001) is the OLD code until it is restarted with start.bat.
