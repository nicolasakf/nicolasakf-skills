#!/usr/bin/env python3
"""Rank local coding-agent chats by the text the user could see."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import unicodedata

# Use the same catalog and transcript helpers as agent-handoff. Prime may
# discover this skill from Unity even when it has no local mirror of handoff.
sys.dont_write_bytecode = True
for skills in (Path(__file__).resolve().parents[2], Path.home() / ".agents/skills"):
    handoff = skills / "agent-handoff/scripts"
    if (handoff / "find_chat.py").is_file():
        sys.path.insert(0, str(handoff))
        break
else:
    sys.exit("Could not locate the agent-handoff skill in the local or Unity skills folder.")

import find_chat as history

WORDS = re.compile(r"\w+")
AGENTS = history.AGENTS
CURSOR_WRAPPER = re.compile(r"^<timestamp>.*?</timestamp>\s*|^<user_query>\s*|\s*</user_query>$", re.S)
GENERATED = re.compile(
    r"<(system-reminder|local-command-stdout|local-command-caveat|environment_context)>"
    r".*?</\1>",
    re.S,
)
ANTIGRAVITY_DIR = history.ANTIGRAVITY_DIR
GLOBAL_CURSOR = history.CURSOR_GLOBAL
SNIPPET_LIMIT = 200

# Match the top-level format markers cheaply before decoding large tool records.
# These patterns intentionally allow whitespace and key order differences.
RECORD_MARKERS = {
    "prime": re.compile(rb'"type"\s*:\s*"(?:session|message)"'),
    "codex": re.compile(rb'"type"\s*:\s*"(?:session_meta|message|user_message|agent_message)"'),
    "claude": re.compile(rb'"type"\s*:\s*"(?:user|assistant|custom-title)"'),
    "cursor": re.compile(rb'"role"\s*:\s*"(?:user|assistant)"'),
    "antigravity": re.compile(rb'"type"\s*:\s*"(?:USER_INPUT|PLANNER_RESPONSE)"'),
}
META_MARKERS = {
    "prime": re.compile(rb'"type"\s*:\s*"session"'),
    "codex": re.compile(rb'"type"\s*:\s*"session_meta"'),
    "claude": re.compile(rb'"type"\s*:\s*"custom-title"'),
}
SAFE_ASCII_TOKEN = re.compile(r"[a-z0-9]+(?:[_-]+[a-z0-9]+)*")
RG_ERR_PATH = re.compile(r"^rg:\s+(.+?):\s*(.*)$")
FILE_WORKERS = min(8, max(2, os.cpu_count() or 4))


def normalized(text):
    if not isinstance(text, str):
        return ""
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def literal_match(text):
    left = r"(?<!\w)" if WORDS.match(text) else ""
    right = r"(?!\w)" if WORDS.fullmatch(text[-1]) else ""
    return text, re.compile(left + re.escape(text) + right)


def contains(text, literal):
    needle, pattern = literal
    return needle in text and pattern.search(text) is not None


def matching(text, queries):
    text = normalized(text)
    if not text:
        return 0
    score = 0
    for phrase, terms in queries:
        if contains(text, phrase):
            return 2
        if terms and all(contains(text, term) for term in terms):
            score = 1
    return score


def make_snippet(text, queries, limit=SNIPPET_LIMIT):
    clean = " ".join((text or "").split())
    if not clean or len(clean) <= limit:
        return clean
    span = None
    for (needle, _), terms in queries:
        m = re.search(re.escape(needle), clean, re.I)
        if m:
            span = m.span()
            break
        if terms:
            for term_needle, _ in terms:
                m = re.search(re.escape(term_needle), clean, re.I)
                if m:
                    span = m.span()
                    break
            if span:
                break
    if not span:
        return clean[: max(1, limit - 1)].rstrip() + "…"
    mid = (span[0] + span[1]) // 2
    half = limit // 2
    start = max(0, mid - half)
    end = start + limit
    if end > len(clean):
        end = len(clean)
        start = max(0, end - limit)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    inner_limit = max(1, limit - len(prefix) - len(suffix))
    if end - start > inner_limit:
        if prefix and suffix:
            trim = (end - start) - inner_limit
            start += trim // 2
            end = start + inner_limit
        elif prefix:
            start = end - inner_limit
        else:
            end = start + inner_limit
    return prefix + clean[start:end].strip() + suffix


def visible_text(content):
    if isinstance(content, list):
        content = [
            block for block in content
            if isinstance(block, str) or (
                isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text")
            )
        ]
    if isinstance(content, (str, list)):
        return GENERATED.sub("", history.extract_text(content)).strip()
    return ""


def build_prefilter(normalized_queries):
    """Build lossless ASCII prefilter tokens/regex, or None if unsafe."""
    token_groups = []
    rg_parts = []
    for query in normalized_queries:
        if not query.isascii():
            return None
        tokens = list(dict.fromkeys(SAFE_ASCII_TOKEN.findall(query)))
        if not tokens:
            return None
        tokens.sort(key=len, reverse=True)
        token_groups.append(tuple(tokens))
        if len(tokens) == 1:
            rg_parts.append(re.escape(tokens[0]))
        else:
            a, b = re.escape(tokens[0]), re.escape(tokens[1])
            rg_parts.append(f"{a}.*{b}")
            rg_parts.append(f"{b}.*{a}")
    str_groups = tuple(token_groups)
    byte_groups = tuple(tuple(tok.encode("ascii") for tok in group) for group in token_groups)
    rg_pattern = "|".join(dict.fromkeys(rg_parts))
    return rg_pattern, byte_groups, str_groups


def bytes_may_match(raw, byte_groups):
    low = raw.lower()
    return any(all(tok in low for tok in group) for group in byte_groups)


def str_may_match(raw, str_groups):
    low = raw.lower()
    return any(all(tok in low for tok in group) for group in str_groups)


def rg_stream(roots, rg_pattern, by_path, queries, byte_groups, codex_state, skipped_by_agent, compressed=False):
    """Stream matching JSONL lines via ripgrep directly into Chat objects.

    Returns (ok, errored_paths). When ok is False, callers fall back to Python scanning.
    """
    rg = shutil.which("rg")
    if not rg or not rg_pattern or not roots:
        return False, set()
    existing = []
    for root in roots:
        try:
            if root.is_dir():
                existing.append(str(root))
        except OSError:
            return False, set()
    if not existing:
        return True, set()
    cmd = [
        rg, "--no-config", "--no-ignore", "--hidden", "--text",
        "--color", "never", "--no-line-number", "--with-filename", "--null",
        "-i",
    ]
    if compressed:
        cmd.append("-z")
    cmd.extend(["-e", rg_pattern, "--", *existing])
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        return False, set()

    stderr_chunks = []

    def drain_stderr():
        stderr_chunks.append(proc.stderr.read())

    err_thread = threading.Thread(target=drain_stderr, daemon=True)
    err_thread.start()
    try:
        for raw in proc.stdout:
            sep = raw.find(b"\x00")
            if sep < 0:
                continue
            path_str = os.fsdecode(raw[:sep])
            chat = by_path.get(path_str)
            if chat is None:
                continue
            line = raw[sep + 1:]
            if not RECORD_MARKERS[chat.agent].search(line):
                continue
            if byte_groups is not None and not bytes_may_match(line, byte_groups):
                continue
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeError):
                skipped_by_agent[chat.agent]["malformed transcript records"] += 1
                continue
            if not isinstance(entry, dict):
                continue
            if chat.agent == "codex":
                mirror, has_msg = codex_state.get(chat.id) or (
                    Chat("codex", chat.id, "", "", chat.path, chat.updated), False,
                )
                has_msg = process_entry(chat, entry, queries, False, mirror, has_msg)
                codex_state[chat.id] = (mirror, has_msg)
            else:
                process_entry(chat, entry, queries, False)
    finally:
        proc.stdout.close()
        rc = proc.wait()
        err_thread.join()
        proc.stderr.close()

    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    errored = set()
    if rc not in (0, 1):
        current_path = None
        current_broken_pipe = False
        unparsed_error = False
        for line in stderr_text.splitlines():
            m = RG_ERR_PATH.match(line)
            if m:
                if current_path and not current_broken_pipe:
                    errored.add(current_path)
                current_path = m.group(1)
                current_broken_pipe = "Broken pipe" in m.group(2)
            elif current_path:
                if "Broken pipe" in line:
                    current_broken_pipe = True
            elif line.strip():
                unparsed_error = True
        if current_path and not current_broken_pipe:
            errored.add(current_path)
        if unparsed_error or (not errored and stderr_text.strip() and "Broken pipe" not in stderr_text):
            return False, set()
    return True, errored


def records(lines, marker, skipped, meta_marker=None, byte_groups=None):
    for line in lines:
        if not marker.search(line):
            continue
        if byte_groups is not None and not (meta_marker and meta_marker.search(line)):
            if not bytes_may_match(line, byte_groups):
                continue
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            skipped["malformed transcript records"] += 1
            continue
        if isinstance(record, dict):
            yield record


def transcript(path, agent, skipped, byte_groups=None):
    marker = RECORD_MARKERS[agent]
    meta_marker = META_MARKERS.get(agent)
    if not path.name.endswith(".zst"):
        with path.open("rb") as source:
            yield from records(source, marker, skipped, meta_marker, byte_groups)
        return
    with subprocess.Popen(
        ["zstd", "-dcq", "--", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as process:
        yield from records(process.stdout, marker, skipped, meta_marker, byte_groups)
        if process.wait():
            raise OSError("zstd could not decode the transcript")


@dataclass
class Chat:
    agent: str
    id: str
    title: str
    cwd: str
    path: Path
    updated: float
    matches: Counter = field(default_factory=Counter)
    snippet: str = ""
    snippet_rank: tuple = (-1, -1)
    turns: list = field(default_factory=list)

    @property
    def key(self):
        return f"{self.agent}:{self.id}"

    def add_message(self, role, text, queries, evidence, record_turns=False):
        if role not in ("user", "assistant"):
            return
        score = matching(text, queries)
        if record_turns and text:
            self.turns.append((role, text, bool(score)))
        if score:
            self.matches[role, score] += 1
            rank = (1 if role == "user" else 0, score)
            if rank > self.snippet_rank:
                self.snippet_rank = rank
                self.snippet = make_snippet(text, queries)
            if evidence and not record_turns:
                emit({"chat": self.key, "role": role, "source": str(self.path), "text": text})

    def emit_context_evidence(self, context):
        hit_indices = [i for i, (_, _, hit) in enumerate(self.turns) if hit]
        if not hit_indices:
            return
        selected = set()
        total = len(self.turns)
        for idx in hit_indices:
            for j in range(max(0, idx - context), min(total, idx + context + 1)):
                selected.add(j)
        for j in sorted(selected):
            role, text, hit = self.turns[j]
            emit({
                "chat": self.key,
                "turn": j + 1,
                "role": role,
                "match": hit,
                "source": str(self.path),
                "text": text,
            })

    def result(self, queries):
        title_score = matching(self.title, queries)
        user_phrase = self.matches["user", 2]
        assistant_phrase = self.matches["assistant", 2]
        total = sum(self.matches.values())
        if total or title_score:
            rank = (bool(user_phrase), bool(assistant_phrase), bool(total), title_score, total, self.updated)
            result = {
                "chat": self.key,
                "title": self.title,
                "updated": datetime.fromtimestamp(self.updated, timezone.utc).isoformat() if self.updated else None,
                "cwd": self.cwd,
                "source": str(self.path) if self.path else None,
                "message_matches": total,
                "roles": sorted({role for role, _ in self.matches}),
                "title_match": bool(title_score),
                "snippet": self.snippet or None,
            }
            return rank, result


def process_entry(chat, entry, queries, evidence, codex_mirror=None, codex_messages=False, record_turns=False):
    kind = entry.get("type")
    message = entry.get("message") or {}
    if chat.agent == "prime":
        if kind == "session":
            chat.cwd = entry.get("cwd") or chat.cwd
        if kind != "message":
            return codex_messages
        role = message.get("role")
    elif chat.agent == "codex":
        message = entry.get("payload") or {}
        if kind == "session_meta":
            chat.cwd = message.get("cwd") or chat.cwd
        if kind == "event_msg" and message.get("type") in ("user_message", "agent_message"):
            if codex_messages or codex_mirror is None:
                return codex_messages
            role = "user" if message["type"] == "user_message" else "assistant"
            text = visible_text(message.get("message"))
            codex_mirror.add_message(role, text, queries, False, record_turns=record_turns)
            return codex_messages
        if kind != "response_item" or message.get("type") != "message":
            return codex_messages
        role = message.get("role")
    elif chat.agent == "claude":
        if kind == "custom-title" and entry.get("sessionId") == chat.id:
            chat.title = entry.get("customTitle") or chat.title
        if kind not in ("user", "assistant") or entry.get("isSidechain") or entry.get("isMeta"):
            return codex_messages
        chat.cwd = entry.get("cwd") or chat.cwd
        role = message.get("role") or kind
    elif chat.agent == "antigravity":
        if kind == "USER_INPUT":
            role = "user"
            text = visible_text(history.clean_antigravity_user(entry.get("content")))
        elif kind == "PLANNER_RESPONSE":
            role = "assistant"
            text = visible_text(entry.get("content"))
        else:
            return codex_messages
        chat.add_message(role, text, queries, evidence, record_turns=record_turns)
        return codex_messages
    else:
        role = entry.get("role")
    if role not in ("user", "assistant"):
        return codex_messages
    text = visible_text(message.get("content"))
    if chat.agent == "codex" and text:
        codex_messages = True
    elif chat.agent == "claude" and role == "user":
        text = history.strip_claude_wrappers(text)
    elif chat.agent == "cursor":
        text = CURSOR_WRAPPER.sub("", text).strip()
    chat.add_message(role, text, queries, evidence, record_turns=record_turns)
    return codex_messages


def read_file(chat, queries, evidence, skipped, byte_groups=None, context=0):
    record_turns = bool(evidence and context > 0)
    codex_mirror = Chat(chat.agent, chat.id, "", "", chat.path, chat.updated) if chat.agent == "codex" else None
    codex_messages = False
    for entry in transcript(chat.path, chat.agent, skipped, None if record_turns else byte_groups):
        codex_messages = process_entry(
            chat, entry, queries, evidence, codex_mirror, codex_messages, record_turns=record_turns,
        )
    if chat.agent == "codex" and not codex_messages and codex_mirror is not None:
        chat.matches = codex_mirror.matches
        chat.snippet = codex_mirror.snippet
        chat.snippet_rank = codex_mirror.snippet_rank
        if record_turns:
            chat.turns = codex_mirror.turns
            chat.emit_context_evidence(context)
        elif evidence and chat.matches:
            for entry in transcript(chat.path, "codex", skipped, byte_groups):
                payload = entry.get("payload") or {}
                roles = {"user_message": "user", "agent_message": "assistant"}
                if entry.get("type") == "event_msg" and payload.get("type") in roles:
                    role = roles[payload["type"]]
                    text = visible_text(payload.get("message"))
                    if matching(text, queries):
                        emit({"chat": chat.key, "role": role, "source": str(chat.path), "text": text})
    elif record_turns:
        chat.emit_context_evidence(context)


def enrich_chat_metadata(chats):
    """Fill cwd/custom-title for chats that matched via single-pass rg streaming."""
    claude_need_title = []
    for chat in chats:
        if not chat.path or not chat.path.is_file():
            continue
        if chat.agent == "prime" and not chat.cwd:
            try:
                with chat.path.open("rb") as f:
                    for _ in range(5):
                        line = f.readline()
                        if not line:
                            break
                        if META_MARKERS["prime"].search(line):
                            rec = json.loads(line)
                            if isinstance(rec, dict) and rec.get("type") == "session":
                                chat.cwd = rec.get("cwd") or chat.cwd
                                break
            except (OSError, ValueError, UnicodeError):
                pass
        elif chat.agent == "codex" and not chat.cwd:
            try:
                if chat.path.suffix == ".zst":
                    proc = subprocess.Popen(
                        ["zstd", "-dcq", "--", str(chat.path)],
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    )
                    try:
                        for _ in range(5):
                            line = proc.stdout.readline()
                            if not line:
                                break
                            if META_MARKERS["codex"].search(line):
                                rec = json.loads(line)
                                if isinstance(rec, dict) and rec.get("type") == "session_meta":
                                    chat.cwd = (rec.get("payload") or {}).get("cwd") or chat.cwd
                                    break
                    finally:
                        proc.stdout.close()
                        proc.terminate()
                        proc.wait()
                else:
                    with chat.path.open("rb") as f:
                        for _ in range(5):
                            line = f.readline()
                            if not line:
                                break
                            if META_MARKERS["codex"].search(line):
                                rec = json.loads(line)
                                if isinstance(rec, dict) and rec.get("type") == "session_meta":
                                    chat.cwd = (rec.get("payload") or {}).get("cwd") or chat.cwd
                                    break
            except (OSError, ValueError, UnicodeError):
                pass
        elif chat.agent == "claude" and not chat.title:
            claude_need_title.append(chat)

    if claude_need_title:
        by_path = {str(c.path): c for c in claude_need_title}
        rg = shutil.which("rg")
        if rg:
            try:
                proc = subprocess.run(
                    [rg, "--no-config", "--no-ignore", "--hidden", "--text", "--color", "never",
                     "--no-line-number", "--with-filename", "--null", "-F", '"custom-title"',
                     "--", *by_path.keys()],
                    capture_output=True,
                )
                for raw in proc.stdout.splitlines():
                    sep = raw.find(b"\x00")
                    if sep < 0:
                        continue
                    chat = by_path.get(os.fsdecode(raw[:sep]))
                    if not chat:
                        continue
                    try:
                        rec = json.loads(raw[sep + 1:])
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(rec, dict) and rec.get("type") == "custom-title" and rec.get("sessionId") == chat.id:
                        chat.title = rec.get("customTitle") or chat.title
                return
            except OSError:
                pass
        for chat in claude_need_title:
            try:
                with chat.path.open("rb") as f:
                    for line in f:
                        if META_MARKERS["claude"].search(line):
                            rec = json.loads(line)
                            if isinstance(rec, dict) and rec.get("type") == "custom-title" and rec.get("sessionId") == chat.id:
                                chat.title = rec.get("customTitle") or chat.title
            except (OSError, ValueError, UnicodeError):
                pass


def codex_titles():
    titles = {}
    if history.CODEX_INDEX.is_file():
        for entry in history.read_jsonl(history.CODEX_INDEX):
            sid = entry.get("id")
            name = entry.get("thread_name")
            if sid and name:
                titles[sid] = name
    return titles


def agent_roots(agent):
    if agent == "prime":
        return [history.PRIME_DIR, history.PRIME_ARCHIVE], False
    if agent == "codex":
        return [history.CODEX_SESSIONS, history.CODEX_ARCHIVED], True
    if agent == "claude":
        return [history.CLAUDE_PROJECTS], False
    if agent == "cursor":
        return [history.CURSOR_PROJECTS], False
    if agent == "antigravity":
        return [Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or ANTIGRAVITY_DIR) / "brain"], False
    return [], False


def file_chats(agent, selected_id, skipped):
    if agent == "antigravity":
        cands, _ = history.antigravity_catalog(include_children=bool(selected_id), skipped=skipped)
        for item in cands.values():
            path = Path(item.path) if item.path else None
            yield Chat("antigravity", item.id, item.title, item.cwd, path, item.mtime)
        return
    if agent == "codex":
        titles = codex_titles()
        ids_with_files = set()
        for root in (history.CODEX_SESSIONS, history.CODEX_ARCHIVED):
            if not root.is_dir():
                continue
            for path in root.rglob("*.jsonl*"):
                if not path.name.endswith((".jsonl", ".jsonl.zst")):
                    continue
                ids = history.UUID_RE.findall(path.name)
                if ids:
                    sid = ids[-1]  # the last ID identifies a fork, not its parent
                    ids_with_files.add(sid)
                    yield Chat(agent, sid, titles.get(sid, ""), "", path, history.mtime(path))
        for sid, title in titles.items():
            if sid not in ids_with_files and title:
                yield Chat(agent, sid, title, "", None, 0.0)
        return
    indexed = history.get_index(agent)
    for item in indexed.values():
        path = Path(item.path) if item.path else None
        yield Chat(agent, item.id, item.title, item.cwd, path, item.mtime)


def cursor_db_chats(db, catalog, selected_id, excluded, queries, evidence, skipped,
                    jsonl_info=None, byte_groups=None, str_groups=None, context=0):
    record_turns = bool(evidence and context > 0)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
        for table, prefix in (("ItemTable", "composer.composerData."), ("cursorDiskKV", "composerData:")):
            if table not in tables:
                continue
            condition = "key = ?" if selected_id else "key glob ?"
            rows = conn.execute(
                f"select key, value from {table} where {condition}",
                (prefix + (selected_id or "*"),),
            )
            for key, value in rows:
                sid = key[len(prefix):]
                if not history.UUID_RE.fullmatch(sid) or f"cursor:{sid}" in excluded:
                    continue
                try:
                    data = json.loads(value)
                except (ValueError, TypeError):
                    skipped["malformed Cursor composers"] += 1
                    continue
                if not isinstance(data, dict) or data.get("subagentInfo") or data.get("isDraft"):
                    continue
                item = catalog.get(sid)
                updated = data.get("lastUpdatedAt") or data.get("createdAt") or 0
                if not isinstance(updated, (int, float)):
                    updated = 0
                updated_sec = updated / 1000 if updated else 0.0
                chat = Chat("cursor", sid, data.get("name") or data.get("title") or (item.title if item else ""),
                            item.cwd if item else "", db, updated_sec or (item.mtime if item else 0))
                info = jsonl_info.get(sid) if jsonl_info else None
                has_fresh_jsonl = (
                    not selected_id
                    and info is not None
                    and info[1] > 0
                    and (updated_sec == 0 or updated_sec <= info[0] + 60)
                )
                if not has_fresh_jsonl:
                    for bubble in data.get("conversation") or []:
                        add_cursor_bubble(chat, bubble, queries, evidence, None if record_turns else str_groups, record_turns)
                    headers = data.get("fullConversationHeadersOnly")
                    if "cursorDiskKV" in tables and headers:
                        if record_turns and isinstance(headers, list):
                            seen = set()
                            for hdr in headers:
                                bid = hdr.get("bubbleId") if isinstance(hdr, dict) else None
                                if not bid:
                                    continue
                                bkey = f"bubbleId:{sid}:{bid}"
                                seen.add(bkey)
                                brow = conn.execute("select value from cursorDiskKV where key = ?", (bkey,)).fetchone()
                                if not brow or not brow[0]:
                                    continue
                                try:
                                    add_cursor_bubble(chat, json.loads(brow[0]), queries, evidence, None, True)
                                except (ValueError, TypeError):
                                    skipped["malformed Cursor messages"] += 1
                            for bkey, raw_val in conn.execute(
                                "select key, value from cursorDiskKV where key glob ?", (f"bubbleId:{sid}:*",)
                            ):
                                if bkey in seen or not raw_val:
                                    continue
                                try:
                                    add_cursor_bubble(chat, json.loads(raw_val), queries, evidence, None, True)
                                except (ValueError, TypeError):
                                    skipped["malformed Cursor messages"] += 1
                        else:
                            bubbles = conn.execute(
                                "select value from cursorDiskKV where key glob ?", (f"bubbleId:{sid}:*",),
                            )
                            for (raw_val,) in bubbles:
                                if not selected_id and str_groups is not None:
                                    if isinstance(raw_val, str) and not str_may_match(raw_val, str_groups):
                                        continue
                                    if isinstance(raw_val, bytes) and not bytes_may_match(raw_val, byte_groups):
                                        continue
                                try:
                                    bubble = json.loads(raw_val)
                                except (ValueError, TypeError):
                                    skipped["malformed Cursor messages"] += 1
                                    continue
                                add_cursor_bubble(chat, bubble, queries, evidence, None if record_turns else str_groups, record_turns)
                if record_turns:
                    chat.emit_context_evidence(context)
                yield chat


def add_cursor_bubble(chat, bubble, queries, evidence, str_groups=None, record_turns=False):
    if not isinstance(bubble, dict):
        return
    role = {1: "user", 2: "assistant"}.get(bubble.get("type"))
    if role:
        raw_text = bubble.get("text")
        if str_groups is not None and isinstance(raw_text, str) and not str_may_match(raw_text, str_groups):
            return
        chat.add_message(role, visible_text(raw_text), queries, evidence, record_turns=record_turns)


def emit(record):
    print(json.dumps(record, ensure_ascii=False))


def scan_chat_file(chat, queries, evidence, byte_groups, context=0):
    local_skipped = Counter()
    kind = "compressed transcripts" if chat.path.suffix == ".zst" else "transcripts"
    try:
        read_file(chat, queries, evidence, local_skipped, byte_groups, context=context)
        return chat, kind, local_skipped
    except FileNotFoundError:
        err = "compressed transcripts (zstd missing or file moved)" if chat.path.suffix == ".zst" else "transcripts (file moved)"
        local_skipped[err] += 1
        return chat, None, local_skipped
    except OSError:
        local_skipped["transcripts"] += 1
        return chat, None, local_skipped


def scan_cursor_dbs(catalog, selected_id, excluded, queries, evidence, cursor_jsonl_info, byte_groups, str_groups, context=0):
    scanned = Counter()
    skipped = Counter()
    chats = []
    try:
        dbs = sorted(history.CURSOR_WS.glob("*/state.vscdb"))
    except OSError:
        dbs = []
        skipped["workspace database directory"] += 1
    try:
        if GLOBAL_CURSOR.is_file():
            dbs.append(GLOBAL_CURSOR)
    except OSError:
        skipped["global database"] += 1
    for db in dbs:
        try:
            for chat in cursor_db_chats(
                db, catalog, selected_id, excluded, queries, evidence, skipped,
                jsonl_info=cursor_jsonl_info, byte_groups=byte_groups, str_groups=str_groups, context=context,
            ):
                scanned["database chats"] += 1
                chats.append(chat)
            scanned["databases"] += 1
        except (sqlite3.Error, OSError):
            skipped["databases"] += 1
    return chats, scanned, skipped


def scan_files_python(chats, queries, evidence, byte_groups, scanned_by_agent, skipped_by_agent, context=0):
    if evidence or len(chats) <= 1:
        for chat in chats:
            chat, kind, local_skipped = scan_chat_file(chat, queries, evidence, byte_groups, context=context)
            if kind:
                scanned_by_agent[chat.agent][kind] += 1
            skipped_by_agent[chat.agent].update(local_skipped)
        return
    with ThreadPoolExecutor(max_workers=min(FILE_WORKERS, len(chats))) as pool:
        futures = [pool.submit(scan_chat_file, chat, queries, False, byte_groups) for chat in chats]
        for future in futures:
            chat, kind, local_skipped = future.result()
            if kind:
                scanned_by_agent[chat.agent][kind] += 1
            skipped_by_agent[chat.agent].update(local_skipped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("queries", nargs="+", metavar="query", help="alternative phrases or word combinations")
    parser.add_argument("--agent", choices=AGENTS)
    parser.add_argument("--chat", metavar="agent:id")
    parser.add_argument("--exclude", action="append", default=[], metavar="agent:id")
    parser.add_argument("--evidence", action="store_true", help="emit matching message text for --chat")
    parser.add_argument("--context", type=int, default=0, metavar="N",
                        help="with --evidence, include N turns before and after each matching turn")
    args = parser.parse_args()
    target_agent, _, selected_id = (args.chat or "").partition(":")
    if args.chat and (target_agent not in AGENTS or not selected_id):
        parser.error("--chat expects agent:id")
    if args.agent and target_agent and args.agent != target_agent:
        parser.error("--agent and --chat specify different agents")
    if args.evidence and not args.chat:
        parser.error("--evidence requires --chat")
    if args.context < 0:
        parser.error("--context must be >= 0")
    if args.context and not args.evidence:
        parser.error("--context requires --evidence")
    normalized_queries = [q for q in dict.fromkeys(normalized(query) for query in args.queries) if q]
    queries = []
    for query in normalized_queries:
        words = query.split()
        terms = tuple(literal_match(word) for word in words) if len(words) > 1 else ()
        queries.append((literal_match(query), terms))
    if not queries:
        parser.error("provide a non-empty query")

    prefilter = build_prefilter(normalized_queries)
    rg_pattern, byte_groups, str_groups = prefilter if prefilter else (None, None, None)
    excluded = set(args.exclude)
    current = os.environ.get("CODEX_THREAD_ID")
    if current and not args.chat:
        excluded.add(f"codex:{current}")
    for env_var in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID"):
        current_agy = os.environ.get(env_var)
        if current_agy and not args.chat:
            excluded.add(f"antigravity:{current_agy}")
    agent = target_agent or args.agent
    agents = [agent] if agent else list(AGENTS)

    scanned_by_agent = {a: Counter() for a in agents}
    skipped_by_agent = {a: Counter() for a in agents}
    all_chats = []
    plain_chats = []
    codex_chats = []
    cursor_jsonl_info = {}

    for a in agents:
        try:
            for chat in file_chats(a, selected_id, skipped_by_agent[a]):
                if chat.key in excluded or (selected_id and chat.id != selected_id):
                    continue
                all_chats.append(chat)
                if chat.path and chat.path.is_file():
                    if a == "cursor":
                        try:
                            st = chat.path.stat()
                            cursor_jsonl_info[chat.id] = (st.st_mtime, st.st_size)
                        except OSError:
                            pass
                    if a == "codex":
                        codex_chats.append(chat)
                    else:
                        plain_chats.append(chat)
                else:
                    scanned_by_agent[a]["title-only records"] += 1
        except OSError:
            skipped_by_agent[a]["chat directory"] += 1

    use_rg = bool(rg_pattern and shutil.which("rg") and not selected_id and not args.evidence)
    plain_roots = []
    for a in agents:
        if a != "codex":
            roots, _ = agent_roots(a)
            plain_roots.extend(roots)
    codex_roots, _ = agent_roots("codex") if "codex" in agents else ([], True)

    plain_by_path = {str(c.path): c for c in plain_chats}
    codex_by_path = {str(c.path): c for c in codex_chats}
    codex_state = {}
    fallback_chats = []
    cursor_db_result = ([], Counter(), Counter())
    cursor_catalog = history.get_index("cursor") if "cursor" in agents else {}

    def run_plain():
        if not plain_chats:
            return
        if not use_rg:
            fallback_chats.extend(plain_chats)
            return
        ok, errored = rg_stream(
            plain_roots, rg_pattern, plain_by_path, queries, byte_groups, codex_state, skipped_by_agent, compressed=False,
        )
        if not ok:
            fallback_chats.extend(plain_chats)
            return
        for chat in plain_chats:
            if str(chat.path) in errored:
                fallback_chats.append(chat)
            else:
                scanned_by_agent[chat.agent]["transcripts"] += 1

    def run_codex():
        if not codex_chats:
            return
        if not use_rg:
            fallback_chats.extend(codex_chats)
            return
        ok, errored = rg_stream(
            codex_roots, rg_pattern, codex_by_path, queries, byte_groups, codex_state, skipped_by_agent, compressed=True,
        )
        if not ok:
            fallback_chats.extend(codex_chats)
            return
        for chat in codex_chats:
            if str(chat.path) in errored:
                fallback_chats.append(chat)
            else:
                scanned_by_agent["codex"]["compressed transcripts" if chat.path.suffix == ".zst" else "transcripts"] += 1
                state = codex_state.get(chat.id)
                if state:
                    mirror, has_msg = state
                    if not has_msg:
                        chat.matches = mirror.matches
                        chat.snippet = mirror.snippet
                        chat.snippet_rank = mirror.snippet_rank

    def run_cursor_db():
        nonlocal cursor_db_result
        if "cursor" in agents:
            cursor_db_result = scan_cursor_dbs(
                cursor_catalog, selected_id, excluded, queries, args.evidence,
                cursor_jsonl_info, byte_groups, str_groups, context=args.context,
            )

    if args.evidence or len(agents) == 1:
        run_plain()
        run_codex()
        run_cursor_db()
    else:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [pool.submit(run_plain), pool.submit(run_codex), pool.submit(run_cursor_db)]
            for fut in futs:
                fut.result()

    if fallback_chats:
        scan_files_python(
            fallback_chats, queries, args.evidence, byte_groups, scanned_by_agent, skipped_by_agent, context=args.context,
        )

    if use_rg:
        matched_rg_chats = [c for c in all_chats if c.path and (c.matches or matching(c.title, queries))]
        enrich_chat_metadata(matched_rg_chats)

    results = {}

    def keep(chat):
        match = chat.result(queries)
        if match and (chat.key not in results or match[0] > results[chat.key][0]):
            results[chat.key] = match

    for chat in all_chats:
        keep(chat)

    if "cursor" in agents:
        db_chats, db_scanned, db_skipped = cursor_db_result
        scanned_by_agent["cursor"].update(db_scanned)
        skipped_by_agent["cursor"].update(db_skipped)
        for chat in db_chats:
            if chat.key in results and not results[chat.key][1]["title"] and chat.title:
                results[chat.key][1]["title"] = chat.title
                if matching(chat.title, queries):
                    results[chat.key][1]["title_match"] = True
            keep(chat)

    coverage = {a: {"scanned": scanned_by_agent[a], "unreadable": skipped_by_agent[a]} for a in agents}
    for _, result in sorted(results.values(), key=lambda hit: hit[0], reverse=True):
        emit(result)
    emit({"coverage": coverage, "matching_chats": len(results)})


if __name__ == "__main__":
    main()
