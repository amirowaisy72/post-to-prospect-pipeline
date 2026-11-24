# PROGRESS (continue from here if limit runs out)
- [~] Part 0 audit (see notes below; finishing at the end)
- [x] Part 1 Leads cleanup: 1 hide Inbox leads + "In Inbox (N)" tab; 2 shortlist/reject/status filter/Shortlisted page removed; 3 stale first message regenerated before chat start (never hand-edited)
- [~] Part 2 Language: 4 EN/ZH switch + one translation layer DONE (src/lib/i18n.tsx, i18n-zh.ts); pages wrapped so far: Leads, Inbox, Dashboard, sidebar/header, Sync All, lead sheet. Remaining pages to wrap: see "Not done". 5 AI message language (EN/ZH, else English) DONE
- [x] Part 3: 6 Chat script removed from Inbox; 7 full script in "What to talk about" (first message + replies) + hard safety rules in code (agent/safety.py)
- [x] Part 4: 8 Inbox 3-pane full-height; 9 optimistic send, typing indicator, light polling (/chat/threads?recent=), paged older messages (/chat/messages)
- [x] Part 5: 10 Sync All (agent /sync-all, UI button + progress + Stop); 11 priority browser queue (chat first), scrape yields between posts, job queue
- [x] Part 6: Dashboard (agent /dashboard/stats), cards, funnel, today, recent activity with links, per-account table
- [ ] Finish: 17 full test run + build + smoke test, 18 report

## Decisions (ambiguities I resolved)
- Leads with old status "rejected"/"completed" stay in the database but are hidden from Leads and never started (no UI to change status any more).
- Legacy opening messages (saved before prompt versions existed) are rewritten only when they were a plain template or asked the person for advice (cannot tell old hand edits apart otherwise).
- Sync All = scrape new posts (20 per source) of every joined source, one by one. Existing posts are not re-synced.
- Collect (find new groups) jobs do not yield to chat mid-run (only scrape/sync yield between posts); chat waits for a collect run to finish.
- Dashboard numbers: sources/posts/people/analysis/chat from the agent database; Leads from the app store (they live in the browser). Needs the agent running.

## Not done / needs owner
(see end of file, updated at the end)
