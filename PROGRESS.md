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

---

# ROUND 2 (checklist)
- [x] A1 Status follows reality: send OK but chat link missing -> **Sent** (`link_pending`), link recovered later in the background (`chat.recover_links`, run on every watch pass, looks in Inbox + Message Requests). No re-send.
- [x] A2 Before ANY retry the agent looks for the same text first (thread history, then Inbox/Requests rows) -> marks Sent instead of typing twice (`selfheal.text_already_there`, `chat._find_already_sent`). Tests in `agent/tests/test_round2_send.py`.
- [x] A3 Self-healing (`agent/selfheal.py`, queue loop in `main._start_queue_loop`): page did not load -> browser relaunch + retry (3 tries, growing delay 20/60/180 s); known popups ("Not now" etc.) closed automatically; "cannot confirm open chat" -> strict open (known thread URL -> Message button -> profile id -> Messenger search, header name verified); unknown failure stays queued and retries later. Max 4 tries then Failed (with a manual "Send to Messenger now").
- [x] A4 Facebook message-request limit: detected after sending -> new chats pause (24 h or until it clears), banner "New chats paused until ...", queued items resume by themselves. New-chat cap per day in Configurations > Outreach limits (default 12). No bypass: there is no "resume now" button on purpose.
- [x] A5 Help card is now a compact banner, only for PIN / login / checkpoint. The agent notices by itself that you fixed it (`main._help_watcher_loop`, every 20 s) and carries on with the very message. "Check now" is optional. Everything else (stuck popups, unknown chat) is automatic.
- [x] A6 Moving a lead to the Inbox sends nothing.
- [x] B7 Top "Sync All" removed; each source row has its own **Sync All** (= sync job of that source, any status). Chat jobs still go first (Round 1 priority queue). The old `/sync-all` endpoints stay in the agent but are not used by the UI.
- [x] B8 Join / Follow button on not-joined rows (job kind `join`, `agent/join_flow.py`). Statuses: Not joined, Request sent (re-checked every ~6 h, flips to Joined), Joined, Following, "Join questions need your answer" (you type the answers; the agent never invents them). Daily join cap (default 5).
- [x] B9 Sources table fits the card: Type / Members / Last scraped / AI check hide on narrower screens, Actions column is sticky and always visible.
- [x] C10 Chats are created as **Not started** with two buttons: "Send first message" and "Let them message first" (Inbox row + header, bulk in Inbox list and in the Leads "Select All To Initiate Chat" dialog). First message is regenerated with the current prompt right before sending unless hand-edited.
- [x] C11 Comment flow (`agent/comment_flow.py`): local AI drafts 1-2 short lines (small real answer + invite to Inbox), no links/money, never the same wording twice, Round-1 safety rules; **Review mode** (default ON, Configurations) -> you approve with one click; OFF = automatic. Daily comment cap (default 15), delay 30-90 s.
- [x] C12 Comment way needs a Joined group: button disabled with a tooltip, the agent also refuses (`/comment/eligibility`, `/comment/start-batch`).
- [x] C13 Monitoring (single browser, background priority, batches of 5, every 30 min per lead): replies under the comment, reactions (best effort), Inbox + Message Requests + Spam folders (a request is opened/accepted and linked to the lead), one polite follow-up after ~24 h, "No response" after ~4 days, never a duplicate comment. "They messaged first" -> normal Messenger chat, the AI continues.
- [x] C14 Timeline lines inside the chat + Comment / Messenger badge.
- [x] C15 Once started, the other option is gone.
- [x] D16 Scraper stores each comment/reply id + permalink (`comments.fb_comment_id/permalink`, same for replies; JS extractor reads `?comment_id=` / `reply_comment_id=` from the timestamp link). Links shown (FbLink) in the posts viewer (every comment and reply), AI Analysis cards + "Why this person?", Leads (table + detail), Inbox right panel. Old records show the post link + "Re-sync to get the exact comment link". The existing 22 posts get their ids on the next Sync All of their source.
- [x] E17 Dashboard: recent activity only 8 (API also), "View all" -> /activity (25 per page). One definition for cards and funnel (`src/lib/dashboard-funnel.ts`, agent `compute_stats`): "In Inbox" = chat started (message sent or comment posted); funnel never exceeds 100% and each stage is a subset of the one before.
- [x] E18 AI Analysis limit badge shows the typed number at once (agent writes `stopAt` into progress immediately + the page shows what you typed), and a limit can be set BEFORE the run ("Stop after how many matches?").
- [x] E19 Dark-theme scrollbars everywhere (`styles.css`).
- [x] 20 Tests: pytest + vitest + tsc + build; end-to-end smoke test with a fake Facebook: `agent/smoke/round2_server.py` + `round2_client.py` (run the server, then `python round2_client.py <SMOKE_TMP path it prints>`). All scenarios pass: sent-but-link-missing -> Sent, page load failure -> self-heal, rate-limit pause/resume, comment flow + monitoring + "they messaged first", per-source sync pausing for a chat job, join/follow/questions.

## Round 2 decisions / notes
- Not-started chats live in the app (browser storage); the agent only knows a chat after a way was chosen. Dashboard "Leads" card = leads not in Inbox; "In Inbox" = chats started. A lead moved to Inbox but still Not started is in neither card (it is in the funnel's "Added to Leads").
- The retry queue lives in agent memory (like the start queue): an agent restart forgets it; the app then shows those chats as drafts with "Send to Messenger now".
- A rate-limited new chat is retried only after the pause; comments are not affected by the message-request limit.
- Facebook DOM parts written without being able to test on real Facebook (best effort, covered by fake-Facebook tests only): `facebook.post_comment`, `read_comment_activity`, `join_source`/`check_join_state`, Spam-folder tab, `accept_message_request`, popup dismissal, comment id extraction. First real run: leave Review mode ON and watch one comment.
- Timeline lines from the agent are English (Chinese only for the app's own texts).
- Old stage-1 `stuck` help card is gone (report_stuck only logs + screenshot now).

---

# ROUND 3 (checklist) - fixes after the owner's real-Facebook test of Round 2
- [x] A1 Opening a chat = a LADDER, max 3 ways, each once, next one at once (`chat_open.plan_attempts/open_chat`): (a) direct `messages/t/<id>` built from the profile id that is already inside the stored URL (`/user/<id>/`, `profile.php?id=`) - no profile page, no reload; (b) profile "Message" button; (c) Messenger search. A chat is VERIFIED before typing: thread id == the person's id, or header name, or profile link. Roughly why Luka / Maalik failed: the old code needed the header position to match and opened the profile popup first.
- [x] A2 "This person cannot be messaged" detected (`chat_open.cannot_message`) -> ends the ladder at once, plain text, no retry.
- [x] A3 Speed: no profile page when the direct way works, no fixed 2.5 s pace inside the open; time per chat logged ("opened/verified the chat for X in N ms", "first message to X sent N ms after..."), `chat_threads.open_ms`. Human delay stays BETWEEN people only.
- [x] A4 Error texts are complete plain English (`selfheal.plain_error`); the cut-off `| seen:` tail is gone.
- [x] A5 On a problem the agent takes a screenshot (`shots.py`, `agent/data/shots`, newest 200 / 14 days) and attaches it to the chat's timeline; the app shows a small thumbnail, a click opens it large (dialog). No big card on top of the page.
- [x] A6 "!" next to the name of every chat with a problem (until resolved).
- [x] A7 Problem chat buttons: Retry, Reach via comment (disabled with the reason when the group is not Joined), Open browser and help.
- [x] A8 Open browser and help: agent opens ITS OWN window on Messenger and pauses all browser automation (`assist.py`, `browser.PAUSE_CHECK`, auto-expires after 30 min); owner opens the chat by hand and presses "I'm in the chat" -> agent reads the real thread URL, saves it for the lead (also used for replies/follow-ups), sends the message itself (never twice), goes back to the normal browser. A closed window is relaunched by the browser manager.
- [x] A9 The blocking card stays only for PIN / login / captcha / checkpoint.
- [x] A10 The send queue is saved in the database (`send_queue`), restored after a restart / power cut (`chat.restore_queue`), every restored item first looks for an earlier copy (`checkSent`). **Maalik Saad's first message is queued in the real database** (see decisions).
- [x] B11 Reading the REAL group/page status when the agent opens it: Scrap (`sourcing_engine._read_status_here`), Join, Check status. Buttons are read, not body text (`join_flow.classify_membership`).
- [x] B12 Manual status control on every source row + "Check status" button; rare low-priority re-check of "Request sent" (6 h) and "Not joined" (24 h, max 3 per round).
- [x] B13 Join stays available for Not joined and Request sent (a re-press never sends a second request: the agent reads the real status first).
- [x] B14 The comment way follows the real/manual status (Joined or Following only).
- [x] C15 Real post inspected READ-ONLY. Finding: the comment's timestamp link already holds `?comment_id=<id>` and a reply adds `&reply_comment_id=<id>`; the commenter id is in `/groups/<gid>/user/<id>/`. The Round-2 extractor was written in the wrong file (`facebook.py` JS) - Sync All uses `sourcing_engine._POST_JS`, which read no ids at all. Fixed there.
- [x] C16 Sanitized DOM fixture `agent/tests/fixtures/fb_post_comments.html` + `tests/test_round3_comment_links.py`.
- [x] C17 Existing 23 posts re-synced (read-only): **658 of 658 comments and replies (100 %) now have their exact permalink**. Safety added: a fresh read with far fewer comments never replaces the old snapshot (`sourcing_engine.too_small`, one careful retry, `carry_ids`).
- [x] C18 Commenter profile id = `/user/<id>/` in the stored author URL (used by A1).
- [x] D19 Inbox list: Not started chats at the TOP (newest first). Buttons stay in the chat panel and the bulk bar.
- [x] D20 First message mentions only the NEED, never feelings (`first_message.mentions_feelings`, new prompt, `PROMPT_VERSION = fm4`, same in `FIRST_MESSAGE_VERSION`).
- [x] D21 Contact details only in Messenger: public comments reject links, phone numbers and "WhatsApp ..." (`comment_flow.acceptable_comment`), and lines with them are stripped from the owner's script before the comment prompt (`strip_contacts`).
- [x] E22 Sourcing progress shows real counts "5 / 23 posts · 312 comments" (`jobs.posts_total/comments_done`).
- [x] E23 Chinese mode: agent timeline lines, problem texts and send-stage details are translated (`src/lib/i18n-agent.ts`, pattern table; unknown lines stay English).
- [x] 24 Tests: pytest, vitest, tsc, build; fake-Facebook smoke `agent/smoke/round3_server.py` + `round3_client.py` (28 checks).

## Round 3 decisions / notes
- Max 3 tries "in total" = the 3 ways of the ladder; after that the chat is a Problem and nothing hammers Facebook. "Page did not load" still retries up to 3 starts (browser relaunch, growing delay).
- Maalik Saad: his old text said "feeling sad ..." (a guessed feeling). It was replaced by a need-only text ("...asking which tool to use for creating AI videos...") and saved in the queue; the agent sends it ONCE on its first start (it first looks for an earlier copy). The app may still show the old text for that one message.
- `/sync-all` endpoints and other Round-2 notes unchanged. The old agent on port 8001 was not running when this round ended; start it with start.bat to load the new code.
- Not tested on real Facebook (only fake world + one read-only look at a post): the direct-thread way, Message button way, search way, "cannot be messaged" wording, group Joined/Join/Cancel-request button names, human assist window.

---

# ROUND 4 (checklist) - fixes after the owner's real test of Round 3
- [x] A1 "Sent" is decided by the send itself: Enter pressed and the text left the box -> Sent. Not visible after reload (or an error after Enter) -> "Sent (not verified yet)", re-checked read-only (every 10 min, max 6), NEVER resent by itself. `maybe-sent` never auto-retries; a manual resend asks "Check Messenger first, it may already be sent". A restart in the middle of a send does not type again (`typed` in the saved queue).
- [x] A2 Reader reads only the message pane of a real conversation (`facebook._THREAD_MESSAGES_JS`, `_accept_read`): wrong page / new-message screen / other person's header / no message rows -> reads NOTHING; UI strings and contact lists rejected (`chat_noise.py`). Fixtures `fb_thread.html`, `fb_contacts.html`.
- [x] A3 Cleanup at agent start (`chat_noise.cleanup`, idempotent) removes bogus bubbles; the app drops them too (`removedMessageIds`). Dry run on a COPY of the real database: Maalik Saad 12 contact names, Rashid Owaisy 4 UI lines, Sc Flow 1 "youtu.be"; genuine replies kept.
- [ ] A4 **NOT DONE**: the real Messenger thread was NOT inspected. The running agent holds the browser profile; stopping it was denied by the permission system and no workaround was attempted. The reader and fixtures are MODELLED on Messenger's accessibility structure, not captured from the real page.
- [x] A5 One timeline line per issue with "(tried N times)"; old repeated lines are merged.
- [x] A6 "Stop all chatting" is saved in the database: banner "Chatting is stopped" + "Resume chatting" (Inbox and Leads); survives restart; while stopped nothing starts, sends, replies or comments.
- [x] B7 Exact comment links in AI Analysis, "Why this person?", Leads, lead detail, Inbox (`comment_links.py`, `/comment/links`, app backfill). Cause: matches were made before the sync (no ids) and cached. Dry run on the copy: 56 of 64 old comment matches get the exact link; the other 8 comments are no longer in the synced data (post link stays).
- [x] C8 "Check status" is visible for every source, also Joined.
- [x] C9 / 10 Tests: pytest 349, vitest 207, tsc, build, smoke `round3_client.py` (28) and `round4_client.py` (13).

## Round 4 decisions / notes
- The old Stop press (old code) was not saved: after the restart chatting is active until Stop is pressed again.
- The reader fails closed: if real Messenger differs from the model, thread history is not read (the newest reply still arrives through the inbox row preview). Needs one real check.
- Data repairs run at the first start of the new agent (nothing was changed in the real database in this round).

---

# ROUND 5 (checklist) - finding the RIGHT people, and chatting properly
- [x] A1 A person's judged text is ONLY what they wrote. Post / parent comment are separate "CONTEXT (written by <name>, never evidence)". The quote must be a real piece of their own text; a quote that exists only in context is rejected (one retry showing only their own texts). Cards label who wrote the matched text, the parent comment and the post.
- [x] A2 Roles (seeker / helper / provider / chatter). Cheap code rules (`roles.py`) drop obvious promoters, helpers and bare replies before any AI call; the judge is asked the role too.
- [x] A3 Two questions: asking for themselves? would the query's offer solve THAT need? Match = both yes.
- [x] A4 Two stages: Analysis model, then Verification model (llama3.1:8b) re-judges candidates in batches of 5, max 40 per run, 300 s timeout, same one-at-a-time low-priority AI slot. Both must agree. Missing model -> stage 1 only, said in the UI. Configurations: Analysis / Verification / Writing model.
- [x] A5 Regression cases `gold_cases.json` (4 wrong + 2 genuine, made-up names), `gold_cases.py`, also run by `gold_eval.py`, asserted in `tests/test_round5.py`. PROMPT_VERSION v6 (training survives the bump).
- [x] A6 Audit of existing data (`audit.py`, run on the real database; backup `agent/leadhunter.db.bak-before-round5`). Flagged people: no automatic message / reply / comment, "Needs attention" filters (Leads, Inbox, analysis), "Not a lead" learned, stale first messages kept aside and never used, nothing deleted, "This is a good lead" undoes a flag. Leads that live only in the browser are sent to the agent and audited when the app is open.
- [x] B7 Intent step (`reply_brain.py`) before every reply; the last message is answered first. Not interested / misunderstanding / "we are the provider": one fixed polite goodbye (no pitch, no link), then "Done - not a fit". Link / WhatsApp only after they show interest or ask; the pitch is never repeated.
- [x] B8 Confidence gate + "Needs your review" drafts with "!" and reason; setting "Review replies before sending" (default ON).
- [x] B9 First message fm5: only their own stated need, no post text in the prompt, never a link; no stated need -> no message, lead needs attention.
- [x] B10 Tests for apology/provider, interested, unclear.
- [x] C11 Solved Problem lines dimmed "resolved"; error texts are never cut; stored cut text cleaned.
- [x] C12 / 13 Tests: pytest 391, vitest 216, tsc, build, smoke `round5_client.py` (17), `round3_client.py` (28), `round4_client.py` (13). Nothing was sent; chatting stayed stopped.

## Round 5 measurements (real local models)
- Regression cases: 6/6 with qwen2.5:3b + llama3.1:8b, 6/6 with qwen2.5:3b alone.
- Gold set (45 labeled, query "need help/guidance with YouTube", stage 1 qwen2.5:3b only): recall 1/5 = 20% (judge v4: 33%), precision 1/1 = 100% (v4: 67%), 0 bad leads accepted. 3 of the 4 missed are old "good" labels the new rules reject on purpose (Irshad = helper, "watch my video" = promoter, bare "Yes"); the 4th (Luka) is "partly", which the strong model would still get to decide.

## Round 5 audit result: 61 flagged, 4 kept (of 65 people with a chat or saved match)
Kept:
- Nekky Chinelo: Asks for: watch hours
- Olivia Martin: Asks for: Stock Market analysis help
- Rashid Owaisy: Asks for: learn the basics of Stock Market
- Touseef Hussain Hobbies: Asks for: Guideline & Instruction for YouTube Automation

| Flagged person | Reason |
|---|---|
| 4CA Creations | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| AArushi Bhattarai | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Abdul Rahim Ghouri | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Abdul Sattar YT | No need: only a short reply, states no need of their own (the quoted text was written by someone else) |
| Aditya Maurya | Promoter / seller: sells or promotes their own channel / service |
| Aditya Pal | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Aijaz Ali | Helper: only advises or answers someone else (the quoted text was written by someone else) |
| Anna V. Harper | Promoter / seller: sells or promotes their own channel / service |
| Anum Makhdoom | Helper: only advises or answers someone else |
| Arslan Ali | No need: only a short reply, states no need of their own |
| Ashik Mahbub (chat) | Rejected: the quote is from a text that promotes or advises, not from their own need (the quoted text was written by someone else) |
| Awais Mirza | Seeker but not relevant: wants something else |
| Ben Jack Wicker | Verification said no. Helper (the quoted text was written by someone else) |
| Creepyhistory | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Devendra Pandey | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Digital Products Seller | Helper: only advises or answers someone else (the quoted text was written by someone else) |
| Dipyaman Biswas | Helper: only advises or answers someone else (the quoted text was written by someone else) |
| Eegraar Elee Elee | Helper: only advises or answers someone else |
| Farid Molla | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Fozia Fozi | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Fozia Parveen | Promoter / seller |
| Frank Frank | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Hameer Bhurgri | No need: only a short reply, states no need of their own |
| Hamid Ali | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Hamza | Promoter / seller (the quoted text was written by someone else) |
| Irshad Ali | Helper: only advises or answers someone else |
| Jamarrio Poole | Promoter / seller |
| Kashan Shahid | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Kitty Ahmad | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Laiba Imran | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Luka Khvedelidze (chat) | Seeker but not relevant: wants something else |
| Maalik Saad (chat) | Promoter / seller: sells or promotes their own channel / service |
| Mahdi Hasan | Verification said no. Seeker but not relevant: wants Budget |
| Marcie Bables | No need of their own |
| Michaela Chandler | Promoter / seller |
| Naresh Kumar Yadav | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Nathan De Sousa | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Navjas Kaur | No need: only a short reply, states no need of their own (the quoted text was written by someone else) |
| Oman News Urdu/Hindi | Seeker but not relevant: wants something else |
| Omit Hassan | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Paweł Chrząszcz | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Rubina Parwaiz | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Sadam BaLoch | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Sadhin Hossain | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Sahil Khan | No need: only a short reply, states no need of their own |
| Same To You | No need: only a short reply, states no need of their own |
| Sana Mirza (chat) | No text written by this person is saved - nothing shows a need |
| Saukat Roy | Promoter / seller: sells or promotes their own channel / service |
| Sc Flow (chat) | Promoter / seller: sells or promotes their own channel / service |
| Sheikh Iqra | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Sheraz Raza | Seeker but not relevant: wants something else |
| Simo Amir | Promoter / seller: sells or promotes their own channel / service |
| Syed Ghufran | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |
| Tamema Saeed | Promoter / seller: sells or promotes their own channel / service |
| Tanveer Ahmad | Promoter / seller: sells or promotes their own channel / service |
| Tyler Bowler | Helper: only advises or answers someone else (the quoted text was written by someone else) |
| Usman Hasan (chat) | Seeker but not relevant: wants something else |
| VICKY | No need: only a short reply, states no need of their own |
| Zeerak Square | Promoter / seller: sells or promotes their own channel / service |
| خاموش زندگی اور محبت | Seeker but not relevant: wants something else |
| 𝐌𝐮𝐬𝐢𝐜𝐜 𝐌𝐮𝐬𝐞𝐞𝐞 | Promoter / seller: sells or promotes their own channel / service (the quoted text was written by someone else) |

## Round 5 decisions / known limits
- Quality over quantity: some flags are probably too strict. The small model called "Same mine I need to get monitized" and "Need Monetized YouTube channel" promoters under the general help query; check "Needs attention" and press "This is a good lead" where the audit is wrong.
- Usman Hasan (slow growth) is flagged because the query is "a tool for making videos faster". Maalik Saad is flagged because their own comment offers help ("I can help how to remove it").
- A person in several analyses is judged against the newest query that picked them. Chats without an analysis (stock market) are judged only on "asks for something for themselves".
- "stop messaging me / leave me alone / report" closes at once with no message; "not interested" gets the one goodbye.
- With review ON the goodbye also waits for your approval; discarding it still closes the chat.
- A message you type yourself in a running chat is still sent, also for a flagged person; first messages to flagged people are refused.
- Not tested on real Facebook (fake world only). Round 4 item A4 (real thread inspection) is still open.

---

# ROUND 6 (checklist) - no wrong message, one verdict per person, clear results
- [x] A1 The old first-message template and "Self-introduction" are removed (types, defaults, saved browser scripts, agent fallback, installer seed). `send_gate.py` names the old phrases only to refuse them.
- [x] A2 No template / fallback: a first message is the AI's (this person, prompt fm6, validator) or your own edit. Otherwise the chat stays "Not started" / "Preparing message"; no stated need = flagged. It is NOT sent by itself when ready: you press Send again.
- [x] A3 Message text and audit reason are separate fields; stored rows holding a reason / template as message are migrated (app on load, agent at start).
- [x] A4 Pre-send gate, before the browser opens and again before typing: shown text, no template / audit reason, AI-for-this-person or hand-edited, own need and language, no link, not sent before. Fail = "Needs your review" with the reason.
- [x] A5 Non-English words are paraphrased, never pasted; "your post" / "your comment" must be right.
- [x] A6 Stop all chatting takes every unsent queued message back and empties the saved queue; Resume sends nothing old (waiting reply drafts and approved comments need approval again). Cancel button on queued messages. A message already being typed may still go out.
- [x] A6 Real database cleaned (backup `agent/leadhunter.db.bak-before-round6`): queue was empty; 2 chats with unsent old-template text cancelled; 63 sent / received messages unchanged.
- [x] B8 The initiate check uses the stored analysis verdict; re-judged only when the text or prompt version changed, with the same two stages. Judging is temperature 0 with a fixed seed.
- [x] B9 The author of a question post is never a "helper" (asked once more, then treated as seeker; relevance still decides). Bare agreement ("I do too") states no need.
- [x] B10 "Good lead" / "Not a lead" are saved as a manual override with time; never re-audited or re-flagged.
- [x] B11 The audit never edits or deletes messages of a chat that has messages.
- [x] C12/13 One summary "N matches, M rejected by the checks" in record, list and filters; "Matches", "New today" (found in last 24 h), "Rejected by checks" with role, reason and both buttons.
- [x] D14/15 pytest 419, vitest 225, tsc, build, smoke round6 (12), round3 (28), round4 (13), round5 (17). Nothing sent, real Facebook untouched, chatting stayed stopped.

## Round 6 measurements (real local models)
- Regression cases 6/6 (qwen2.5:3b + llama3.1:8b).
- Gold set, stage 1 only: recall 2/5 = 40% (Round 5: 20%), precision 2/2 = 100%, 0 bad leads accepted. The 3 missed are old "good" labels the rules reject on purpose (promoter, bare "Yes", helper).
- Writing model llama3.1:8b on the Sidra / Veneta / Mehrou texts: all three gave an English paraphrase (12-70 s each).

## Round 6 decisions / limits
- "Good lead" stops flags for that person everywhere; a new analysis still judges relevance for its own query. "Not a lead" removes the person from every query. Older per-query labels were not turned into overrides; only Sidra's "good lead" was.
- Two old audit flags contradicted a newer analysis and were lifted (Ben Jack Wicker, "خاموش زندگی اور محبت"). Ben Jack Wicker's "I do too and I'm close" is a weak match: press "Not a lead" if you agree.
- The judge prompt version stays v6, so existing good verdicts are kept.
- Sent history (including old template messages already sent) is kept.
- Fixed a Round 5 bug: the pattern that hides bare web addresses in your script was broken.
- Not tested on real Facebook. Round 4 item A4 (real thread inspection) is still open.
