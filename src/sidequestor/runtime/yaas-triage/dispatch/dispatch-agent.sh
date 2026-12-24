#!/bin/bash
# Copyright 2026 Circle Internet Group, Inc. All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# dispatch-agent.sh — backend-agnostic YaaS worker dispatch.
#
# YaaS's only job here: launch the configured agent headless in the repo, pass
# the prompt, and STREAM its raw event JSONL to stdout (agent's stderr → this
# script's stderr). Exit code = the agent's exit code. the original shell orchestrator owns the
# tee → format-stream.py pipeline and the post-run token extraction; this
# script is a thin, MCP-agnostic launcher.
#
# HOW the agent reaches Slack/Coda/etc. is NOT this script's concern — that is
# the user's per-agent config. In practice YaaS routes Slack through the repo's
# mcp-call.sh (shell + Keychain token) for uniform sender identity, which is why
# the codex posture below is bounded-sandbox-with-network rather than the full
# --dangerously-bypass (native side-effectful MCP writes need the bypass; a
# shell curl to mcp-call.sh does not).
#
# Usage:   YAAS_AGENT=codex|cursor|claude dispatch-agent.sh "<prompt>"
#
# Env:
#   YAAS_AGENT                   backend (default: codex)
#   REPO_ROOT                    repo working dir (default: parent of script dir)
#   YAAS_CLAUDE_PERMISSION_MODE  claude --permission-mode (default: acceptEdits)
#   YAAS_CODEX_PERMISSION_MODE   workspace-write (default) or bypassPermissions
#   YAAS_CURSOR_PERMISSION_MODE  default (default) or bypassPermissions
#   YAAS_WORKER_PERMISSION_MODE  deprecated Claude fallback
#   YAAS_CLAUDE_MODEL            default: opus
#   YAAS_CLAUDE_EFFORT           claude --effort (low|medium|high|...); unset → omit flag
#   YAAS_CODEX_MODEL             sq setup fills blank Codex values with gpt-6.1-sol;
#                                otherwise codex uses ~/.codex/config.toml model
#   YAAS_CODEX_EFFORT            reasoning effort (none|low|medium|high|xhigh|max); sq setup fills
#                                a blank value with high; unset → config default
#   YAAS_CURSOR_MODEL            default: "" → cursor uses its default (auto)

set -uo pipefail

PROMPT="${1:?usage: dispatch-agent.sh <prompt>}"
BACKEND="${YAAS_AGENT:-codex}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="$(cd "$SCRIPT_DIR/.." && pwd -P)"
# The repo root is the nearest ancestor directory that contains yaas-triage/.
#
# NOT "$SCRIPT_DIR/..": that holds only while every script sits directly in yaas-triage/,
# and silently resolves to yaas-triage/ itself once a script moves into a subdirectory,
# writing state into a parallel tree nothing reads. `pwd -P` resolves symlinks so this
# agrees with Python's Path.resolve() in the sibling scripts. Fails non-zero rather than
# guessing, because a guessed root is the silent divergence being eliminated.
_repo_root() {
  local d
  d=$(cd "$1" 2>/dev/null && pwd -P) || { echo "no such dir: $1" >&2; return 1; }
  while :; do
    [ -d "$d/yaas-triage" ] && { printf '%s' "$d"; return 0; }
    [ "$d" = "/" ] && break
    d=$(dirname "$d")
  done
  echo "cannot locate repo root above $1 (no ancestor has yaas-triage/)" >&2
  return 1
}
REPO_ROOT="${REPO_ROOT:-$(_repo_root "$SCRIPT_DIR")}" || exit 1

# Match job_path.dispatch_path. Keep configured binaries ahead of fallbacks.
IFS=: read -r -a search_dirs <<< "$PATH"
PATH=""
for dir in "${search_dirs[@]}" "$HOME/.local/bin" /opt/homebrew/bin; do
  [[ "$dir" == /* ]] || continue
  case ":$PATH:" in
    *":$dir:"*) continue ;;
  esac
  PATH="${PATH:+$PATH:}$dir"
done
export PATH

case "$BACKEND" in
  claude)
    MODEL="${YAAS_CLAUDE_MODEL:-opus}"
    EFFORT="${YAAS_CLAUDE_EFFORT:-}"
    PERMISSION_MODE="${YAAS_CLAUDE_PERMISSION_MODE:-${YAAS_WORKER_PERMISSION_MODE:-acceptEdits}}"
    # Optional debug logging. YAAS_CLAUDE_DEBUG selects the category filter passed to
    # claude --debug (e.g. "api,mcp"); "all"/"1"/"true" means the bare flag (everything).
    # Off by default (empty) — debug output is large. run-agent.py sets YAAS_WORKER_DEBUG_FILE
    # to a per-worker path so the debug stream lands beside that worker's log instead of on
    # stderr. This is the layer that shows a hung model/transport round-trip from the inside.
    DBG=()
    if [ -n "${YAAS_CLAUDE_DEBUG:-}" ]; then
      case "$YAAS_CLAUDE_DEBUG" in
        all|1|true) DBG=(--debug) ;;
        *)          DBG=(--debug "$YAAS_CLAUDE_DEBUG") ;;
      esac
      [ -n "${YAAS_WORKER_DEBUG_FILE:-}" ] && DBG+=(--debug-file "$YAAS_WORKER_DEBUG_FILE")
    fi
    CAP=()
    if [ -n "${SQ_RUN_BUDGET:-}" ]; then
      CAP=(--max-budget-usd "$SQ_RUN_BUDGET")
    fi
    exec claude ${CAP[@]+"${CAP[@]}"} --model "$MODEL" \
      ${EFFORT:+--effort "$EFFORT"} \
      --permission-mode "$PERMISSION_MODE" \
      --add-dir "$RUNTIME_DIR" \
      --mcp-config "$SCRIPT_DIR/worker.mcp.json" \
      --tools "Read,Edit,Write,Bash,Glob,Grep,WebFetch,WebSearch,ToolSearch" \
      --output-format stream-json --verbose \
      ${DBG[@]+"${DBG[@]}"} \
      -p "$PROMPT"
    ;;
  codex)
    # The default bounded sandbox limits writes to the workspace and enables
    # network access for mcp-call.sh. bypassPermissions opts into Codex's fully
    # unsandboxed, no-approval mode and should only be used deliberately.
    # Disable Codex's native Slack plugin so there is exactly ONE Slack path:
    # the repo's mcp-call.sh (shell). This (a) avoids the native write-gate that
    # cancels side-effectful MCP calls under this bounded sandbox, and (b) keeps
    # the sender identity as "yourself-as-a-service" rather than the plugin's
    # "ChatGPT". Harmless if the plugin isn't installed.
    PERMISSION_MODE="${YAAS_CODEX_PERMISSION_MODE:-workspace-write}"
    set -- codex exec --json --skip-git-repo-check
    case "$PERMISSION_MODE" in
      workspace-write)
        set -- "$@" \
          -s workspace-write \
          -c approval_policy=never \
          -c 'sandbox_workspace_write.network_access=true'
        ;;
      bypassPermissions)
        set -- "$@" --dangerously-bypass-approvals-and-sandbox
        ;;
      *)
        echo "dispatch-agent.sh: invalid YAAS_CODEX_PERMISSION_MODE='$PERMISSION_MODE' (expected workspace-write or bypassPermissions)" >&2
        exit 2
        ;;
    esac
    set -- "$@" \
      -c 'plugins."slack@openai-curated".enabled=false' \
      -C "$REPO_ROOT"
    [ -n "${YAAS_CODEX_MODEL:-}" ] && set -- "$@" -m "$YAAS_CODEX_MODEL"
    if [ -n "${YAAS_CODEX_EFFORT:-}" ]; then
      case "$YAAS_CODEX_EFFORT" in
        none|low|medium|high|xhigh|max)
          set -- "$@" -c "model_reasoning_effort=$YAAS_CODEX_EFFORT"
          ;;
        *)
          echo "dispatch-agent.sh: invalid YAAS_CODEX_EFFORT='$YAAS_CODEX_EFFORT' (expected none, low, medium, high, xhigh, or max)" >&2
          exit 2
          ;;
      esac
    fi
    exec "$@" "$PROMPT"
    ;;
  cursor)
    # --trust is required in every mode: headless runs on an untrusted workspace
    # exit at Cursor's trust prompt. --approve-mcps only approves MCP servers.
    # default leaves command approval and the sandbox to the user's
    # ~/.cursor/cli-config.json; bypassPermissions disables both.
    PERMISSION_MODE="${YAAS_CURSOR_PERMISSION_MODE:-default}"
    set -- cursor-agent -p --output-format stream-json --approve-mcps --trust
    case "$PERMISSION_MODE" in
      default)
        ;;
      bypassPermissions)
        set -- "$@" --force --sandbox disabled
        ;;
      *)
        echo "dispatch-agent.sh: invalid YAAS_CURSOR_PERMISSION_MODE='$PERMISSION_MODE' (expected default or bypassPermissions)" >&2
        exit 2
        ;;
    esac
    set -- "$@" --workspace "$REPO_ROOT"
    [ -n "${YAAS_CURSOR_MODEL:-}" ] && set -- "$@" --model "$YAAS_CURSOR_MODEL"
    exec "$@" "$PROMPT"
    ;;
  *)
    echo "dispatch-agent.sh: unknown YAAS_AGENT='$BACKEND'" >&2
    exit 2
    ;;
esac
