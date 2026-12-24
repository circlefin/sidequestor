#!/bin/sh
# Sidequestor's macOS installer. The application itself comes from PyPI.
# Safe to rerun: each step checks first and changes only what is missing.
set -eu

usage() {
    cat <<'EOF'
Usage: install.sh [--workspace PATH] [--agent codex|claude|cursor] [--slack-app FILE]
                  [--upgrade] [-- SQ_SETUP_FLAGS...]

Installs or reuses Sidequestor on macOS, creates or reuses a workspace, runs
sq setup, starts Sidequestor and prints the dashboard address.

  --workspace PATH   Workspace folder (default: your registered workspace, or
                     ~/sidequestor when none is registered).
  --agent NAME       Worker CLI: codex, claude or cursor. Installs the CLI when it
                     is missing and checks that it is signed in. The installer never
                     signs in for you; it prints the one command to run instead.
  --slack-app FILE   Env file with your Slack app's SLACK_APP_ID, SLACK_CLIENT_ID,
                     SLACK_WORKSPACE_NAME and SLACK_WORKSPACE_DOMAIN. Missing values
                     are added to the workspace .env; a different saved value stops
                     the installer. The file must not contain tokens or secrets.
  --upgrade          Upgrade an existing Sidequestor installation (sq upgrade --yes).
  -- FLAGS...        Pass the remaining flags to sq setup, for example
                     -- --no-slack --accept-defaults, or -- --mac-app to also
                     install the dashboard Mac app. These win over the flags
                     the installer adds. See: sq setup --help

With --agent and --slack-app, sq setup asks no questions (it runs with
--slack --accept-defaults, which skips the optional Mac app unless you add
-- --mac-app). Only the browser sign-ins remain for you: Slack authorization
and the agent CLI login.

Exit status: 0 done, 1 stopped with an error, 3 the agent CLI needs you to sign in.
EOF
}

fail() {
    printf 'Sidequestor setup stopped: %s\n' "$*" >&2
    exit 1
}

say() {
    printf '%s\n' "$*"
}

workspace=""
agent=""
slack_app_file=""
upgrade=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --workspace|--agent|--slack-app)
            [ "$#" -ge 2 ] || fail "$1 needs a value (see --help)."
            option=$1
            value=$2
            shift 2
            ;;
        --workspace=*|--agent=*|--slack-app=*)
            option=${1%%=*}
            value=${1#*=}
            shift
            ;;
        --upgrade) upgrade=1; shift; continue ;;
        -h|--help) usage; exit 0 ;;
        --) shift; break ;;
        *) fail "Unknown option: $1 (see --help)." ;;
    esac
    [ -n "$value" ] || fail "$option needs a value (see --help)."
    case "$option" in
        --workspace) workspace=$value ;;
        --agent) agent=$value ;;
        --slack-app) slack_app_file=$value ;;
    esac
done
# Anything left in "$@" is passed to sq setup unchanged.

[ "$(uname -s)" = Darwin ] || fail "This installer supports macOS only."
command -v curl >/dev/null 2>&1 || fail "curl is required."

case "$agent" in
    ''|codex|claude|cursor) ;;
    *) fail "--agent must be codex, claude or cursor." ;;
esac

if [ -n "$workspace" ]; then
    case "$workspace" in
        "~") workspace=$HOME ;;
        "~/"*) workspace="$HOME/${workspace#??}" ;;
    esac
    case "$workspace" in
        /*) ;;
        *) workspace="$PWD/$workspace" ;;
    esac
fi

# --- Slack app details (non-secret identifiers only) -------------------------
# The legacy SIDEQUESTOR_INSTALL_SLACK_* variables still work; a --slack-app file
# fills the same four values and must agree with any that are already set.
file_slack_app_id=""
file_slack_client_id=""
file_slack_workspace_name=""
file_slack_workspace_domain=""
read_slack_app_file() {
    [ -f "$1" ] && [ -r "$1" ] || fail "Slack app file not found or not readable: $1"
    line_number=0
    while IFS= read -r line || [ -n "$line" ]; do
        line_number=$((line_number + 1))
        line=$(printf '%s' "$line" | tr -d '\r' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
        case "$line" in
            ''|'#'*) continue ;;
            'export '*) line=${line#export } ;;
        esac
        case "$line" in
            *=*) ;;
            *) fail "Line $line_number of the Slack app file is not KEY=VALUE." ;;
        esac
        key=${line%%=*}
        value=${line#*=}
        case "$value" in
            \"*\") value=${value#\"}; value=${value%\"} ;;
            \'*\') value=${value#\'}; value=${value%\'} ;;
        esac
        case "$key" in
            SLACK_APP_ID) file_slack_app_id=$value ;;
            SLACK_CLIENT_ID) file_slack_client_id=$value ;;
            SLACK_WORKSPACE_NAME) file_slack_workspace_name=$value ;;
            SLACK_WORKSPACE_DOMAIN) file_slack_workspace_domain=$value ;;
            *) fail "Line $line_number of the Slack app file has an unsupported key. It may hold only SLACK_APP_ID, SLACK_CLIENT_ID, SLACK_WORKSPACE_NAME and SLACK_WORKSPACE_DOMAIN; never put tokens or secrets in it." ;;
        esac
    done < "$1"
}

merge_slack_value() {
    # $1 key, $2 legacy variable name, $3 value from the file
    eval "current=\${$2:-}"
    if [ -n "$3" ]; then
        if [ -n "$current" ] && [ "$current" != "$3" ]; then
            fail "$1 in $slack_app_file differs from $2; no Slack settings were changed."
        fi
        eval "$2=\$3"
    fi
}

if [ -n "$slack_app_file" ]; then
    read_slack_app_file "$slack_app_file"
    merge_slack_value SLACK_APP_ID SIDEQUESTOR_INSTALL_SLACK_APP_ID "$file_slack_app_id"
    merge_slack_value SLACK_CLIENT_ID SIDEQUESTOR_INSTALL_SLACK_CLIENT_ID "$file_slack_client_id"
    merge_slack_value SLACK_WORKSPACE_NAME SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_NAME "$file_slack_workspace_name"
    merge_slack_value SLACK_WORKSPACE_DOMAIN SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_DOMAIN "$file_slack_workspace_domain"
    [ -n "${SIDEQUESTOR_INSTALL_SLACK_APP_ID:-}" ] || fail "SLACK_APP_ID is missing from $slack_app_file."
fi

slack_value() {
    case "$1" in
        SLACK_APP_ID) printf '%s' "${SIDEQUESTOR_INSTALL_SLACK_APP_ID:-}" ;;
        SLACK_CLIENT_ID) printf '%s' "${SIDEQUESTOR_INSTALL_SLACK_CLIENT_ID:-}" ;;
        SLACK_WORKSPACE_NAME) printf '%s' "${SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_NAME:-}" ;;
        SLACK_WORKSPACE_DOMAIN) printf '%s' "${SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_DOMAIN:-}" ;;
    esac
}

slack_supplied=0
if [ -n "${SIDEQUESTOR_INSTALL_SLACK_APP_ID:-}" ]; then
    slack_supplied=1
    [ -n "${SIDEQUESTOR_INSTALL_SLACK_CLIENT_ID:-}" ] || fail "Slack Client ID is missing."
    [ -n "${SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_NAME:-}" ] || fail "Slack workspace name is missing."
    [ -n "${SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_DOMAIN:-}" ] || fail "Slack workspace domain is missing."
    for key in SLACK_APP_ID SLACK_CLIENT_ID SLACK_WORKSPACE_DOMAIN; do
        case "$(slack_value "$key")" in
            *[!A-Za-z0-9._-]*|'') fail "Invalid $key supplied to the installer." ;;
        esac
    done
    # A workspace name may contain spaces ("Acme Corp"), as sq setup accepts.
    case "$(slack_value SLACK_WORKSPACE_NAME)" in
        ' '*|*[!A-Za-z0-9\ ._-]*|'') fail "Invalid SLACK_WORKSPACE_NAME supplied to the installer." ;;
    esac
fi

# --- Shared helpers -----------------------------------------------------------
find_brew() {
    if command -v brew >/dev/null 2>&1; then
        command -v brew
        return 0
    fi
    if [ -n "${HOMEBREW_PREFIX:-}" ]; then
        candidates="$HOMEBREW_PREFIX/bin/brew"
    else
        candidates="/opt/homebrew/bin/brew /usr/local/bin/brew"
    fi
    for candidate in $candidates; do
        if [ -x "$candidate" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

brew_command=""
if brew_command=$(find_brew); then
    # Homebrew outside PATH (a fresh shell before brew shellenv): use its tools too.
    PATH="${brew_command%/brew}:$PATH"
    export PATH
else
    brew_command=""
fi

download_and_run() {
    # $1 URL, $2 description, $3 interpreter
    script=$(mktemp "${TMPDIR:-/tmp}/sidequestor-download.XXXXXX") || fail "Could not create a temporary file."
    trap 'rm -f "$script"' EXIT HUP INT TERM
    curl -fsSL "$1" -o "$script" || fail "Could not download the $2 installer."
    "$3" "$script" || fail "Could not install $2."
    rm -f "$script"
    trap - EXIT HUP INT TERM
}

# --- Command-line tools ---------------------------------------------------------
for tool in jq openssl; do
    command -v "$tool" >/dev/null 2>&1 && continue
    if [ -n "$brew_command" ]; then
        say "Installing $tool with Homebrew…"
        "$brew_command" install "$tool" || fail "Could not install $tool with Homebrew."
    else
        say "Warning: $tool is not on PATH. Slack setup needs it; install it (for example with Homebrew) before enabling Slack."
    fi
done

# --- Agent CLI -------------------------------------------------------------------
agent_bin=""
login_command=""
case "$agent" in
    codex) agent_bin=codex; login_command="codex login" ;;
    claude) agent_bin=claude; login_command="claude auth login" ;;
    cursor) agent_bin=cursor-agent; login_command="cursor-agent login" ;;
esac

find_agent_cli() {
    if command -v "$agent_bin" >/dev/null 2>&1; then
        command -v "$agent_bin"
        return 0
    fi
    if [ -x "$HOME/.local/bin/$agent_bin" ]; then
        printf '%s\n' "$HOME/.local/bin/$agent_bin"
        return 0
    fi
    if command -v npm >/dev/null 2>&1; then
        npm_prefix=$(npm prefix -g 2>/dev/null) || npm_prefix=""
        if [ -n "$npm_prefix" ] && [ -x "$npm_prefix/bin/$agent_bin" ]; then
            printf '%s\n' "$npm_prefix/bin/$agent_bin"
            return 0
        fi
    fi
    return 1
}

ensure_node() {
    if command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1; then
        return 0
    fi
    if [ -z "$brew_command" ]; then
        say "Node.js and npm are needed to install the $agent CLI, and Homebrew is not installed." >&2
        say "Install Homebrew in your terminal (it asks for your Mac password), then rerun this installer:" >&2
        say '    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"' >&2
        exit 1
    fi
    say "Installing Node.js and npm with Homebrew…"
    "$brew_command" install node || fail "Could not install Node.js with Homebrew."
    command -v npm >/dev/null 2>&1 || fail "Node.js installed, but npm is not on PATH. Open a new terminal tab and rerun this installer."
}

agent_login_status() {
    # 0 signed in, 1 not signed in, 2 unknown (for example, API-key or cloud auth)
    case "$agent" in
        codex)
            [ -z "${OPENAI_API_KEY:-}${CODEX_API_KEY:-}" ] || return 2
            "$agent_cli" login status >/dev/null 2>&1 && return 0
            return 1
            ;;
        claude)
            [ -z "${ANTHROPIC_API_KEY:-}${ANTHROPIC_AUTH_TOKEN:-}${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || return 2
            status_output=$("$agent_cli" auth status 2>/dev/null) || true
            printf '%s' "$status_output" | grep -Eq '"loggedIn"[[:space:]]*:[[:space:]]*true' && return 0
            printf '%s' "$status_output" | grep -Eq '"loggedIn"[[:space:]]*:[[:space:]]*false' && return 1
            return 2
            ;;
        cursor)
            status_code=0
            status_output=$("$agent_cli" status 2>&1) || status_code=$?
            printf '%s' "$status_output" | grep -Eqi 'not logged in|not authenticated|login required' && return 1
            [ "$status_code" -eq 0 ] && return 0
            return 2
            ;;
    esac
    return 2
}

login_needed=0
if [ -n "$agent" ]; then
    if agent_cli=$(find_agent_cli); then
        say "Using your $agent_bin CLI: $agent_cli"
    else
        case "$agent" in
            codex|claude)
                ensure_node
                if [ "$agent" = codex ]; then package=@openai/codex; else package=@anthropic-ai/claude-code; fi
                say "Installing the $agent CLI with npm ($package)…"
                npm install -g "$package" || fail "Could not install $package. Run npm install -g $package yourself, then rerun this installer."
                ;;
            cursor)
                say "Installing the Cursor CLI (cursor-agent)…"
                download_and_run https://cursor.com/install "Cursor CLI" bash
                ;;
        esac
        agent_cli=$(find_agent_cli) || fail "The $agent CLI installed, but $agent_bin was not found. Open a new terminal tab and rerun this installer."
        say "Installed the $agent_bin CLI: $agent_cli"
    fi
    agent_dir=${agent_cli%/*}
    case ":$PATH:" in
        *":$agent_dir:"*) ;;
        *)
            # sq setup records this PATH for background jobs, so they find the CLI too.
            PATH="$agent_dir:$PATH"
            export PATH
            say "Note: $agent_dir is not on your shell PATH. Add it to your shell profile so new terminals find $agent_bin."
            ;;
    esac
    login_status=0
    agent_login_status || login_status=$?
    case "$login_status" in
        0) say "The $agent_bin CLI is signed in." ;;
        1) login_needed=1 ;;
        *) say "Could not confirm the $agent_bin sign-in; sq setup checks it again." ;;
    esac
fi

# --- Sidequestor -------------------------------------------------------------------
sq_command=""
if command -v sq >/dev/null 2>&1; then
    sq_command=$(command -v sq)
elif [ -x "$HOME/.local/bin/sq" ]; then
    sq_command="$HOME/.local/bin/sq"
fi

if [ -n "$sq_command" ]; then
    printf 'Using your existing Sidequestor installation: %s\n' "$sq_command"
    if [ "$upgrade" = 1 ]; then
        say "Upgrading Sidequestor…"
        "$sq_command" upgrade --yes || fail "Could not upgrade Sidequestor. Run sq upgrade to see why."
    fi
else
    if command -v uv >/dev/null 2>&1; then
        uv_command=$(command -v uv)
    elif [ -x "$HOME/.local/bin/uv" ]; then
        uv_command="$HOME/.local/bin/uv"
    else
        printf 'Installing uv, which supplies Python and the Sidequestor command…\n'
        download_and_run https://astral.sh/uv/install.sh uv sh
        uv_command="$HOME/.local/bin/uv"
        [ -x "$uv_command" ] || fail "uv installed, but its command was not found at $uv_command."
    fi

    "$uv_command" python install 3.11 || fail "Could not install Python 3.11 with uv."
    printf 'Installing Sidequestor from PyPI…\n'
    "$uv_command" tool install --python 3.11 sidequestor || fail "Could not install Sidequestor from PyPI."
    sq_command="$("$uv_command" tool dir --bin)/sq"
    [ -x "$sq_command" ] || fail "Sidequestor installed, but its sq command was not found."
    "$uv_command" tool update-shell || true
fi

# --- Workspace ----------------------------------------------------------------------
registry="${XDG_CONFIG_HOME:-$HOME/.config}/yaas/instances.json"
registered=0
if [ -z "$workspace" ]; then
    if [ -f "$registry" ]; then
        registered=1
    else
        workspace="$HOME/sidequestor"
    fi
fi

sq_ws() {
    if [ "$registered" = 1 ]; then
        "$sq_command" "$@"
    else
        "$sq_command" --workspace "$workspace" "$@"
    fi
}

is_placeholder() {
    case "$1" in
        ''|'<set>'|CHANGE_ME|TODO) return 0 ;;
    esac
    return 1
}

saved_env_value() {
    # First KEY= line wins, as in sq; surrounding quotes are not part of the value.
    saved=$(sed -n "s/^$1=//p" "$env_file" | head -n 1)
    case "$saved" in
        \"*\") saved=${saved#\"}; saved=${saved%\"} ;;
        \'*\') saved=${saved#\'}; saved=${saved%\'} ;;
    esac
    printf '%s' "$saved"
}

seed_slack_app() {
    [ "$slack_supplied" = 1 ] || return 0
    env_file="$workspace/.env"
    [ -f "$env_file" ] || fail "Workspace configuration is missing: $env_file"
    # Check every key before writing any, so a conflict changes nothing.
    missing_keys=""
    for key in SLACK_APP_ID SLACK_CLIENT_ID SLACK_WORKSPACE_NAME SLACK_WORKSPACE_DOMAIN; do
        value=$(slack_value "$key")
        if grep -q "^${key}=" "$env_file"; then
            existing=$(saved_env_value "$key")
            if is_placeholder "$existing"; then
                missing_keys="$missing_keys $key"
            elif [ "$existing" != "$value" ]; then
                fail "Existing $key differs in $env_file; no Slack settings were changed."
            fi
        else
            missing_keys="$missing_keys $key"
        fi
    done
    [ -n "$missing_keys" ] || return 0
    for key in $missing_keys; do
        value=$(slack_value "$key")
        case "$value" in
            *' '*) value="\"$value\"" ;;  # sq and bash both read KEY="two words"
        esac
        if grep -q "^${key}=" "$env_file"; then
            # Replace the empty template line in place (values are validated above).
            temporary=$(mktemp "$env_file.XXXXXX") || fail "Could not update $env_file."
            awk -v key="$key" -v value="$value" '
                !done && index($0, key "=") == 1 { print key "=" value; done = 1; next }
                { print }
            ' "$env_file" > "$temporary" || { rm -f "$temporary"; fail "Could not update $env_file."; }
            chmod 600 "$temporary"
            mv "$temporary" "$env_file"
        else
            if [ -s "$env_file" ] && [ "$(tail -c 1 "$env_file")" != "" ]; then
                printf '\n' >> "$env_file"
            fi
            printf '%s=%s\n' "$key" "$value" >> "$env_file"
        fi
    done
    chmod 600 "$env_file"
    printf 'Slack app details are ready. Browser authorization still happens in sq setup.\n'
}

if [ "$registered" = 1 ]; then
    # sq resolves the saved default; do not create a competing workspace.
    printf 'Using your registered Sidequestor workspace.\n'
else
    if [ ! -f "$workspace/.yaas/instance.json" ]; then
        printf 'Creating your workspace at %s…\n' "$workspace"
        "$sq_command" init "$workspace" || fail "Could not create the workspace."
    else
        printf 'Using your existing workspace at %s.\n' "$workspace"
    fi
    seed_slack_app
fi

if [ "$login_needed" = 1 ]; then
    say ""
    say "The $agent_bin CLI is installed but not signed in. Sidequestor never signs in for you."
    say "Run this in your desktop app's terminal tab (or any terminal), finish the sign-in, then rerun this installer:"
    say ""
    say "    $login_command"
    exit 3
fi

# --- sq setup ----------------------------------------------------------------------
# Flags answer setup's questions. They are prepended to any flags given after --,
# so values with spaces (a Slack workspace name) stay one argument each.
# Flags given after -- win: never add one that the user already answered.
forwarded_slack=0
forwarded_defaults=0
for argument in "$@"; do
    case "$argument" in
        --slack|--no-slack) forwarded_slack=1 ;;
        --accept-defaults) forwarded_defaults=1 ;;
    esac
done
added_flags=0
if [ -n "$agent" ] && [ "$slack_supplied" = 1 ]; then
    [ "$forwarded_defaults" = 1 ] || set -- --accept-defaults "$@"
    [ "$forwarded_slack" = 1 ] || set -- --slack "$@"
    added_flags=1
fi
registered_slack=0
if [ "$registered" = 1 ] && [ "$slack_supplied" = 1 ]; then
    # The registered workspace's path is resolved by sq, so sq seeds the Slack app.
    set -- --slack-app-id "$(slack_value SLACK_APP_ID)" --slack-client-id "$(slack_value SLACK_CLIENT_ID)" \
        --slack-workspace-name "$(slack_value SLACK_WORKSPACE_NAME)" \
        --slack-workspace-domain "$(slack_value SLACK_WORKSPACE_DOMAIN)" "$@"
    registered_slack=1
fi
if [ -n "$agent" ]; then
    set -- --agent "$agent" "$@"
    added_flags=1
fi

if [ "$#" -gt 0 ]; then
    if ! "$sq_command" setup --help 2>/dev/null | grep -q -- '--accept-defaults'; then
        if [ "$added_flags" = 1 ] || [ -n "$slack_app_file" ] || [ "$#" -gt 8 ] || [ "$registered_slack" = 0 ]; then
            fail "This Sidequestor is too old for setup flags. Rerun the installer with --upgrade."
        fi
        # Only the legacy SIDEQUESTOR_INSTALL_SLACK_* variables on a registered workspace:
        # older installers ignored them there, so keep that behaviour.
        say "This Sidequestor is too old to add the Slack app to a registered workspace; sq setup will ask for it."
        set --
    fi
fi

if [ ! -t 0 ] && [ "$#" -eq 0 ]; then
    say "Note: sq setup asks questions. Without a keyboard, pass the answers as flags after --, for example:"
    say "    install.sh --agent codex -- --no-slack --accept-defaults"
fi

sq_ws setup "$@" || fail "Setup is incomplete. Rerun this installer, or sq setup, after resolving the message above."

# --- Start and check -------------------------------------------------------------
sq_ws start || fail "Setup finished, but Sidequestor did not start. Run sq start to see why."
sq_ws doctor || say "sq doctor reported problems above. Sidequestor is running; fix them and run sq doctor again."
# dashboard prints the saved address (normally http://localhost:8877) and opens it.
sq_ws dashboard || fail "Setup finished, but the dashboard did not open. Run sq dashboard."

say ""
say "Sidequestor is running. Find the dashboard address again with: sq dashboard url"
say "Keep it one click away: in Chrome, ⋮ > Cast, save, and share > Install page as app;"
say "in Safari, File > Add to Dock."
say "Recommended next step, guided onboarding in your Slack DM:"
say "    sq onboard --slack"
say "Prefer the terminal? Run: sq onboard --terminal"
say "If a new terminal cannot find sq, run: export PATH=\"\$HOME/.local/bin:\$PATH\""
