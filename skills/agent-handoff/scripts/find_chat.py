#!/usr/bin/env python3
"""Find and read coding-agent conversations by ID or title.

Agents covered:
  prime       ~/.prime-env-harness/sessions/<id>.jsonl (+ sessions-archive/, <id>.info-cache.json)
  codex       ~/.codex/session_index.jsonl (id -> thread_name)
              ~/.codex/sessions/YYYY/MM/DD/rollout-*-<id>.jsonl(.zst), ~/.codex/archived_sessions/
  claude      ~/.claude/projects/<encoded-cwd>/<id>.jsonl (custom-title records inside)
              ~/.claude/history.jsonl (sessionId -> first prompts, fast title index)
  cursor      ~/.cursor/projects/<proj>/agent-transcripts/<id>/<id>.jsonl
              ~/.cursor/chats/<workspace-hash>/<id>/meta.json (title, cwd)
              fallback: ~/Library/Application Support/Cursor/User/{globalStorage,workspaceStorage/*}/state.vscdb
  antigravity ~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl (fallback transcript.jsonl)
              ~/.gemini/antigravity-cli/conversation_summaries.db, annotations/<id>.pbtxt, history.jsonl

Stdlib only. Uses ripgrep/grep only for fast title/full-text search when available.
Never prints system/developer prompts, tool payloads (unless --include-tools),
or secrets: `read` emits user/assistant text and tool-call summaries only.
"""
import argparse, json, os, re, shutil, sqlite3, subprocess, sys
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

HOME = Path.home()
AGENTS = ("prime", "codex", "claude", "cursor", "antigravity")

PRIME_DIR = HOME / ".prime-env-harness/sessions"
PRIME_ARCHIVE = HOME / ".prime-env-harness/sessions-archive"
CODEX_SESSIONS = HOME / ".codex/sessions"
CODEX_ARCHIVED = HOME / ".codex/archived_sessions"
CODEX_INDEX = HOME / ".codex/session_index.jsonl"
CLAUDE_PROJECTS = HOME / ".claude/projects"
CLAUDE_HISTORY = HOME / ".claude/history.jsonl"
CURSOR_PROJECTS = HOME / ".cursor/projects"
CURSOR_CHATS = HOME / ".cursor/chats"
CURSOR_WS = HOME / "Library/Application Support/Cursor/User/workspaceStorage"
CURSOR_GLOBAL = CURSOR_WS.parent / "globalStorage/state.vscdb"
ANTIGRAVITY_DIR = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or (HOME / ".gemini/antigravity-cli"))

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
AGENT_PREFIX_RE = re.compile(r"^(prime|codex|claude|cursor|antigravity)[:](.+)$", re.I)
ANTIGRAVITY_USER_REQUEST = re.compile(
    r"\A\s*<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>"
    r"(?:\s*<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*|\s*\Z)",
    re.S,
)
ANTIGRAVITY_GENERATED = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</\1>",
    re.S,
)
ANTIGRAVITY_PBTXT_TITLE = re.compile(r'(?:^|\n)\s*title\s*:\s*"((?:\\.|[^"\\])*)"')
ISO_FRAC = re.compile(r"(\.\d+)")


@dataclass
class Cand:
    agent: str
    id: str
    title: str = ""
    cwd: str = ""
    path: str = ""
    mtime: float = 0.0
    reason: str = ""
    snippet: str = ""


@dataclass
class Turn:
    role: str
    text: str = ""
    tools: list = field(default_factory=list)


def mtime(p):
    try: return Path(p).stat().st_mtime
    except OSError: return 0.0


def iso(ts):
    if not ts: return ""
    try: return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")
    except Exception: return ""


def clean_ws(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


def parse_iso_timestamp(value):
    if not isinstance(value, str):
        return 0.0
    raw = value.strip()
    if not raw or raw.startswith("0001-01-01"):
        return 0.0
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    raw = ISO_FRAC.sub(lambda m: "." + m.group(1)[1:7].ljust(6, "0"), raw, count=1)
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = dt.timestamp()
    return ts if ts > 0 else 0.0


def clean_antigravity_user(text):
    if not isinstance(text, str):
        return ""
    match = ANTIGRAVITY_USER_REQUEST.match(text)
    if match:
        return match.group(1).strip()
    return ANTIGRAVITY_GENERATED.sub("", text).strip()


def antigravity_workspace_cwd(raw_uris):
    if not isinstance(raw_uris, str) or not raw_uris.strip():
        return ""
    try:
        uris = json.loads(raw_uris)
    except ValueError:
        return ""
    if not isinstance(uris, list):
        return ""
    for uri in uris:
        if isinstance(uri, str) and uri:
            parsed = urlparse(uri)
            if parsed.scheme == "file":
                return unquote(parsed.path)
            return uri
    return ""


def antigravity_annotation_title(path):
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    match = ANTIGRAVITY_PBTXT_TITLE.search(raw)
    if not match:
        return ""
    try:
        return json.loads('"' + match.group(1) + '"').strip()
    except ValueError:
        return match.group(1).strip()


def extract_text(content):
    """Human text out of a message content field (str, blocks, or nested)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                t = b.get("type", "")
                if t in ("text", "input_text", "output_text") and isinstance(b.get("text"), str):
                    parts.append(b["text"])
                elif isinstance(b.get("text"), str) and t == "":
                    parts.append(b["text"])
                elif t == "tool_result":
                    continue  # tool output, handled as tool noise by callers
                elif isinstance(b.get("content"), (str, list)):
                    parts.append(extract_text(b["content"]))
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        return extract_text(content.get("content", "")) or str(content.get("text", ""))
    return ""


def tool_summaries(content):
    out = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") in ("tool_use", "function_call"):
                name = b.get("name") or (b.get("function") or {}).get("name", "tool")
                out.append(name)
            elif isinstance(b, dict) and b.get("type") == "tool_result":
                out.append("tool_result")
    return out


def read_jsonl(path):
    objs = []
    path = str(path)
    try:
        if path.endswith(".zst"):
            zstd = shutil.which("zstd")
            if not zstd: return objs
            r = subprocess.run([zstd, "-d", "-c", "--quiet", path], capture_output=True, timeout=300)
            text = r.stdout.decode("utf-8", errors="ignore")
            lines = text.splitlines()
        else:
            with open(path, encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        for line in lines:
            line = line.strip()
            if not line: continue
            try: objs.append(json.loads(line))
            except Exception: continue
    except (OSError, subprocess.SubprocessError):
        pass
    return objs


# ---------------- index builders (fast: metadata only, no transcript bodies) ----------------

def _scan_prime_dir(root, cands, recursive=False):
    try:
        if not root.is_dir():
            return
    except OSError:
        return
    globber = root.rglob if recursive else root.glob
    try:
        for cache in globber("*.info-cache.json"):
            sid = cache.name[: -len(".info-cache.json")]
            if sid in cands:
                continue
            title, first, cwd = "", "", ""
            try:
                acc = json.loads(cache.read_text(encoding="utf-8", errors="ignore")) \
                    .get("state", {}).get("acc", {})
                title, first, cwd = acc.get("name", ""), acc.get("first_message", ""), acc.get("header", {}).get("cwd", "")
            except Exception:
                pass
            path = cache.with_name(f"{sid}.jsonl")
            cands[sid] = Cand("prime", sid, title, cwd, str(path) if path.is_file() else "", mtime(path),
                              snippet=clean_ws(first)[:160])
        for p in globber("*.jsonl"):
            sid = p.stem
            if sid not in cands:
                cands[sid] = Cand("prime", sid, "", "", str(p), mtime(p))
            elif not cands[sid].path:
                cands[sid].path = str(p)
                cands[sid].mtime = max(cands[sid].mtime, mtime(p))
    except OSError:
        pass


def prime_index():
    cands = {}
    _scan_prime_dir(PRIME_DIR, cands, recursive=False)
    _scan_prime_dir(PRIME_ARCHIVE, cands, recursive=True)
    return cands


def codex_index():
    cands = {}
    titles = {}
    if CODEX_INDEX.is_file():
        for o in read_jsonl(CODEX_INDEX):
            if o.get("id") and o.get("thread_name"):
                titles[o["id"]] = (o["thread_name"], o.get("updated_at", ""))
    files = {}
    for root in (CODEX_SESSIONS, CODEX_ARCHIVED):
        if root.is_dir():
            for p in list(root.rglob("*.jsonl")) + list(root.rglob("*.jsonl.zst")):
                ids = UUID_RE.findall(p.name)
                if not ids: continue
                primary = ids[-1] if "_" in p.name else ids[0]  # fork files: rollout-…-<parent>_<thread>.jsonl
                files.setdefault(primary, p)
                for i in ids: files.setdefault(i, p)
    for sid, p in files.items():
        title = titles.get(sid, ("", ""))[0]
        cands[sid] = Cand("codex", sid, title, "", str(p), mtime(p))
    for sid, (title, _upd) in titles.items():
        if sid not in cands:
            cands[sid] = Cand("codex", sid, title, "", "", 0.0)
    return cands


def claude_history_index():
    """sessionId -> (first display text, project). Fast pseudo-title index."""
    idx = {}
    if CLAUDE_HISTORY.is_file():
        for o in read_jsonl(CLAUDE_HISTORY):
            sid = o.get("sessionId")
            if sid and sid not in idx and o.get("display"):
                idx[sid] = (clean_ws(o["display"])[:160], o.get("project", ""))
    return idx


def claude_index():
    cands = {}
    hist = claude_history_index()
    if CLAUDE_PROJECTS.is_dir():
        for p in CLAUDE_PROJECTS.glob("*/*.jsonl"):
            sid = p.stem
            if not UUID_RE.fullmatch(sid):  # skip subagent/scratch odd files at top level only
                continue
            first, proj = hist.get(sid, ("", ""))
            cands[sid] = Cand("claude", sid, "", proj, str(p), mtime(p), snippet=first)
    return cands


def cursor_index():
    cands = {}
    if CURSOR_PROJECTS.is_dir():
        for p in CURSOR_PROJECTS.glob("*/agent-transcripts/*/*.jsonl"):
            sid = p.parent.name
            cands[sid] = Cand("cursor", sid, "", "", str(p), mtime(p))
    if CURSOR_CHATS.is_dir():
        for meta in CURSOR_CHATS.glob("*/**/meta.json"):
            sid = meta.parent.name
            try: d = json.loads(meta.read_text(encoding="utf-8", errors="ignore"))
            except Exception: continue
            c = cands.get(sid) or Cand("cursor", sid)
            c.title = d.get("title", "") or c.title
            c.cwd = d.get("cwd", "") or c.cwd
            c.mtime = max(c.mtime, (d.get("updatedAtMs") or 0) / 1000.0 if d.get("updatedAtMs") else c.mtime)
            cands[sid] = c
    return cands


def antigravity_catalog(include_children=False, skipped=None, base_dir=None):
    """Build Antigravity CLI conversation catalog. Returns (cands_dict, child_ids)."""
    root = Path(base_dir) if base_dir else Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or ANTIGRAVITY_DIR)
    summaries = {}
    child_ids = set()
    db = root / "conversation_summaries.db"
    try:
        has_db = db.is_file()
    except OSError:
        has_db = False
        if skipped is not None:
            skipped["metadata database"] += 1
    if has_db:
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                tables = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
                if "conversation_parents" in tables:
                    for (cid,) in conn.execute("select conversation_id from conversation_parents"):
                        if isinstance(cid, str) and cid:
                            child_ids.add(cid)
                if "conversation_summaries" in tables:
                    cols = {row[1] for row in conn.execute("pragma table_info(conversation_summaries)")}
                    want = [
                        col for col in (
                            "conversation_id", "title", "preview", "last_modified_time",
                            "workspace_uris", "parent_conversation_id", "nesting_depth",
                        ) if col in cols
                    ]
                    if "conversation_id" in want:
                        for row in conn.execute(f"select {', '.join(want)} from conversation_summaries"):
                            rec = dict(zip(want, row))
                            sid = rec.get("conversation_id")
                            if not isinstance(sid, str) or not UUID_RE.fullmatch(sid):
                                continue
                            if rec.get("parent_conversation_id") or (rec.get("nesting_depth") or 0) > 0:
                                child_ids.add(sid)
                            summaries[sid] = (
                                (rec.get("title") or "").strip(),
                                clean_ws(rec.get("preview") or "")[:160],
                                antigravity_workspace_cwd(rec.get("workspace_uris")),
                                parse_iso_timestamp(rec.get("last_modified_time")),
                            )
        except (sqlite3.Error, OSError):
            if skipped is not None:
                skipped["metadata database"] += 1

    history_cwds = {}
    history_first = {}
    history_path = root / "history.jsonl"
    try:
        if history_path.is_file():
            with history_path.open("r", encoding="utf-8", errors="ignore") as source:
                for line in source:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    sid = entry.get("conversationId")
                    if not isinstance(sid, str) or not sid:
                        continue
                    ws = entry.get("workspace")
                    if isinstance(ws, str) and ws:
                        history_cwds[sid] = ws
                    disp = entry.get("display")
                    if sid not in history_first and isinstance(disp, str) and disp.strip() and entry.get("type") != "slash_command":
                        history_first[sid] = clean_ws(disp)[:160]
    except OSError:
        if skipped is not None:
            skipped["history index"] += 1

    annotations_dir = root / "annotations"
    annotation_titles = {}
    try:
        if annotations_dir.is_dir():
            for path in annotations_dir.glob("*.pbtxt"):
                sid = path.stem
                if UUID_RE.fullmatch(sid):
                    title = antigravity_annotation_title(path)
                    if title:
                        annotation_titles[sid] = title
    except OSError:
        if skipped is not None:
            skipped["annotations"] += 1

    brain_dir = root / "brain"
    transcripts = {}
    try:
        if brain_dir.is_dir():
            for entry in brain_dir.iterdir():
                sid = entry.name
                if not UUID_RE.fullmatch(sid):
                    continue
                logs = entry / ".system_generated/logs"
                for name in ("transcript_full.jsonl", "transcript.jsonl"):
                    candidate = logs / name
                    try:
                        if candidate.is_file():
                            transcripts[sid] = candidate
                            break
                    except OSError:
                        if skipped is not None:
                            skipped["transcripts"] += 1
                        break
    except OSError:
        if skipped is not None:
            skipped["transcript directory"] += 1

    cands = {}
    all_ids = set(transcripts) | set(summaries) | set(annotation_titles)
    for sid in sorted(all_ids):
        if not include_children and sid in child_ids:
            continue
        summary_title, preview, summary_cwd, summary_updated = summaries.get(sid, ("", "", "", 0.0))
        title = annotation_titles.get(sid) or summary_title
        cwd = summary_cwd or history_cwds.get(sid, "")
        path = transcripts.get(sid)
        updated = max(summary_updated, mtime(path) if path else 0.0)
        snippet = history_first.get(sid) or preview
        if path or title:
            cands[sid] = Cand("antigravity", sid, title, cwd, str(path) if path else "", updated, snippet=snippet)
    return cands, child_ids


def antigravity_index():
    return antigravity_catalog(include_children=False)[0]


INDEX_BUILDERS = {
    "prime": prime_index, "codex": codex_index,
    "claude": claude_index, "cursor": cursor_index,
    "antigravity": antigravity_index,
}
_indexes = {}


def get_index(agent):
    if agent not in _indexes:
        _indexes[agent] = INDEX_BUILDERS[agent]()
    return _indexes[agent]


# ---------------- search ----------------

def grep_files(pattern, roots, fixed=True):
    """Files containing pattern, via rg/grep when available (fast on the 2.4GB Claude tree)."""
    roots = [str(r) for r in roots if Path(r).exists()]
    if not roots: return []
    rg, grep = shutil.which("rg"), shutil.which("grep")
    try:
        if rg:
            cmd = [rg, "-l", "--no-messages", "-F", pattern] + roots if fixed else [rg, "-l", "--no-messages", pattern] + roots
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            return [l for l in r.stdout.splitlines() if l]
        if grep:
            flag = "-F" if fixed else "-E"
            r = subprocess.run([grep, "-l", flag, pattern] + [str(Path(rt) / "**/*.jsonl") for rt in roots],
                               capture_output=True, text=True, timeout=120, shell=False)
            # glob above is not expanded by grep; fall back to recursive grep
            r = subprocess.run(["grep", "-rl", flag, pattern] + roots, capture_output=True, text=True, timeout=120)
            return [l for l in r.stdout.splitlines() if l]
    except Exception:
        return []
    # pure-python fallback (slow on huge trees; only reached without rg/grep)
    hits = []
    for rt in roots:
        for p in Path(rt).rglob("*.jsonl"):
            try:
                if pattern in p.read_text(encoding="utf-8", errors="ignore"): hits.append(str(p))
            except OSError: pass
    return hits


def find_by_id(agent, qid):
    q = qid.lower()
    hits = []
    for a in ([agent] if agent else AGENTS):
        idx = get_index(a)
        for sid, c in idx.items():
            if sid.lower() == q:
                c.reason = "exact id"; hits.append(c)
            elif sid.lower().startswith(q) and len(q) >= 6:
                c2 = Cand(c.agent, c.id, c.title, c.cwd, c.path, c.mtime, "id prefix", c.snippet)
                hits.append(c2)
            elif q in sid.lower() and len(q) >= 8:
                c2 = Cand(c.agent, c.id, c.title, c.cwd, c.path, c.mtime, "id substring", c.snippet)
                hits.append(c2)
        # direct filename lookup (covers ids missing from an index, e.g. archived Codex or Antigravity subagents)
        roots = {
            "prime": [PRIME_DIR, PRIME_ARCHIVE],
            "codex": [CODEX_SESSIONS, CODEX_ARCHIVED],
            "claude": [CLAUDE_PROJECTS],
            "cursor": [CURSOR_PROJECTS],
            "antigravity": [Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or ANTIGRAVITY_DIR) / "brain"],
        }[a]
        for root in roots:
            try:
                is_dir = root.is_dir()
            except OSError:
                is_dir = False
            if is_dir:
                if a == "antigravity":
                    try:
                        for entry in root.iterdir():
                            if q in entry.name.lower() and UUID_RE.fullmatch(entry.name):
                                logs = entry / ".system_generated/logs"
                                for name in ("transcript_full.jsonl", "transcript.jsonl"):
                                    p = logs / name
                                    if p.is_file():
                                        if not any(h.agent == a and h.id == entry.name for h in hits):
                                            hits.append(Cand(a, entry.name, "", "", str(p), mtime(p), "filename"))
                                        break
                    except OSError:
                        pass
                    continue
                for p in root.rglob(f"*{qid}*.jsonl"):
                    m = UUID_RE.search(p.name + "/" + p.parent.name)
                    sid = m.group(0) if m else p.stem
                    if not any(h.agent == a and h.id == sid for h in hits):
                        hits.append(Cand(a, sid, "", "", str(p), mtime(p), "filename"))
        if a == "cursor" and not any(h.agent == "cursor" for h in hits) and len(q) >= 6:
            for c in cursor_db_find_id(q):
                if not any(h.agent == "cursor" and h.id == c.id for h in hits):
                    hits.append(c)
    return hits


def search(query, agent=None, full_text=False):
    """Ranked candidates. Returns (hits, notes)."""
    notes = []
    q = query.strip()
    if not q: return [], notes
    # calendar spec: agent:id  or  agent="title"
    m = AGENT_PREFIX_RE.match(q)
    if m:
        agent = m.group(1).lower(); q = m.group(2).strip()
    if Path(q).name.endswith(".jsonl") and Path(q).exists():
        p = Path(q); a = agent or ("antigravity" if ".gemini/antigravity-cli/" in str(p) else "prime")
        mm = UUID_RE.search(str(p))
        return [Cand(a, mm.group(0) if mm else p.stem, "", "", str(p), mtime(p), "path")], notes

    scored = []  # (score, cand)
    # 1. exact / prefix / substring ID
    if UUID_RE.search(q) or re.fullmatch(r"[0-9a-f-]{6,}", q, re.I):
        for c in find_by_id(agent, q):
            s = 100 if c.reason == "exact id" else 80 if c.reason == "filename" else 70
            scored.append((s, c))
        if scored: return dedupe_rank(scored), notes
    else:
        for c in find_by_id(agent, q):  # non-uuid ids (cursor chat ids)
            scored.append((70, c))
        if scored: return dedupe_rank(scored), notes

    ql = q.lower()
    # 2. index titles / first prompts (case-insensitive)
    for a in ([agent] if agent else AGENTS):
        for c in get_index(a).values():
            for label, text, base in (("exact title", c.title, 95),
                                      ("title", c.title, 85),
                                      ("first prompt", c.snippet, 60)):
                if text and text.strip().lower() == ql:
                    scored.append((base + 5, Cand(a, c.id, c.title, c.cwd, c.path, c.mtime, label, c.snippet))); break
                if text and ql in text.lower():
                    scored.append((base, Cand(a, c.id, c.title, c.cwd, c.path, c.mtime, label, c.snippet))); break
    if scored: return dedupe_rank(scored), notes

    # 3. Claude custom-title records living inside the transcript file
    if not agent or agent == "claude":
        files = grep_files('"customTitle"', [CLAUDE_PROJECTS])
        for f in files:
            for o in read_jsonl(f):
                if o.get("type") == "custom-title" and ql in (o.get("customTitle") or "").lower():
                    sid = o.get("sessionId") or Path(f).stem
                    base = get_index("claude").get(sid, Cand("claude", sid))
                    scored.append((90, Cand("claude", sid, o["customTitle"], base.cwd, base.path or f, mtime(base.path or f), "custom-title", base.snippet)))
    if scored: return dedupe_rank(scored), notes

    # 4. Cursor legacy titles inside state.vscdb composer data
    if not agent or agent == "cursor":
        for c in cursor_db_search(ql):
            scored.append((85, c))
    if scored: return dedupe_rank(scored), notes

    # 5. full-text (explicit, or as last resort)
    if full_text or True:
        notes.append("No title/id index hit; falling back to full-text search over transcript files.")
        roots = {
            "prime": [PRIME_DIR, PRIME_ARCHIVE],
            "codex": [CODEX_SESSIONS, CODEX_ARCHIVED],
            "claude": [CLAUDE_PROJECTS],
            "cursor": [CURSOR_PROJECTS],
            "antigravity": [Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or ANTIGRAVITY_DIR) / "brain"],
        }
        for a in ([agent] if agent else AGENTS):
            files = grep_files(q, roots[a])
            files.sort(key=lambda f: -mtime(f))
            for f in files[:10]:
                mm = UUID_RE.search(Path(f).name) or UUID_RE.search(Path(f).parent.name) or UUID_RE.search(str(f))
                sid = mm.group(0) if mm else Path(f).stem
                base = get_index(a).get(sid)
                scored.append((40, Cand(a, sid, base.title if base else "", base.cwd if base else "",
                                        f, mtime(f), "full-text", base.snippet if base else "")))
    return dedupe_rank(scored), notes


def dedupe_rank(scored):
    best = {}
    for s, c in scored:
        k = (c.agent, c.id)
        if k not in best or s > best[k][0]: best[k] = (s, c)
    return [c for _s, c in sorted(best.values(), key=lambda sc: (-sc[0], -sc[1].mtime))]


def _cursor_dbs():
    dbs = []
    try:
        if CURSOR_GLOBAL.is_file():
            dbs.append(CURSOR_GLOBAL)
    except OSError:
        pass
    try:
        if CURSOR_WS.is_dir():
            dbs.extend(sorted(CURSOR_WS.glob("*/state.vscdb")))
    except OSError:
        pass
    return dbs


def cursor_db_find_id(q):
    hits = []
    for db in _cursor_dbs():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
                tables = {r[0] for r in con.execute("select name from sqlite_master where type = 'table'")}
                for table, prefix in (("cursorDiskKV", "composerData:"), ("ItemTable", "composer.composerData.")):
                    if table not in tables:
                        continue
                    rows = con.execute(
                        f"select key, value from {table} where key glob ?",
                        (f"{prefix}*{q}*",),
                    ).fetchall()
                    for key, val in rows:
                        sid = key[len(prefix):]
                        if not UUID_RE.fullmatch(sid):
                            continue
                        try:
                            d = json.loads(val)
                        except Exception:
                            continue
                        if not isinstance(d, dict):
                            continue
                        title = d.get("name") or d.get("title") or ""
                        upd = (d.get("lastUpdatedAt") or d.get("createdAt") or 0)
                        upd_s = upd / 1000.0 if isinstance(upd, (int, float)) and upd else mtime(db)
                        reason = "exact id" if sid.lower() == q else "id prefix" if sid.lower().startswith(q) else "id substring"
                        hits.append(Cand("cursor", sid, title, "", "", upd_s, f"{reason} (state.vscdb)"))
        except Exception:
            continue
    return hits


def cursor_db_search(ql):
    hits = []
    for db in _cursor_dbs():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
                tables = {r[0] for r in con.execute("select name from sqlite_master where type = 'table'")}
                if "cursorDiskKV" in tables:
                    for key, val in con.execute("select key, value from cursorDiskKV where key glob 'composerData:*'"):
                        if not val or ql not in (val.lower() if isinstance(val, str) else ""):
                            continue
                        sid = key[len("composerData:"):]
                        if not UUID_RE.fullmatch(sid):
                            continue
                        try:
                            d = json.loads(val)
                        except Exception:
                            continue
                        if not isinstance(d, dict) or d.get("subagentInfo") or d.get("isDraft"):
                            continue
                        title = d.get("name") or d.get("title") or ""
                        if ql in title.lower():
                            upd = d.get("lastUpdatedAt") or d.get("createdAt") or 0
                            upd_s = upd / 1000.0 if isinstance(upd, (int, float)) and upd else mtime(db)
                            hits.append(Cand("cursor", sid, title, "", "", upd_s, "cursor state.vscdb (composerData)"))
                if "ItemTable" in tables:
                    rows = con.execute("select key, value from ItemTable where key like 'composer.composerData%'").fetchall()
                    for key, val in rows:
                        if not val or ql not in val.lower():
                            continue
                        try:
                            d = json.loads(val)
                        except Exception:
                            continue
                        items = d.get("allComposers", [d]) if isinstance(d, dict) else []
                        for it in items if isinstance(items, list) else []:
                            cid = it.get("composerId", "")
                            title = it.get("name") or it.get("title") or ""
                            if cid and (ql in title.lower() or ql in val.lower()[:200000]):
                                hits.append(Cand("cursor", cid, title, str(db.parent), "", mtime(db),
                                                 "cursor state.vscdb (composerData)", ""))
                                break
        except Exception:
            continue
    return hits


# ---------------- transcript readers ----------------

def parse_prime(path):
    turns, cwd, sid = [], "", ""
    for o in read_jsonl(path):
        t = o.get("type")
        if t == "session": sid, cwd = o.get("id", ""), o.get("cwd", "")
        elif t == "message":
            msg = o.get("message") or {}
            role = msg.get("role", "")
            if role in ("system", "developer"): continue
            text = extract_text(msg.get("content"))
            tools = tool_summaries(msg.get("content"))
            if text.strip() or tools: turns.append(Turn(role or "assistant", text.strip(), tools))
    return sid, cwd, "", turns


def parse_codex(path):
    turns, cwd, sid, fallback = [], "", "", []
    for o in read_jsonl(path):
        pl = o.get("payload") or {}
        if o.get("type") == "session_meta":
            sid = pl.get("id") or pl.get("session_id", ""); cwd = pl.get("cwd", "")
        elif o.get("type") == "response_item" and pl.get("type") == "message":
            role = pl.get("role", "")
            if role in ("system", "developer"): continue
            text = extract_text(pl.get("content")).strip()
            if text: turns.append(Turn(role, text))
        elif o.get("type") == "event_msg" and pl.get("type") in ("user_message", "agent_message"):
            role = "user" if pl["type"] == "user_message" else "assistant"
            text = (pl.get("message") or "").strip()
            if text: fallback.append(Turn(role, text))
    if not turns: turns = fallback
    # de-dupe consecutive identical turns (event_msg mirrors response_item)
    out = []
    for t in turns:
        if out and out[-1].role == t.role and out[-1].text == t.text: continue
        out.append(t)
    return sid, cwd, "", out


def strip_claude_wrappers(text):
    # drop slash-command XML wrappers, keep the visible command/text
    t = re.sub(r"<command-name>([^<]*)</command-name>", r"\1", text)
    t = re.sub(r"</?(command-message|command-args|local-command-stdout|local-command-caveat)>", "", t)
    return t.strip()


def parse_claude(path):
    turns, cwd, sid, title = [], "", "", ""
    for o in read_jsonl(path):
        t = o.get("type")
        if t == "custom-title": title = o.get("customTitle", title)
        if o.get("cwd"): cwd = o["cwd"]
        if o.get("sessionId"): sid = o["sessionId"]
        if t not in ("user", "assistant"): continue
        if o.get("isSidechain"): continue
        msg = o.get("message") or {}
        role = msg.get("role", t)
        content = msg.get("content")
        text = strip_claude_wrappers(extract_text(content)).strip() if role == "user" else extract_text(content).strip()
        tools = tool_summaries(content)
        if text or (tools and role == "assistant"):
            turns.append(Turn(role, text, tools))
    return sid, cwd, title, turns


def parse_cursor(path):
    turns = []
    for o in read_jsonl(path):
        role = o.get("role", "")
        if role not in ("user", "assistant"): continue
        content = (o.get("message") or {}).get("content")
        text = extract_text(content).strip()
        # Cursor wraps the real prompt: <timestamp> choice added.
        text = re.sub(r"^<timestamp>.*?</timestamp>\s*", "", text, flags=re.S)
        text = re.sub(r"^<user_query>\s*", "", text); text = re.sub(r"\s*</user_query>$", "", text)
        tools = tool_summaries(content)
        if text or tools: turns.append(Turn(role, text, tools))
    sid = Path(path).parent.name
    return sid, "", "", turns


def _cursor_bubble_turn(bubble):
    if not isinstance(bubble, dict):
        return None
    role = {1: "user", 2: "assistant"}.get(bubble.get("type"))
    if not role:
        return None
    text = extract_text(bubble.get("text")).strip()
    tools = []
    tfd = bubble.get("toolFormerData")
    if isinstance(tfd, dict) and tfd.get("name"):
        tools.append(str(tfd["name"]))
    if text or tools:
        return Turn(role, text, tools)
    return None


def parse_cursor_db(sid):
    """Read a Cursor composer directly from state.vscdb (globalStorage or workspaceStorage)."""
    for db in _cursor_dbs():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
                tables = {r[0] for r in con.execute("select name from sqlite_master where type = 'table'")}
                for table, prefix in (("cursorDiskKV", "composerData:"), ("ItemTable", "composer.composerData.")):
                    if table not in tables:
                        continue
                    row = con.execute(f"select value from {table} where key = ?", (f"{prefix}{sid}",)).fetchone()
                    if not row or not row[0]:
                        continue
                    try:
                        data = json.loads(row[0])
                    except Exception:
                        continue
                    if not isinstance(data, dict):
                        continue
                    title = data.get("name") or data.get("title") or ""
                    turns = []
                    for bubble in data.get("conversation") or []:
                        t = _cursor_bubble_turn(bubble)
                        if t:
                            turns.append(t)
                    headers = data.get("fullConversationHeadersOnly")
                    if "cursorDiskKV" in tables and headers:
                        seen_keys = set()
                        if isinstance(headers, list):
                            for hdr in headers:
                                bid = hdr.get("bubbleId") if isinstance(hdr, dict) else None
                                if not bid:
                                    continue
                                bkey = f"bubbleId:{sid}:{bid}"
                                seen_keys.add(bkey)
                                brow = con.execute("select value from cursorDiskKV where key = ?", (bkey,)).fetchone()
                                if not brow or not brow[0]:
                                    continue
                                try:
                                    t = _cursor_bubble_turn(json.loads(brow[0]))
                                    if t:
                                        turns.append(t)
                                except Exception:
                                    continue
                        for bkey, bval in con.execute(
                            "select key, value from cursorDiskKV where key glob ?", (f"bubbleId:{sid}:*",)
                        ):
                            if bkey in seen_keys or not bval:
                                continue
                            try:
                                t = _cursor_bubble_turn(json.loads(bval))
                                if t:
                                    turns.append(t)
                            except Exception:
                                continue
                    if turns or title:
                        item = get_index("cursor").get(sid)
                        upd = data.get("lastUpdatedAt") or data.get("createdAt") or 0
                        upd_s = upd / 1000.0 if isinstance(upd, (int, float)) and upd else mtime(db)
                        return sid, item.cwd if item else "", title, turns, str(db), upd_s
        except Exception:
            continue
    return None


def parse_antigravity(path):
    turns = []
    for o in read_jsonl(path):
        t = o.get("type")
        if t == "USER_INPUT":
            text = clean_antigravity_user(extract_text(o.get("content"))).strip()
            if text:
                turns.append(Turn("user", text))
        elif t == "PLANNER_RESPONSE":
            text = extract_text(o.get("content")).strip()
            tools = [tc.get("name") or "tool" for tc in (o.get("tool_calls") or []) if isinstance(tc, dict)]
            if text or tools:
                turns.append(Turn("assistant", text, tools))
    p = Path(path)
    mm = UUID_RE.search(str(p))
    sid = mm.group(0) if mm else p.stem
    cat, _ = antigravity_catalog(include_children=True)
    meta = cat.get(sid)
    return sid, meta.cwd if meta else "", meta.title if meta else "", turns


PARSERS = {
    "prime": parse_prime, "codex": parse_codex,
    "claude": parse_claude, "cursor": parse_cursor,
    "antigravity": parse_antigravity,
}


def resolve_path(cand):
    if cand.path and Path(cand.path).is_file(): return Path(cand.path)
    idx = get_index(cand.agent)
    c = idx.get(cand.id)
    if c and c.path: return Path(c.path)
    hits = find_by_id(cand.agent, cand.id)
    for h in hits:
        if h.path: return Path(h.path)
    return None


def cmd_read(args):
    q = args.query
    agent = args.agent
    m = AGENT_PREFIX_RE.match(q)
    if m: agent, q = m.group(1).lower(), m.group(2).strip()
    cands, notes = search(q, agent) if not Path(q).exists() else ([], [])
    if Path(q).exists():
        p = Path(q)
        inferred = agent or ("antigravity" if ".gemini/antigravity-cli/" in str(p) else "prime")
        mm = UUID_RE.search(str(p))
        cands = [Cand(inferred, mm.group(0) if mm else p.stem, "", "", str(p), mtime(p), "path")]
    if not cands:
        print("No conversation found for:", q, file=sys.stderr); return 2
    cand = cands[0]
    if len(cands) > 1 and not args.force_first:
        print(f"Multiple matches ({len(cands)}). Re-run with agent:id or --force-first:", file=sys.stderr)
        print_candidates(cands); return 3
    path = resolve_path(cand)
    source_label = str(path) if path else ""
    updated_ts = mtime(path) if path else cand.mtime
    if path:
        sid, cwd, title, turns = PARSERS[cand.agent](path)
    elif cand.agent == "cursor":
        db_res = parse_cursor_db(cand.id)
        if not db_res:
            print(f"Found {cand.agent}:{cand.id} ({cand.title or 'untitled'}) but no transcript file or readable SQLite bubbles.",
                  file=sys.stderr)
            return 4
        sid, cwd, title, turns, source_label, updated_ts = db_res
    else:
        print(f"Found {cand.agent}:{cand.id} ({cand.title or 'untitled'}) but no transcript file on disk "
              f"(index-only hit).",
              file=sys.stderr)
        return 4
    title = title or cand.title
    total = len(turns)
    lo = (args.from_turn or 1) - 1
    hi = args.to_turn if args.to_turn else total
    if args.last: lo = max(0, total - args.last); hi = total
    sel = turns[lo:hi]
    lines = [f"# {cand.agent} conversation", "",
             f"- id: `{cand.id}`", f"- title: {title or '(none)'}",
             f"- cwd: {cwd or cand.cwd or '(unknown)'}", f"- file: {source_label}",
             f"- turns: {total} total, showing {lo+1}-{min(hi,total)}",
             f"- updated: {iso(updated_ts)} UTC", ""]
    for i, t in enumerate(sel, start=lo + 1):
        lines.append(f"## [{i}] {t.role}")
        if t.role not in ("user", "assistant") and not args.include_tools:
            lines.append("[tool output omitted — re-run with --include-tools to see it]")
        elif t.text: lines.append(t.text)
        if t.tools:
            lines.append(f"[tools: {', '.join(t.tools)}]")
        lines.append("")
    if total == 0:
        print(f"WARNING: transcript has 0 user/assistant turns ({source_label}).",
              file=sys.stderr)
    out = "\n".join(lines)
    if args.out:
        Path(args.out).write_text(out, encoding="utf-8")
        print(f"Wrote {len(sel)} of {total} turns to {args.out} ({cand.agent}:{cand.id})")
    else:
        print(out)
    for n in notes: print(f"# NOTE: {n}", file=sys.stderr)
    return 0


def print_candidates(cands):
    for i, c in enumerate(cands, 1):
        print(f"{i}. [{c.agent}] {c.id}  {iso(c.mtime)}")
        print(f"   title: {c.title or '(none)'}  match: {c.reason}")
        if c.cwd: print(f"   cwd: {c.cwd}")
        if c.snippet: print(f"   first: {c.snippet[:140]}")
        print(f"   file: {c.path or '(index only)'}")


def cmd_search(args):
    cands, notes = search(args.query, args.agent, full_text=args.full_text)
    if not cands:
        print("No matches for:", args.query); return 1
    print_candidates(cands)
    for n in notes: print(f"NOTE: {n}")
    print(f"\nRead one with: read {cands[0].agent}:{cands[0].id}")
    return 0


def cmd_list(args):
    for a in ([args.agent] if args.agent else AGENTS):
        idx = sorted(get_index(a).values(), key=lambda c: -c.mtime)[: args.n]
        print(f"\n== {a} ({len(idx)} most recent) ==")
        for c in idx:
            print(f"{iso(c.mtime)}  {c.id}  {c.title or c.snippet[:70] or '(untitled)'}")


def main():
    ap = argparse.ArgumentParser(description="Find/read Prime, Codex, Claude Code, Cursor, Antigravity CLI conversations by ID or title.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.add_argument("query")
    s.add_argument("--agent", choices=AGENTS); s.add_argument("--full-text", action="store_true")
    s.set_defaults(fn=cmd_search)
    r = sub.add_parser("read"); r.add_argument("query", help="ID, id-prefix, title, or agent:<id-or-title>")
    r.add_argument("--agent", choices=AGENTS)
    r.add_argument("--last", type=int, help="only the last N turns (state this cap to the user)")
    r.add_argument("--from-turn", type=int); r.add_argument("--to-turn", type=int)
    r.add_argument("--include-tools", action="store_true", help="keep tool names (payloads are still summarised, never dumped)")
    r.add_argument("--force-first", action="store_true", help="read the top-ranked hit even if several match")
    r.add_argument("--out", help="write transcript markdown to a file instead of stdout")
    r.set_defaults(fn=cmd_read)
    l = sub.add_parser("list"); l.add_argument("--agent", choices=AGENTS); l.add_argument("-n", type=int, default=10)
    l.set_defaults(fn=cmd_list)
    args = ap.parse_args()
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
