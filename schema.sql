-- Schema for Claude Code session analytics
-- One table of raw JSON, made fast two ways:
--   1. JSON type hints -- the plain scalar fields (sessionId, type, token
--      counts, ...) are declared with concrete types inside the JSON column, so
--      they are stored as native typed subcolumns. No separate materialized
--      column is needed for a simple "data.x::Type" -- the hint already gives
--      typed, columnar storage.
--   2. Materialized columns -- only for values that need real computation from
--      data.message.content (a Dynamic that is a String or an Array): the
--      content-derived flags, the searchable text, the first-question text,
--      the project (parsed from path), etc. These let interactive queries
--      avoid scanning the multi-GB content on every request.
-- Both are computed on INSERT; you still only insert (path, data).
--
-- Step 1: Create the table:
--   clickhouse-client < schema.sql
--   (Needs a recent ClickHouse: the text index is a production feature, governed
--    by the enable_full_text_index setting which is on by default. On older
--    versions it was allow_experimental_full_text_index and had to be set first.)
--
-- Step 2: Load data (see upload_incremental.sh for repeated/incremental loads):
--   clickhouse-local -q "SELECT _path AS path, json AS data FROM file('$HOME/.claude/projects/*/*.jsonl', 'JSONAsString') WHERE isValidJSON(json) SETTINGS input_format_allow_errors_ratio=0.1 FORMAT Native" | clickhouse-client -q "INSERT INTO claude_code.raw FORMAT Native"

CREATE DATABASE IF NOT EXISTS claude_code;

CREATE TABLE IF NOT EXISTS claude_code.raw
(
    path String,

    -- JSON with type hints: these paths get native typed, columnar storage.
    data JSON(
        sessionId String,
        uuid String,
        parentUuid String,
        type LowCardinality(String),
        subtype LowCardinality(String),
        isMeta Bool,
        gitBranch String,
        summary String,
        durationMs UInt32,
        version String,
        message.model LowCardinality(String),
        message.usage.input_tokens UInt64,
        message.usage.output_tokens UInt64,
        message.usage.cache_read_input_tokens UInt64,
        message.usage.cache_creation_input_tokens UInt64
    ),

    -- Computed columns (NOT plain type casts) -- these earn their keep by
    -- avoiding repeated work or, crucially, reads of data.message.content.
    -- message.content is a Dynamic (String or Array), so array access uses the
    -- content[].field idiom (NOT ::Array(JSON), which throws on string-valued
    -- rows during INSERT) and string access is guarded by dynamicType()='String'.
    project      LowCardinality(String)  MATERIALIZED replaceAll(replaceRegexpOne(path, '.*/projects/([^/]+)/.*', '\\1'), '-', '/'),
    ts           Nullable(DateTime64(3)) MATERIALIZED parseDateTime64BestEffortOrNull(data.timestamp::String),
    content_kind LowCardinality(String)  MATERIALIZED dynamicType(data.message.content),
    user_text    String MATERIALIZED if(data.type::String = 'user' AND dynamicType(data.message.content) = 'String', data.message.content::String, ''),
    is_root_user UInt8  MATERIALIZED data.type::String = 'user' AND data.parentUuid::String = '',
    root_text    String MATERIALIZED if(data.type::String = 'user' AND data.parentUuid::String = '', multiIf(dynamicType(data.message.content) = 'String', data.message.content::String, toJSONString(data.message.content)), ''),
    is_plan      UInt8  MATERIALIZED data.type::String = 'assistant' AND has(arrayMap(x -> x::String, data.message.content[].name), 'EnterPlanMode'),
    is_approved  UInt8  MATERIALIZED data.type::String = 'user' AND arrayExists((t, e) -> t::String = 'tool_result' AND (e::String = 'false' OR e::String = ''), data.message.content[].type, data.message.content[].is_error),
    is_rejected  UInt8  MATERIALIZED data.type::String = 'user' AND arrayExists((t, e, c) -> t::String = 'tool_result' AND e::String = 'true' AND c::String LIKE '%tool use was rejected%', data.message.content[].type, data.message.content[].is_error, data.message.content[].content),

    -- The AskUserQuestion answers live under data.toolUseResult.answers, but that
    -- object is keyed by the (arbitrary) question text, so it lands in the JSON
    -- type as dynamic paths that no typed subcolumn access (data.toolUseResult.answers)
    -- can read back -- only a full data.^toolUseResult reconstruction retrieves it.
    -- Doing that reconstruction in the transcript query is what made it slow: the ^
    -- operator opens every toolUseResult subcolumn stream (file contents, patches,
    -- tool stdout, ...) for every row in the session, so a ~900-row session read
    -- 30+ MiB across many streams and took ~6s warm / much longer cold. The viewer
    -- needs nothing from toolUseResult except these answers (tool output text is
    -- already served by the toolUseResult.content/stdout/stderr scalar subcolumns),
    -- so materialize just the answers object as one compact String at INSERT (the
    -- reconstruction runs once, in memory, per row -- the same pattern search_text
    -- already uses for content). The transcript read then touches one flat column.
    -- '' when the row has no answers (JSONExtractRaw returns '' for a missing key).
    tool_result_answers String MATERIALIZED JSONExtractRaw(toJSONString(data.^toolUseResult), 'answers'),

    -- Lines added/removed per row (summed across the row's Edit/Write tool calls),
    -- so the session list sums small typed columns instead of ARRAY JOINing the
    -- content on every load.
    lines_added   UInt32 MATERIALIZED
        arraySum(arrayMap((t, n, s) -> if(t::String = 'tool_use' AND n::String = 'Edit' AND s::String != '', countSubstrings(s::String, '\n') + 1, 0), data.message.content[].type, data.message.content[].name, data.message.content[].input.new_string))
      + arraySum(arrayMap((t, n, c) -> if(t::String = 'tool_use' AND n::String = 'Write' AND c::String != '', countSubstrings(c::String, '\n') + 1, 0), data.message.content[].type, data.message.content[].name, data.message.content[].input.content)),
    lines_removed UInt32 MATERIALIZED
        arraySum(arrayMap((t, n, o) -> if(t::String = 'tool_use' AND n::String = 'Edit' AND o::String != '', countSubstrings(o::String, '\n') + 1, 0), data.message.content[].type, data.message.content[].name, data.message.content[].input.old_string)),

    -- Lowercased, concatenated searchable text + an ngram text index, so
    -- substring search (search_text LIKE '%term%') prunes granules instead of
    -- scanning every row's content. To benefit at query time:
    --   * keep enable_full_text_index on (production, on by default),
    --   * match the lowercased term, and
    --   * reference search_text only in WHERE, never in SELECT (else the whole
    --     column is read and the index is bypassed).
    -- Tradeoffs: search_text roughly triples on-disk size and makes merges
    -- heavier (each merge rebuilds the index); ngram pruning is strong only for
    -- terms with rare character sequences.
    search_text String MATERIALIZED lower(toString(data.message.content) || ' ' || data.toolUseResult.content::String || ' ' || data.toolUseResult.stdout::String || ' ' || data.toolUseResult.stderr::String || ' ' || data.summary::String),
    INDEX idx_search search_text TYPE text(tokenizer = 'ngrams') GRANULARITY 1
)
-- ReplacingMergeTree collapses rows with equal ORDER BY keys, but only when the
-- parts holding them are merged. The incremental upload re-sends grown sessions
-- whole, so duplicate rows live in separate parts until the next background
-- merge. Interactive queries that aggregate (sums, counts) or list rows must add
-- FINAL to dedup at read time -- otherwise un-merged duplicates double-count
-- tokens/lines/messages and render duplicate transcript rows. Codex rollbacks
-- replace discarded rows with empty codex_removed records. Use FINAL for search
-- too, so the discarded text stops matching immediately.
-- On ClickHouse Cloud this becomes SharedReplacingMergeTree, which supports FINAL.
ENGINE = ReplacingMergeTree
ORDER BY (data.sessionId::String, data.timestamp::String, data.uuid::String);
