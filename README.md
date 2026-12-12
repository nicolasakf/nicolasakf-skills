# nicolasakf-skills

Agent Skills for searching and handing off local chat history across coding agents.

## Skills

| Skill | Purpose |
| --- | --- |
| [`agent-chat-search`](skills/agent-chat-search/SKILL.md) | Search local chat history across coding agents by topic, keywords, error messages, or remembered phrases. Emits ranked metadata with 200-char match snippets, `--evidence` (with optional `--context N`), and an explicit coverage report. |
| [`agent-handoff`](skills/agent-handoff/SKILL.md) | Find a conversation by chat ID or title, read a clean paginated transcript (no raw JSONL or tool payload dumps), reconstruct state, and continue the work in your current agent. |

## Supported agents (local stores, macOS)

- **Prime Env Harness** (`~/.prime-env-harness/sessions/` and `sessions-archive/`)
- **Codex** (`~/.codex/sessions/`, `archived_sessions/`, `session_index.jsonl`, including `.jsonl.zst`)
- **Claude Code** (`~/.claude/projects/`, `history.jsonl`)
- **Cursor** (`~/.cursor/projects/`, `~/.cursor/chats/`, and `~/Library/Application Support/Cursor/User/{globalStorage,workspaceStorage/*}/state.vscdb`)
- **Antigravity CLI** (`~/.gemini/antigravity-cli/brain/`, `conversation_summaries.db`, `annotations/`, `history.jsonl`)

## Requirements

- Python 3.9+ (stdlib only — no pip packages required)
- `rg` (ripgrep) optional, used automatically for fast single-pass transcript search
- `zstd` required only for compressed Codex `.jsonl.zst` transcripts

## Installation

Copy both skill folders (`skills/agent-chat-search` and `skills/agent-handoff`) into your agent's skills directory (for example `~/.agents/skills/`, `~/.claude/skills/`, or `~/.cursor/skills/`). Note that `agent-chat-search` imports the shared catalog helpers from `agent-handoff`, so install both together.
