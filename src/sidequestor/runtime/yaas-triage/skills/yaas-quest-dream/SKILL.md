---
name: yaas-quest-dream
description: Run a dream pass on one Sidequestor quest — re-read its whole state, close gaps in what it watches, refresh stale drafts, queue missing follow-ups for review, refresh context.md, and log dream_completed. Load when a dispatched manual instruction or schedule watch says to run a dream pass (the dashboard's "Dream now" button queues one). Draft-only; it never sends.
---

# yaas-quest-dream

A dream pass is a maintenance read of **one** quest. It answers: does what this quest watches,
drafts and remembers still match what the quest is for? It changes only things a worker may
change in a dispatch, and turns everything else into review items.

You arrive here from an ordinary quest dispatch, so `yaas-quest-dispatch` still governs the
run: claim and close the instruction, follow its locking helpers, and ack every dispatched watch.
This skill only defines what the dream itself does.

- **Dashboard "Dream now":** an `approval` watch fires for a `manual_instruction` item with
  `instruction_kind: "dream"`. Claim it with `sq approval start <id>`, do the pass, then
  `sq approval done <id> "" "<one line per change>"` and ack the watch `handled`. While that
  item is open the dashboard refuses a second dream for the quest.
- **A recurring dream:** a `schedule` watch whose `reason` says to run this skill fired. Do the
  pass and ack it `handled`. Sidequestor never creates these; see "Recurring dreams" below.

## Guardrails

- **Never send.** No `slack-send.py` send, no email, no Telegram/X send, no channel change,
  regardless of `allow_send` or `allow_send_channels`. Every outbound idea becomes a review item
  through `sq approval write`. A Slack `"draft": true` is also out: drafts go to the review queue.
- **Never touch an approved item.** Items with status `reviewed`, `executing` or `executed` belong
  to the reviewer. Only items still awaiting review (`pending_review`, `needs_reply`) may be
  superseded.
- **Never edit or remove an existing watch.** Append new ones with `sq watch`. A watch that should
  go is proposed for removal as a review item (step 4).
- **Stay in this quest.** Read other quests only to avoid duplicating their work; never write to
  them.
- **Bounded reads.** The live look at sources is a spot check, not a re-crawl: at most the
  newest page of each watched thread, channel or query, and only for watches tied to an open loop.
- **Use the helpers.** `sq log` for every timeline line (never hand-write NDJSON or a `ts`),
  `sq watch` to add a watch, `sq approval write` to queue anything for review.
- **No invented facts.** If you cannot verify something, say so in the review item or the
  `context.md` summary instead of guessing.

## 1. Gather

Read, in this order:

- `state/quests/active/<quest_id>/context.md`, `meta.json`, `watch.json`.
- `timeline.ndjson` since the last `dream_completed` event (the whole timeline if there is
  none). The prior dream's `changes` tell you what was already handled.
- This quest's items in `state/pending-approvals.json`: those awaiting review
  (`pending_review`, `needs_reply`) and those queued (`reviewed`, `executing`). Read, never edit.
- Recent errors for this quest: `blocked` events in the timeline, entries for its watch IDs in
  `state/triage/checker-health.json` and `state/triage/unacked-counts.json`
  (`<quest_id>|<watch_id>` keys), and its recent rows in `state/run-log.ndjson`.
- The project or repository folder that `context.md` or `meta.json` points at, if any: only the
  files that bear on an open loop.
- A bounded live look at the watched sources (see Guardrails).

## 2. Restate the intent

Write down, for yourself, before changing anything:

- the objective, in one sentence;
- what "done" looks like (success criteria);
- every open commitment, with who owes it and its due date if one was promised.

If `context.md` no longer states these clearly, that gap is itself a finding for step 7.

## 3. Coverage audit

Match each open loop to a watch that will actually fire when the loop moves. Look in particular
for:

- **Threads replied in but not watched:** an outbound event (`message_sent`, `draft_posted`,
  `executed`) whose thread has no `slack_thread` (or matching) watch.
- **Promises without a schedule watch:** a dated commitment ("I'll follow up Friday") with no
  `schedule` watch to bring it back.
- **Watches on closed threads:** a watch whose conversation is resolved and that no open loop
  needs.
- **Erroring watches:** watches in checker backoff or with repeated `blocked` dispatches.

## 4. Fix watches

- **Missing watches:** append them with `sq watch <quest_id> '<json>'`, giving a `reason` that
  names the open loop. Set `last_checked_ts` to the newest message you have already accounted for,
  so nothing between then and now is skipped. `skip:duplicate` means it already exists.
- **Removals:** never retire a watch during a dream. Propose each removal as one review item
  for the owner:

  ```bash
  sq approval write '{"quest_id":"<qid>","quest_title":"<title>","action_type":"remote_request",
    "target":{"action":"watch_retire","watch_id":"<watch_id>"},
    "message_text":"Retire watch <watch_id> (<type>, <target>): <reason>",
    "context":"Dream pass: <why this watch no longer serves an open loop>",
    "risk_reason":"Removing a watch stops Sidequestor noticing new activity there."}'
  ```

  When a later dispatch receives this item approved, retire it with
  `sq watch retire <qid> <watch_id> "<reason>"`. Inside a dispatch the helper prints
  `"queued": true`: that is success, and the next triage tick removes the watch. Then close the
  item with `sq approval done <id> "" "Watch retirement queued; the next tick removes it"`.
  If the helper prints `skip:already_retired`, close the item with the report "Watch was already retired".
- **Erroring watches:** do not fix credentials or checker state. Note the error and its likely
  cause in the step 7 summary; propose a replacement watch as a review item if the target moved.

## 5. Revisit pending drafts

For each of this quest's items still awaiting review, compare it with the latest state you read:

- **Replacement needed.** Include `"supersedes": ["<old id>"]` in the new `sq approval write`
  payload so the helper retires the old draft in the same locked write.
- **Obsolete with no replacement.** Follow the retirement rules in `yaas-quest-dispatch`.
  Verify the original action is unnecessary, for example by finding the matching sent reply.
  For this quest's untouched `pending_review` draft, run `sq approval retire <id> "<specific evidence>"`.
  Record the outcome in the dream summary. If the item is protected, the evidence is unclear
  or the reviewer has acted, leave it in place and report why. Never retire a watch this way.
- **Conflicting** (two drafts that contradict each other, or a draft that contradicts a newer
  decision): supersede with one corrected draft, or, if you cannot tell which is right, leave both
  and add the conflict to the new item's `context` or to the summary.
- **Approved, executing or executed items:** leave them alone.

If the write fails because a listed item was already approved, the reviewer acted on it: re-read
it and decide again rather than retrying without it.

## 6. Draft missing follow-ups

For each open loop that is owed an outbound step and has none queued, write one review item with
`sq approval write`, following `yaas-draft-readiness` and the dispatch skill's §3c format
(`source_url`, `context`, `risk_reason`). Never send directly from a dream, even when the quest
allows sending.

## 7. Refresh context.md

Rewrite only the quest's current-state section (often "Latest summary" or "Current state"):
where things stand, open loops with owners and due dates, and anything you could not verify.
Keep the objective and durable rules as they are unless they are plainly wrong; if so, propose
the change as a review item instead of rewriting it.

## 8. Log `dream_completed`

Append exactly one event, last:

```bash
sq log '{"quest_id":"<qid>","event":"dream_completed","note":"<one-line summary>","changes":["Added slack_thread watch on #ops thread 1712...","Superseded draft A1B2 with C3D4 (pricing changed)","Proposed retiring watch w-123 (thread resolved)"]}'
```

`note` is one line (the dashboard keeps 300 characters). `changes` lists each change or proposal
in a short phrase, at most 20; use `[]` when nothing needed changing. The dashboard shows both in
the quest's Agent Trail. Then close the instruction (`sq approval done`) and ack as usual.

## Recurring dreams

Sidequestor never schedules dreams on its own. To dream on a cadence, the owner adds an ordinary
`schedule` watch to the quest whose reason says to run this skill, for example weekly on Monday
at 09:00:

```bash
sq watch <quest_id> '{"type":"schedule","cron":"0 9 * * 1","tz":"Asia/Singapore","reason":"Run a dream pass: load the yaas-quest-dream skill."}'
```

Retire it with `sq watch retire <quest_id> <watch_id> "<reason>"` to stop. Never add one from a
dream or a dispatch unless the owner asked for it.
