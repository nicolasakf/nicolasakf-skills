# Transcript stores and formats

All paths are under `$HOME`. `find_chat.py` encapsulates this; read this file only to debug or extend it.

## Prime Env Harness — `~/.prime-env-harness/sessions/`

- Transcript: `<session-id>.jsonl` (UUIDv7-style id, e.g. `01900000-0000-7000-8000-000000000001`). Also `sessions-archive/` exists.
- Lines: first `{"type":"session","id":…,"cwd":…}`; then `{"type":"message","message":{"role":"user"|"assistant","content":[{"type":"text","text":…}]}}`. Other types (model_change, session_state, tool results) are noise for handoff purposes.
- **Title index:** `<id>.info-cache.json` → `state.acc.name` (display title), `state.acc.first_message`, `state.acc.header.cwd`. This is the fast title search; the `.jsonl` itself carries no title.

## Codex — `~/.codex/`

- **Title index:** `session_index.jsonl` — one JSON per line: `{"id": "0190…", "thread_name": "Refactor auth middleware", "updated_at": …}`. This is the authoritative id→title map.
- Transcripts: `sessions/YYYY/MM/DD/rollout-<timestamp>-<id>.jsonl`; archived chats in `archived_sessions/rollout-…-<id>.jsonl`. The id is in the filename and in line 1 (`session_meta.payload.id`, `.cwd`).
- **Older sessions are zstd-compressed**: most files under `sessions/` are `rollout-…-<id>.jsonl.zst` (only recent ones are plain `.jsonl` on this Mac). Forks look like `rollout-…-<parent-id>_<thread-id>.jsonl`. Read `.zst` with `zstd -d -c <file>` (the finder does this when `zstd` is on PATH). Full-text grep does not see inside `.zst` files — title/id lookup via `session_index.jsonl` still works.
- Custom-title records can also appear inside a *different* session's file (resumed/merged sessions): trust the `sessionId` field, not the filename the record was found in.
- Message lines: `response_item` with `payload.type=="message"`, `payload.role` (`user`/`assistant`/`developer`), `payload.content[]` blocks of `input_text`/`output_text`. `event_msg` lines (`user_message`/`agent_message`, `payload.message`) mirror the same text — de-dupe. Skip `developer`/`system` roles (huge injected prompts).

## Claude Code — `~/.claude/projects/<encoded-cwd>/<sessionId>.jsonl`

- Encoded cwd: path with `/`→`-` (e.g. `-Users-alice-projects-my-app`). Filename is the sessionId (UUID).
- Lines: `{"type":"user"|"assistant","message":{"role":…,"content": <string | blocks>},"sessionId":…,"cwd":…}`. User content may be wrapped in `<command-message>/<command-name>` for slash commands — strip wrappers, keep text. Skip `isSidechain:true` (subagent forks) unless asked.
- **Titles:** `{"type":"custom-title","customTitle":"…","sessionId":…}` records inside the file (there may be several over a session; the finder matches any). No central title index.
- **Fast pseudo-title index:** `~/.claude/history.jsonl` — `{"display":"<prompt text>","timestamp":…,"project":"<cwd>","sessionId":…}` per prompt; the first entry per sessionId is its first prompt. Use it before scanning files (the projects tree is multiple GB).
- Caveat: newest desktop-app transcripts interleave many bookkeeping line types (`api-request`, `queue-operation`, `attachment`, `file-history-snapshot`, …). Only `user`/`assistant`/`custom-title` matter here.

## Cursor — `~/.cursor/`

- Transcripts (current Agent format): `projects/<encoded-workspace>/agent-transcripts/<chatId>/<chatId>.jsonl`. Encoded workspace looks like `Users-alice-projects-my-app` (leading `/` dropped).
- Lines: `{"role":"user"|"assistant","message":{"content":[{"type":"text","text":…},{"type":"tool_use","name":…}]}}`, ending with `{"type":"turn_ended",…}`. User text is wrapped in `<timestamp>…</timestamp><user_query>…</user_query>` — strip both.
- **Titles:** `chats/<workspace-hash>/<chatId>/meta.json` → `{"title": "Debug SQLite lock", "cwd": "…", "createdAtMs":…, "hasConversation":true}`. `chats/<hash>/<chatId>/` may contain only `meta.json` (+ `prompt_history.json`) in newer builds — the readable body is the agent-transcript above.
- Legacy fallback (pre-transcripts or DB-only chats): `~/Library/Application Support/Cursor/User/globalStorage/state.vscdb` (`cursorDiskKV`: `composerData:<id>`, `bubbleId:<id>:<bubbleId>`, ordered by `fullConversationHeadersOnly`) and `workspaceStorage/<hash>/state.vscdb` (`ItemTable`: `composer.composerData.<id>`). Open read-only (`mode=ro`). `find_chat.py read` falls back to these SQLite stores automatically when no `.jsonl` transcript exists.

## Antigravity CLI — `~/.gemini/antigravity-cli/`

- Transcripts: `brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl` (untruncated; preferred) or `transcript.jsonl` (compact, long fields truncated with `truncated_fields`). Override root with `ANTIGRAVITY_APP_DATA_DIR`.
- Lines: `{"type":"USER_INPUT","content":"<USER_REQUEST>\n...\n</USER_REQUEST>\n<ADDITIONAL_METADATA>..."}` (extract `<USER_REQUEST>`, strip `<ADDITIONAL_METADATA>`, `<USER_SETTINGS_CHANGE>`, `<SYSTEM_MESSAGE>`); `{"type":"PLANNER_RESPONSE","content":"...","thinking":"...","tool_calls":[{"name":...}]}` (`content` is visible assistant text; skip `thinking`). Ignore `GENERIC` (tool outputs), `SYSTEM_MESSAGE`, `ERROR_MESSAGE`.
- **Metadata & titles:** `conversation_summaries.db` (SQLite, read-only; `conversation_summaries` table has `title`, `preview`, `workspace_uris`, `last_modified_time`, `parent_conversation_id`, `nesting_depth`; `conversation_parents` lists subagent children), `annotations/<id>.pbtxt` (`title:"..."`, user-edited title), and `history.jsonl` (`conversationId`, `workspace`, `display`).

## Cross-agent notes

- IDs are UUIDs in all five (Prime/Codex are time-ordered UUIDv7-style; Claude/Cursor/Antigravity CLI are v4). An id copied from one agent will not exist in another — search everywhere by default.
- Titles are user- or auto-generated display names; the same words may title several chats. Exact-title matches rank above substring matches; always surface ties.
- `cwd` in the source chat is where the work lives. If you are continuing in a different directory, say so explicitly.
