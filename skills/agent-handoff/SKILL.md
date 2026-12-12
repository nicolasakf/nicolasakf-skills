---
name: agent-handoff
description: Find and read a conversation from another coding agent (Prime Env Harness, Codex, Claude Code, Cursor, or Antigravity CLI) given a chat ID or chat title, then continue that work here. Use when the user pastes/copies an ID or title from one agent and invokes this skill (e.g. /agent-handoff <id-or-title>), or asks to switch context, resume, pick up, or carry on a chat from Prime/Codex/Claude Code/Cursor/Antigravity CLI, or asks "find/read that conversation".
compatibility: macOS local machine. Uses scripts/find_chat.py (Python 3 stdlib only; ripgrep/grep used opportunistically for fast full-text search). No network, no installs.
license: MIT
---

# Agent Handoff — read a chat from another coding agent

Use case: the user worked in Agent A, copies that chat's **ID or title**, pastes it here (Agent B), and wants to carry on. Your job: find the transcript locally, read it, reconstruct state, and continue. Do not ask the user to paste the conversation if it is on disk.

Agents covered: **Prime Env Harness, Codex, Claude Code, Cursor, Antigravity CLI**. Storage paths and formats are in `references/transcript-formats.md` (read it only if the script fails or you must debug a format).

## 1. Find first — search before reading bodies

Run the bundled finder (resolve `<skill-dir>` from this file's location):

```bash
python3 <skill-dir>/scripts/find_chat.py search "<id-or-title>"
python3 <skill-dir>/scripts/find_chat.py search "<words>" --agent codex   # narrow to one agent
python3 <skill-dir>/scripts/find_chat.py list -n 10                        # browse recent chats
```

Search order is exact ID → ID prefix → index title → title/first-prompt → full-text fallback. It prints ranked candidates (agent, id, title, cwd, first prompt, file). **Show the user the candidates if more than one plausible match.** Pick the top hit yourself only when it is an exact ID match or the only hit. Never guess between near-ties — ask.

The argument may be `agent:<id-or-title>` (e.g. `codex:01900000…`, `claude:Fix auth token refresh`) to force one agent. A bare path to a `.jsonl` file also works.

## 2. Read the conversation

```bash
python3 <skill-dir>/scripts/find_chat.py read <agent>:<id>                 # whole conversation
python3 <skill-dir>/scripts/find_chat.py read <agent>:<id> --last 30        # last N turns
python3 <skill-dir>/scripts/find_chat.py read <agent>:<id> --from-turn 41 --to-turn 70
python3 <skill-dir>/scripts/find_chat.py read <agent>:<id> --out /tmp/handoff.md
```

- Default output is already cleaned: user/assistant text only, tool calls collapsed to `[tools: Name, …]`, system/developer prompts and tool payloads removed. `--include-tools` keeps tool names; payloads are never dumped. Do not re-add raw transcript JSON to context.
- **Caps:** if the chat is long, do not silently truncate. State the cap you will use and why (e.g. "1,240 turns — I'll read the first prompt, last 30 turns, and skim the middle headings"), then paginate with `--from-turn/--to-turn`. Prefer `--out <file>` + chunked reads for very long chats.
- Exit code 3 = multiple matches (re-run with `agent:id` or `--force-first`); exit 4 = index-only hit with no transcript file or readable SQLite bubbles.

## 3. Reconstruct and report state before continuing

After reading, give the user a short handoff brief, then continue the work:

1. **Goal** stated in the original chat (own words, one or two lines).
2. **Done** — what was completed, with file paths / branch / PRs if named.
3. **Open** — pending tasks, blockers, last unanswered question.
4. **Decisions & constraints** the previous agent agreed with the user (names, caps, explicit "don't do X").
5. **Current directory** (`cwd`) — note if it differs from your current cwd, and `cd`/work there if the task continues there.

Then ask or proceed: if the original chat ended mid-task with an obvious next step, do it; if it ended with a question to the user, re-ask it (it is now yours). Verify a couple of load-bearing claims against the current repo (files exist, branch/state) instead of trusting a stale transcript blindly — chats go stale.

## Rules

- **Read-only.** Never edit, rename, archive, or delete another agent's transcript/index files to "import" a chat. Continuing the work happens in your own session.
- **No secrets.** Transcripts can contain credentials, tokens, or private data. Never quote or copy them into your reply, summaries, or new files. If a turn looks secret-bearing, refer to it generically ("the turn where they pasted an API key").
- **Only the target conversation.** Don't load other chats' bodies while searching; candidate metadata (id/title/first prompt) beyond the match should not be quoted at length.
- If nothing matches: report which agents/stores were searched (see references), try `--full-text` wording variants (a distinctive word from the title), and offer `list` so the user can pick. Do not invent a conversation.

## Invocation notes (per agent)

- Prime Env Harness: `/skill:agent-handoff <id-or-title>`
- Claude Code: `/agent-handoff <id-or-title>`
- Codex: mention `$agent-handoff <id-or-title>`
- Cursor: `/agent-handoff <id-or-title>` in chat
- Antigravity CLI: `/agent-handoff <id-or-title>`

Install the skill in your agent's skills directory (for example `~/.agents/skills/agent-handoff/` for Codex and Antigravity CLI, or mirrored into `~/.claude/skills/`, `~/.cursor/skills/`, and Prime).
