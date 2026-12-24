/* Sidequestor artifact bridge, API v1. Loaded by quest artifacts at /artifact-sdk/sq-artifact.js.

   An artifact runs in a sandboxed frame with no network access. It asks the dashboard for
   data through postMessage; the dashboard answers only for the scopes the artifact's
   artifact.json declares. Everything is read-only.

     await SQArtifact.ready()            // theme applied; resolves with {quest_id, scopes}
     await SQArtifact.get('quest')       // {id, title, status, priority, context_md}
     await SQArtifact.get('visualization') // timeline, watches and dispatch evidence
     await SQArtifact.get('data')        // this artifact's own data.json (null if absent)
     SQArtifact.onRefresh(fn)            // the quest changed; call get() again if you like

   Theme colours arrive as CSS variables on :root (--ink, --muted, --line, --surface, ...),
   so `color: var(--ink)` matches the dashboard. */
(function (root) {
  'use strict';
  const API_VERSION = 1, TIMEOUT_MS = 20000;
  const pending = new Map(), refreshers = new Set();
  let counter = 0, port = null, readyResolve;
  const readyPromise = new Promise(resolve => { readyResolve = resolve; });
  const parentWindow = root.parent;

  function applyTheme(vars) {
    if (!vars || typeof vars !== 'object') return;
    const style = root.document.documentElement.style;
    for (const [name, value] of Object.entries(vars)) {
      if (/^--[a-z0-9-]{1,40}$/.test(name) && typeof value === 'string' && value.length < 200 && !/[;{}<>]/.test(value)) {
        style.setProperty(name, value);
      }
    }
  }

  function onPortMessage(event) {
    const message = event.data;
    if (!message || typeof message !== 'object') return;
    if (message.type === 'sq-artifact:response' && pending.has(message.id)) {
      const { resolve, reject, timer } = pending.get(message.id);
      pending.delete(message.id);
      clearTimeout(timer);
      if (message.ok) resolve(message.data); else reject(new Error(String(message.error || 'Request refused')));
    } else if (message.type === 'sq-artifact:refresh') {
      for (const fn of refreshers) { try { fn(); } catch (error) { console.error(error); } }
    }
  }

  // The dashboard hands this document one private port, once, after it loads.
  // Everything else travels over that port; window messages are never answered.
  root.addEventListener('message', event => {
    if (port || event.source !== parentWindow) return;
    const message = event.data;
    if (!message || message.type !== 'sq-artifact:hello' || !event.ports || !event.ports[0]) return;
    port = event.ports[0];
    port.onmessage = onPortMessage;
    applyTheme(message.theme);
    readyResolve({ quest_id: String(message.quest_id || ''), scopes: Array.isArray(message.scopes) ? message.scopes.slice() : [] });
  });

  function get(scope) {
    return readyPromise.then(() => new Promise((resolve, reject) => {
      const id = 'r' + (++counter);
      const timer = setTimeout(() => { pending.delete(id); reject(new Error('The dashboard did not answer.')); }, TIMEOUT_MS);
      pending.set(id, { resolve, reject, timer });
      port.postMessage({ type: 'sq-artifact:request', api_version: API_VERSION, id, scope: String(scope) });
    }));
  }

  root.SQArtifact = Object.freeze({
    API_VERSION,
    ready: () => readyPromise,
    get,
    onRefresh(fn) { if (typeof fn === 'function') refreshers.add(fn); return () => refreshers.delete(fn); },
  });
})(typeof window !== 'undefined' ? window : globalThis);
