#!/bin/bash
# Upload only the data ClickHouse doesn't have yet: brand-new session files and
# new entries appended to existing sessions. Safe to run repeatedly (e.g. from
# cron) and safe to run from several machines that all feed the same ClickHouse,
# at different times.
#
# How it decides what to upload (the union of two sets):
#   1. NEW files  -- any local .jsonl whose path is not yet present in the `raw`
#      table is uploaded. This is what makes multi-machine / "copy the sessions
#      over and upload later" work: it does NOT depend on file mtimes, which are
#      meaningless once files are synced between machines (rsync/scp/cp preserve
#      the original, older mtime, so a plain `find -newer` would never see them).
#   2. GROWN files -- files modified since the last successful run *on this
#      machine* (tracked by a marker file) are re-uploaded so appended entries
#      get in. The `raw` table is a ReplacingMergeTree ordered by
#      (sessionId, timestamp, uuid), so rows already present are deduplicated --
#      nothing is duplicated.
#
# On the very first run (no marker, empty/missing table) that union is simply
# everything. Set FORCE=1 to ignore both the marker and the table and re-upload
# every local file.
#
# Note: a row-level timestamp filter is intentionally NOT used, because some
# entries (mode, permission-mode, file-history-snapshot, ai-title, last-prompt)
# have no timestamp and would be lost.
#
# Codex sessions (~/.codex/sessions/**/rollout-*.jsonl) are uploaded too. Their
# format is different, so each rollout is converted on the fly into Claude
# Code-shaped rows (see upload_codex.py) and lands in the same `raw` table,
# where the viewer shows it like any other session. The same two sets apply;
# a rollout counts as "already in ClickHouse" by its file name, which embeds
# the thread id.
#
# Usage:
#   CH_HOST=... CH_PASSWORD=... ./upload_incremental.sh
#   FORCE=1 CH_HOST=... CH_PASSWORD=... ./upload_incremental.sh   # re-upload all

set -euo pipefail

CH_HOST="${CH_HOST:-localhost}"
CH_USER="${CH_USER:-default}"
CH_PASSWORD="${CH_PASSWORD:-}"
MARKER="${MARKER:-$HOME/.claude/.ch_last_upload}"
PROJECTS="${PROJECTS:-$HOME/.claude/projects}"
CODEX_SESSIONS="${CODEX_SESSIONS:-${CODEX_HOME:-$HOME/.codex}/sessions}"
CODEX_INDEX="${CODEX_INDEX:-$(dirname "$CODEX_SESSIONS")/session_index.jsonl}"
FORCE="${FORCE:-}"

# Use a secure (TLS) connection for anything that isn't local. Cloud endpoints
# require it. Override explicitly with CH_SECURE=1 / CH_SECURE=0.
if [ -n "${CH_SECURE:-}" ]; then
    [ "$CH_SECURE" = 1 ] && SECURE=(--secure) || SECURE=()
elif [ "$CH_HOST" = localhost ] || [ "$CH_HOST" = 127.0.0.1 ]; then
    SECURE=()
else
    SECURE=(--secure)
fi

CLIENT=(clickhouse-client --host "$CH_HOST" --user "$CH_USER" "${SECURE[@]}")
export CLICKHOUSE_PASSWORD="$CH_PASSWORD"
client() { "${CLIENT[@]}" "$@"; }

# Fail fast on a real connection problem (so we never confuse "can't connect"
# with "nothing new").
if ! client -q "SELECT 1" >/dev/null 2>&1; then
    echo "ERROR: cannot connect to ClickHouse at '$CH_HOST'." >&2
    echo "Check CH_HOST / CH_USER / CH_PASSWORD (and CH_SECURE for TLS)." >&2
    exit 1
fi

# Capture "now" up front so files changed *during* this run are picked up next
# time by the mtime fast-path.
NEW_MARKER=$(mktemp)
trap 'rm -f "$NEW_MARKER"' EXIT

# Local session files: Claude Code transcripts, plus Codex rollouts if present.
list_claude() {
    [ -d "$PROJECTS" ] || return 0
    find "$PROJECTS" -name '*.jsonl' "$@"
}

# Build the set of files to upload.
declare -A PICK=() IN_CH_CODEX=()

if [ -n "$FORCE" ]; then
    # Everything, regardless of marker or what's already loaded.
    while IFS= read -r f; do PICK["$f"]=1; done < <(list_claude)
else
    # 1. Locally-changed files (appended entries) -- cheap mtime fast-path.
    if [ -f "$MARKER" ]; then
        while IFS= read -r f; do PICK["$f"]=1; done < <(list_claude -newer "$MARKER")
    fi

    # 2. Files ClickHouse doesn't have yet, by path. This is mtime-independent,
    #    so it catches new sessions copied from other machines and anything an
    #    earlier run missed. (Missing table -> empty set -> upload everything.)
    #    Codex rollouts are stored under a rewritten path (see upload_codex.py), so
    #    they are matched by file name instead; it embeds the unique thread id.
    declare -A IN_CH=()
    while IFS= read -r p; do
        [ -n "$p" ] || continue
        IN_CH["$p"]=1
        case "$p" in */rollout-*.jsonl) IN_CH_CODEX["${p##*/}"]=1 ;; esac
    done < <(client -q "
        SELECT DISTINCT path FROM claude_code.raw FINAL
        WHERE path NOT LIKE '%/rollout-%.jsonl' OR data.subtype::String = 'session_start'
        FORMAT TSVRaw" 2>/dev/null || true)

    while IFS= read -r f; do
        [ -n "${IN_CH["$f"]:-}" ] || PICK["$f"]=1
    done < <(list_claude)
fi

FILES=("${!PICK[@]}")

# Read a batch of files and insert; ReplacingMergeTree deduplicates any overlap.
# Files are read line by line (JSONL) rather than with JSONAsString, so a corrupt
# line (e.g. a truncated write glued to the next entry) is simply skipped by
# isValidJSON instead of desyncing the JSON parser and failing the whole batch.
upload_batch() {
    local arr="$1"
    [ -z "$arr" ] && return 0
    arr="[${arr%,}]"
    clickhouse-local -q "
        SELECT _path AS path, line AS data
        FROM file({files:Array(String)}, 'LineAsString')
        WHERE isValidJSON(line)
        FORMAT Native
    " --param_files="$arr" \
    | client -q "INSERT INTO claude_code.raw FORMAT Native"
}

# Pass the paths in byte-bounded batches. The whole list cannot go in one
# argument: Linux caps a single argv entry at 128 KiB (MAX_ARG_STRLEN),
# regardless of the larger ARG_MAX total -- exceeding it makes clickhouse-local
# fail to start, which surfaces downstream as "No data to insert".
MAX_ARG="${MAX_ARG:-98304}"   # 96 KiB, safely under the 128 KiB single-arg limit
if [ "${#FILES[@]}" -gt 0 ]; then
    echo "Uploading ${#FILES[@]} new/changed Claude Code session file(s)..."
    buf=""
    for f in "${FILES[@]}"; do
        item="'${f//\'/\\\'}',"
        if [ "$(( ${#buf} + ${#item} ))" -gt "$MAX_ARG" ]; then
            upload_batch "$buf"
            buf=""
        fi
        buf+="$item"
    done
    upload_batch "$buf"
fi

# Resolve Codex threads before applying the same new/changed file checks. A
# revert can leave several rollout files with the same thread id on disk.
if [ -d "$CODEX_SESSIONS" ]; then
    printf '%s\n' "${!IN_CH_CODEX[@]}" | python3 "$(dirname "$0")/upload_codex.py" \
        "$CODEX_SESSIONS" "$CODEX_INDEX" "$MARKER" "$FORCE" "${CLIENT[@]}"
fi

# Commit the marker only after a successful upload.
mkdir -p "$(dirname "$MARKER")"
mv -f "$NEW_MARKER" "$MARKER"
trap - EXIT
echo "Up to date. Marker updated: $MARKER"
