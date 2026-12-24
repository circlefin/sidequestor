---
name: yaas-quest-artifact
description: Create or update a quest's artifact, the view shown in its dashboard Artifact tab. Each quest has exactly one active artifact; the default is the packaged quest replay. Build a custom HTML/JS/CSS view in the quest's artifact.next/ folder, check it with `sq artifact check`, then swap it in with `sq artifact apply`. Load when the owner asks for a custom view, tracker, board or chart of a quest's data, or to change, revert or reset one. View-only: artifacts can read quest data but never act.
---

# yaas-quest-artifact

Every quest has one **artifact**: the view in the dashboard's **Artifact** tab, next to
**Context**. Unless someone customizes it, it is the packaged **quest replay** (watches,
resources and recorded activity through time). This skill replaces it with a view made for
this quest, such as a tracker table, a status board or a chart, and keeps it current.

## How an artifact runs

- **Location:** the quest's `artifact` entry, at `state/quests/active/<quest_id>/artifact`.
  - **Default:** a link to `.yaas/engine/current/artifacts/visualizer/`. A quest with no
    `artifact` entry (any quest created before 0.3.0) also shows the default.
  - **Custom:** a real folder holding `artifact.json`, an entry page, its assets, and an
    optional `data.json`.
- **Sandbox:** the dashboard shows the artifact in a frame that fills the whole tab. The
  frame has no network access and no dashboard login, so artifact code cannot fetch, post,
  approve, send or change anything.
  - The only data it gets is what it asks for through the bridge, and only the scopes its
    `artifact.json` declares.
- **One private channel:** the dashboard hands the page one private channel when it
  loads. If the page navigates away, the dashboard closes the artifact.
  - Load `/artifact-sdk/sq-artifact.js` in `<head>`; a bridge loaded later misses the
    handshake.
  - Never set `location` or navigate the frame.
- **Same-host files only:** load your own files with relative paths, plus the bridge at
  `/artifact-sdk/sq-artifact.js`. Anything from another host (CDNs, fonts, images) is
  blocked by the frame and refused by `sq artifact check`.
- **Links:** `<a target="_blank" rel="noopener noreferrer">` opens in a new browser window.

## The contract (API v1)

`artifact.json`:

```json
{
  "api_version": 1,
  "title": "Launch tracker",
  "description": "Open items per partner, from data.json.",
  "scopes": ["quest", "data"],
  "entry": "index.html"
}
```

- `title` (1-80 chars) labels the dashboard tab. `description` (up to 300 chars) is its tooltip.
- `scopes` is any of:
  - `quest`: `{id, title, status, priority, context_md}`
  - `visualization`: the quest replay's projection of timeline, watches and dispatch evidence,
    already redacted
  - `data`: this artifact's own `data.json`, or `null` if it doesn't exist
- `entry` defaults to `index.html`.

Allowed files:
- Extensions: `.html`, `.js`, `.css`, `.json`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.avif`,
  `.woff`, `.woff2`.
- Names: plain (letters, digits, `.`, `_`, `-`), not hidden, at most 6 folders deep, no links.
- Size: at most 5 MB per file, 2 MB for `data.json`, 20 MB and 200 files in total.

Inline `<script>` is blocked: put code in `.js` files. Inline styles are fine.

Page skeleton:

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Launch tracker</title>
<link rel="stylesheet" href="style.css">
<script src="/artifact-sdk/sq-artifact.js"></script>
<script src="app.js" defer></script>
</head>
<body><main id="app"></main></body>
</html>
```

`app.js`:

```js
'use strict';
async function draw() {
  const [quest, data] = await Promise.all([SQArtifact.get('quest'), SQArtifact.get('data')]);
  const app = document.getElementById('app');
  app.replaceChildren();
  const h = document.createElement('h1');
  h.textContent = quest.title;            // textContent, never innerHTML with quest data
  app.append(h);
  // ... render data.rows ...
}
SQArtifact.ready().then(draw);
SQArtifact.onRefresh(draw);               // the quest's timeline changed
```

The dashboard's colours arrive as CSS variables on `:root`: `--ink`, `--muted`, `--faint`,
`--line`, `--surface`, `--blue`, `--blue2`, `--amber`, `--amber2`, `--teal`, `--teal2`,
`--red`, `--sans` and `--mono`. Use them, with fallbacks such as `var(--ink, #253444)`, so
the view matches the owner's theme.

Treat every string from the bridge as untrusted text. Quest data quotes Slack, email and
tickets, so build the DOM with `textContent` and `setAttribute`, never `innerHTML`.

## Creating or changing the artifact

1. **Agree the view with the owner.** Ask what they want to see and what the data is. If the
   request came through a dispatch, keep it to what the instruction asks for.
2. **Start in `artifact.next/`** in the quest folder. Never edit the active `artifact`
   in place.
   - To extend the replay:
     `cp -R .yaas/engine/current/artifacts/visualizer state/quests/active/<id>/artifact.next`
     (cp copies the files, so `artifact.next` is a real folder).
   - To change the current custom view: copy `artifact/` to `artifact.next/`.
   - For a new view: create the folder with the skeleton above.
3. **Keep the data in `data.json`** when the view shows information you curate, such as
   items, statuses or dates. Code renders it; the worker updates `data.json`. Then later
   dispatches only need to edit `data.json` inside the active `artifact/` folder (an
   in-place data refresh is fine; anything else goes through `artifact.next/`).
4. **Check it:** run `sq artifact check <quest_id>`, which checks `artifact.next/` when it
   exists. Fix every problem it lists.
5. **Apply it:** run `sq artifact apply <quest_id>`.
   - It checks again, then swaps `artifact.next/` in.
   - The old artifact is kept as `artifact.prev/`, and any older `artifact.prev/` is
     replaced.
   - It logs an `artifact_updated` timeline event.
6. **Tell the owner** what the view shows and how to undo it.

Undo and inspect:
- `sq artifact revert <quest_id>` swaps the previous version back. Running it again swaps
  forward.
- `sq artifact reset <quest_id>` restores the default quest replay, keeping the custom one
  as `artifact.prev/`.
- `sq artifact status <quest_id>` shows which artifact is active and why one is invalid.

## Guardrails

- **One artifact per quest.** Don't create other view folders; only `artifact`,
  `artifact.next` and `artifact.prev` exist.
- **View-only.** An artifact cannot act, and must not pretend to: no buttons that look like
  they send, approve or change anything. If the owner wants an action, it goes through the
  normal review queue, not the artifact.
- **No secrets or credentials** in artifact files or `data.json`. The dashboard serves them
  to the frame.
- **No other hosts.** Copy small assets into the folder instead of linking a CDN.
- **Don't edit the packaged default** under `.yaas/engine/`. It is replaced on every upgrade.
- If `sq artifact check` or `apply` refuses, fix the folder. Never work around the check by
  writing into `artifact/` directly.
