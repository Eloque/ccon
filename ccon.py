#!/usr/bin/env python3
"""CCon — Claude Console Conductor.

A terminal dashboard for every Claude Code agent running on this machine: what each
one is doing, where it lives, and one keypress to jump into its tmux pane.

Keys
  ↑/↓ j/k  move          Enter  open (tmux: switch/attach · terminal: focus window)
                         Outside tmux, detaching (prefix + d) brings you back here.
  /        filter        m      move a terminal agent into its own tmux session
  x        kill (closes its tmux session too, or just its pane if the session has others)
  r        refresh       q/Esc  quit

Flags
  --popup         quit after jumping (for use in `tmux display-popup`)
  --client <tty>  tmux client to switch (normally auto-detected)
  --no-ai         don't generate live DOING summaries (uses claude -p with Haiku)
  --demo          show made-up agents (safe for screenshots; nothing is touched)
  --version       print version
"""
__version__ = "0.1.0"
import curses
import glob
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import textwrap
import time

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.join(HOME, ".claude")
SESSIONS_DIR = os.path.join(CLAUDE_DIR, "sessions")
PROJECTS_DIR = os.path.join(CLAUDE_DIR, "projects")
REFRESH_S = 1.5

# claude CLI flags that take values; used when rebuilding a command line for "move to tmux".
VALUE_FLAGS = {
    "--model", "--fallback-model", "--settings", "--setting-sources", "--channels",
    "--permission-mode", "--permission-prompts", "--append-system-prompt",
    "--append-system-prompt-file", "--system-prompt", "--system-prompt-file",
    "--system-prompt-snapshot", "--agent", "--agents", "--effort", "--name", "-n",
    "--plugin-dir", "--plugin-url", "--debug-file", "--autocompact", "--max-budget-usd",
    "--remote-control-session-name-prefix", "--json-schema",
}
OPTIONAL_VALUE_FLAGS = {"--debug", "-d", "--remote-control", "--prompt-suggestions"}
# Variadic in commander, but a prompt (which has spaces) must never be taken as a value.
VARIADIC_FLAGS = {
    "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools",
    "--add-dir", "--mcp-config", "--betas", "--tools", "--file",
}
DROP_WITH_VALUE = {"--resume", "-r", "--session-id", "--output-format", "--input-format"}
DROP_OPTIONAL_VALUE = {"--worktree", "-w", "--cloud", "--teleport", "--from-pr", "--tmux"}
DROP_FLAGS = {"--continue", "-c", "--fork-session", "--print", "-p", "--bg", "--background",
              "--desktop"}
KEEP_ENV = re.compile(r"^(ANTHROPIC_|CLAUDE_|AWS_|GOOGLE_|VERTEX_|DISABLE_|MAX_|BASH_DEFAULT|HTTPS?_PROXY|NO_PROXY)")
SKIP_ENV = {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_CHILD_SESSION"}


# ───────────────────────────── data ─────────────────────────────

def sh(*args, check=False):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if check and r.returncode != 0:
        return None
    return r.stdout


def tmux_panes():
    """Map tty -> pane info for every tmux pane."""
    out = sh("tmux", "list-panes", "-a", "-F",
             "#{pane_tty}\t#{pane_id}\t#{session_name}\t#{window_index}\t#{window_name}\t#{session_attached}",
             check=True)
    panes = {}
    for line in (out or "").splitlines():
        parts = line.split("\t")
        if len(parts) == 6:
            tty, pid, sess, widx, wname, att = parts
            panes[tty] = dict(pane=pid, session=sess, window=widx, wname=wname, attached=att != "0")
    return panes


def proc_alive(pid, proc_start):
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
    except OSError:
        return False
    # field 22 (starttime) — guards against PID reuse. comm may contain spaces, so split after ')'.
    fields = stat.rsplit(")", 1)[-1].split()
    return not proc_start or fields[19] == str(proc_start)


def proc_tty(pid):
    try:
        return os.readlink(f"/proc/{pid}/fd/0")
    except OSError:
        return None


def load_agents():
    panes = tmux_panes()
    by_pane = {p["pane"]: p for p in panes.values()}
    agents = []
    for path in glob.glob(os.path.join(SESSIONS_DIR, "*.json")):
        try:
            with open(path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        pid = d.get("pid")
        if str(d.get("entrypoint", "")).startswith("sdk"):  # claude -p / SDK runs, incl. our summarizer
            continue
        if not pid or not proc_alive(pid, d.get("procStart")):
            continue
        tty = proc_tty(pid)
        pane = panes.get(tty)
        if pane is None and d.get("tmux"):  # fall back to what claude recorded
            pane = by_pane.get(d["tmux"].rsplit(".", 1)[-1])
        agents.append(dict(
            pid=pid,
            sid=d.get("sessionId", ""),
            name=d.get("name") or os.path.basename(d.get("cwd", "")) or str(pid),
            status=d.get("status", "?"),
            cwd=d.get("cwd", ""),
            updated=(d.get("statusUpdatedAt") or d.get("updatedAt") or 0) / 1000,
            started=(d.get("startedAt") or 0) / 1000,
            version=d.get("version", ""),
            proc_start=d.get("procStart"),
            tty=tty,
            pane=pane,
        ))
    agents.sort(key=lambda a: (a["pane"] is None, a["name"].lower()))
    return agents


def transcript_path(a):
    slug = re.sub(r"[^A-Za-z0-9]", "-", a["cwd"])
    p = os.path.join(PROJECTS_DIR, slug, a["sid"] + ".jsonl")
    if os.path.exists(p):
        return p
    hits = glob.glob(os.path.join(PROJECTS_DIR, "*", a["sid"] + ".jsonl"))
    return hits[0] if hits else None


_dcache = {}
_TITLE_RE = re.compile(rb'"type":"ai-title".*?"aiTitle":"((?:[^"\\]|\\.)*)"')


def _last_title(buf):
    m = None
    for m in _TITLE_RE.finditer(buf):
        pass
    return json.loads(b'"' + m.group(1) + b'"') if m else None


def _first_prompt(path):
    with open(path, "rb") as f:
        for i, line in enumerate(f):
            if i > 400:
                break
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") != "user" or d.get("isMeta"):
                continue
            c = (d.get("message") or {}).get("content")
            text = c if isinstance(c, str) else " ".join(
                x.get("text", "") for x in (c or []) if isinstance(x, dict) and x.get("type") == "text")
            text = " ".join(text.split())
            if text and not text.startswith("<"):
                return re.sub(r"(?:~|/)[\w.@/-]*/([\w.@-]+)", r"\1", text)  # /a/b/c.md -> c.md
    return None


def describe(a):
    """Short description: Claude Code's own AI title for the session, else its first prompt.

    Reads only new transcript bytes after the first call (transcripts can be hundreds of MB)."""
    p = transcript_path(a)
    if not p:
        return ""
    try:
        size = os.path.getsize(p)
    except OSError:
        return ""
    c = _dcache.get(a["sid"])
    if c is None or c["path"] != p or size < c["offset"]:
        start = max(0, size - 4 * 1024 * 1024)
        with open(p, "rb") as f:
            f.seek(start)
            title = _last_title(f.read())
            if title is None and start > 0:  # rare: no title near the end, scan it all once
                f.seek(0)
                for line in f:
                    if b'"ai-title"' in line[:120]:
                        title = _last_title(line) or title
        c = _dcache[a["sid"]] = dict(path=p, offset=size, title=title,
                                     first=None if title else _first_prompt(p))
    elif size > c["offset"]:
        with open(p, "rb") as f:
            f.seek(c["offset"])
            new = f.read(size - c["offset"])
        cut = new.rfind(b"\n") + 1  # leave a partially written line for next time
        title = _last_title(new[:cut])
        if title:
            c["title"] = title
        c["offset"] += cut
    return c["title"] or c["first"] or ""


def recent_context(a, max_msgs=8, per_msg=700, max_chars=5000):
    """Recent conversation (texts + a few tool calls) for the summarizer."""
    p = transcript_path(a)
    if not p:
        return ""
    size = os.path.getsize(p)
    with open(p, "rb") as f:
        f.seek(max(0, size - 1024 * 1024))
        lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    msgs, tools, last_prompt = [], [], None
    for line in reversed(lines):
        if last_prompt is None and '"type":"last-prompt"' in line[:40]:
            try:
                last_prompt = json.loads(line).get("lastPrompt") or ""
            except ValueError:
                pass
        if len(msgs) >= max_msgs:
            if last_prompt is not None:
                break
            continue
        if '"type":"user"' not in line and '"type":"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") not in ("user", "assistant") or d.get("isMeta") or d.get("isCompactSummary"):
            continue
        c = (d.get("message") or {}).get("content")
        parts = [c] if isinstance(c, str) else []
        for x in c if isinstance(c, list) else []:
            if not isinstance(x, dict):
                continue
            if x.get("type") == "text":
                parts.append(x.get("text", ""))
            elif x.get("type") == "tool_use" and len(tools) < 4:
                inp = x.get("input") or {}
                hint = inp.get("description") or inp.get("file_path") or inp.get("command") or ""
                tools.append(f"{x.get('name')}: {str(hint)[:120]}")
        text = " ".join(" ".join(parts).split())
        if text and not text.startswith("<"):
            who = "agent" if d["type"] == "assistant" else (
                "other session" if text.startswith("Another Claude session") else "user")
            msgs.append(f"{who}: {text[:per_msg]}")
    out = "\n".join(reversed(msgs))
    if last_prompt:
        out = f"Last thing the human asked: {' '.join(last_prompt.split())[:400]}\n\n" + out
    if tools:
        out += "\nlatest tool calls: " + " | ".join(reversed(tools))
    return out[-max_chars:]


class Summarizer:
    """Live 'what is it doing' lines from Haiku, generated in the background and cached on disk."""

    PATH = os.path.join(HOME, ".cache", "ccon", "summaries.json")
    MIN_INTERVAL = 120   # never re-summarize an agent more often than this
    BUSY_STALE = 600     # while busy, only refresh a summary this old
    SYSTEM = ("You write status lines for a dashboard of AI coding agents. Given an agent's topic and "
              "recent conversation, reply with ONE line of at most 8 words saying what it is working on "
              "right now, or just finished. Describe the human's main task; ignore housekeeping such as "
              "saving notes or memory, or replying to other sessions, unless that is the whole job. "
              "Start with an -ing verb, e.g. 'Adding retry logic to the upload client'. Be specific and "
              "name the thing. Never write 'status', 'the agent' or 'the user'. English. No period, "
              "no quotes. Output only the line.")

    def __init__(self, enabled=True):
        import concurrent.futures
        import threading
        self.enabled = enabled and bool(sh("which", "claude"))
        self.error = None
        self.lock = threading.Lock()
        self.inflight = set()
        self.procs = set()
        self.stopping = False
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        try:
            with open(self.PATH) as f:
                self.cache = json.load(f)
        except (OSError, ValueError):
            self.cache = {}
        cutoff = time.time() - 14 * 86400
        self.cache = {k: v for k, v in self.cache.items() if v.get("at", 0) > cutoff}

    def stop(self):
        """Quit fast: drop queued summaries and kill the ones in flight."""
        self.stopping = True
        self.pool.shutdown(wait=False, cancel_futures=True)
        for p in list(self.procs):
            try:
                p.kill()
            except OSError:
                pass

    def get(self, sid):
        return (self.cache.get(sid) or {}).get("text")

    def busy(self):
        return len(self.inflight)

    def consider(self, a):
        if not self.enabled or a["sid"] in self.inflight:
            return
        p = transcript_path(a)
        if not p:
            return
        mtime = os.path.getmtime(p)
        c = self.cache.get(a["sid"], {})
        now = time.time()
        if c.get("mtime") == mtime or now - c.get("at", 0) < self.MIN_INTERVAL:
            return
        if a["status"] == "busy" and c.get("text") and now - c.get("at", 0) < self.BUSY_STALE:
            return
        ctx = recent_context(a)
        fp = str(hash(ctx))
        if not ctx or fp == c.get("fp"):
            c["mtime"] = mtime
            return
        self.inflight.add(a["sid"])
        self.pool.submit(self._run, a["sid"], a.get("topic", ""), ctx, fp, mtime)

    def _run(self, sid, topic, ctx, fp, mtime):
        env = {k: v for k, v in os.environ.items()
               if k not in SKIP_ENV and k not in ("TMUX", "TMUX_PANE")}
        os.makedirs(os.path.dirname(self.PATH), exist_ok=True)
        text = None
        if self.stopping:
            return
        try:
            proc = subprocess.Popen(
                ["claude", "-p", "--model", "haiku", "--setting-sources=", "--strict-mcp-config",
                 "--no-session-persistence", "--tools", "", "--system-prompt", self.SYSTEM,
                 "--output-format", "json", f"Topic: {topic or '(none)'}\n\nRecent:\n{ctx}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env,
                cwd=os.path.dirname(self.PATH), stdin=subprocess.DEVNULL)
            self.procs.add(proc)
            try:
                out, _ = proc.communicate(timeout=90)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            finally:
                self.procs.discard(proc)
            if self.stopping:
                return
            d = json.loads(out or "{}")
            if d.get("is_error"):
                self.error = str(d.get("result"))[:80]
            else:
                text = " ".join(str(d.get("result", "")).split()[:10]).strip(" .\"'") or None
                self.error = None
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            self.error = f"summary failed: {e}"[:80]
        with self.lock:
            old = self.cache.get(sid, {})
            self.cache[sid] = dict(text=text or old.get("text"), fp=fp if text else old.get("fp"),
                                   mtime=mtime if text else old.get("mtime"), at=time.time())
            self.inflight.discard(sid)
            tmp = self.PATH + ".tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(self.cache, f)
                os.replace(tmp, self.PATH)
            except OSError:
                pass


_tcache = {}


def transcript_tail(a):
    """Last user prompt + last assistant text, from the tail of the transcript."""
    p = transcript_path(a)
    if not p:
        return ["(no transcript found)"]
    try:
        st = os.stat(p)
    except OSError:
        return ["(no transcript found)"]
    key = (p, st.st_mtime, st.st_size)
    if _tcache.get(a["sid"], (None,))[0] == key:
        return _tcache[a["sid"]][1]
    with open(p, "rb") as f:
        f.seek(max(0, st.st_size - 768 * 1024))
        lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    user = assistant = None
    for line in reversed(lines):
        if user and assistant:
            break
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") not in ("user", "assistant") or d.get("isMeta") or d.get("isCompactSummary"):
            continue
        c = (d.get("message") or {}).get("content")
        if isinstance(c, str):
            text = c
        else:
            text = "\n".join(x.get("text", "") for x in (c or []) if isinstance(x, dict) and x.get("type") == "text")
        text = text.strip()
        if not text:
            continue
        if d["type"] == "assistant" and assistant is None:
            assistant = text
        elif d["type"] == "user" and user is None and not text.startswith("<"):
            user = text
    out = []
    if user:
        out += ["› " + user.splitlines()[0], ""]
    out += (assistant or "(no reply yet)").splitlines()
    _tcache[a["sid"]] = (key, out)
    return out


def pane_capture(a):
    out = sh("tmux", "capture-pane", "-p", "-J", "-t", a["pane"]["pane"])
    lines = (out or "").rstrip("\n").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


# ───────────────────────────── actions ─────────────────────────────

def in_tmux():
    return bool(os.environ.get("TMUX"))


CLIENT_OVERRIDE = None


def my_client():
    """The tmux client currently showing ccon (works in a normal pane and in display-popup).

    Never let tmux guess: with no client on our session it would pick some other terminal."""
    if CLIENT_OVERRIDE:
        return CLIENT_OVERRIDE
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        # Inside display-popup there is no TMUX_PANE and tmux can't reliably tell which client
        # owns the popup, so the binding must pass --client '#{client_name}' (see README).
        return None
    sess = (sh("tmux", "display-message", "-p", "-t", pane, "#{session_id}") or "").strip()
    out = sh("tmux", "list-clients", "-t", sess, "-F", "#{client_activity} #{client_name}", check=True)
    clients = sorted(l.split(" ", 1) for l in (out or "").splitlines() if " " in l)
    return clients[-1][1] if clients else None


def jump(a):
    """Bring the agent's tmux pane to front.

    Returns 'exec' if we must attach (outside tmux), 'switched', or 'noclient'."""
    p = a["pane"]
    if in_tmux():
        client = my_client()
        if not client:
            return "noclient"
        sh("tmux", "select-window", "-t", p["pane"])
        sh("tmux", "select-pane", "-t", p["pane"])
        sh("tmux", "switch-client", "-c", client, "-t", p["session"])
        return "switched"
    sh("tmux", "select-window", "-t", p["pane"])
    sh("tmux", "select-pane", "-t", p["pane"])
    return "exec"


def focus_terminal(a):
    """Best effort: raise an X window whose title contains the agent name."""
    out = sh("wmctrl", "-l")
    if not out:
        return False
    for line in out.splitlines():
        parts = line.split(None, 3)
        # Claude titles its terminal "<spinner/✳> <name>"; match the name exactly after the glyph.
        title = re.sub(r"^\W+", "", parts[3] if len(parts) == 4 else "").lower()
        name = a["name"].lower()
        if title == name or title.startswith(name + " "):
            sh("wmctrl", "-i", "-a", parts[0])
            return True
    return False


def rebuild_cmd(pid, sid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [x.decode() for x in f.read().split(b"\0") if x]
    except OSError:
        argv = ["claude"]
    return rebuild_argv(argv, sid)


def rebuild_argv(argv, sid):
    """Original claude argv -> same flags, no prompt / session selectors, plus --resume sid."""
    out, i = ["claude"], 1
    while i < len(argv):
        t = argv[i]
        flag = t.split("=", 1)[0]
        has_val = "=" in t
        nxt_is_val = i + 1 < len(argv) and not argv[i + 1].startswith("-")
        if flag in DROP_FLAGS:
            i += 1
        elif flag in DROP_WITH_VALUE:
            i += 1 if has_val else 2
        elif flag in DROP_OPTIONAL_VALUE:
            i += 1 if has_val or not nxt_is_val else 2
        elif flag in VARIADIC_FLAGS and not has_val:
            out += argv[i:i + 2]
            i += 2
            while i < len(argv) and not argv[i].startswith("-") and " " not in argv[i]:
                out.append(argv[i])
                i += 1
        elif flag in VALUE_FLAGS and not has_val:
            out += argv[i:i + 2]
            i += 2
        elif flag in OPTIONAL_VALUE_FLAGS and not has_val and nxt_is_val and " " not in argv[i + 1]:
            out += argv[i:i + 2]
            i += 2
        elif t.startswith("-"):
            out.append(t)
            i += 1
        else:
            i += 1  # positional prompt — never replay it
    return out + ["--resume", sid]


def proc_env(pid):
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            raw = f.read().split(b"\0")
    except OSError:
        return {}
    env = {}
    for kv in raw:
        k, _, v = kv.decode("utf-8", "replace").partition("=")
        if KEEP_ENV.match(k) and k not in SKIP_ENV:
            env[k] = v
    return env


def tmux_session_name(name):
    base = re.sub(r"[.:\s]+", "-", name).strip("-") or "agent"
    existing = set((sh("tmux", "list-sessions", "-F", "#{session_name}") or "").split())
    n, i = base, 2
    while n in existing:
        n, i = f"{base}-{i}", i + 1
    return n


def move_to_tmux(a):
    """Stop a terminal-hosted agent and resume it in a fresh detached tmux session."""
    if a["status"] != "idle":
        return None, f"{a['name']} is {a['status']} — wait until it's idle"
    cmd = rebuild_cmd(a["pid"], a["sid"])
    if not transcript_path(a):  # nothing said yet, so nothing to resume
        cmd = cmd[:-2]
    env = proc_env(a["pid"])
    try:
        os.kill(a["pid"], signal.SIGTERM)
    except OSError as e:
        return None, f"could not stop pid {a['pid']}: {e}"
    for _ in range(50):
        if not os.path.exists(f"/proc/{a['pid']}"):
            break
        time.sleep(0.1)
    else:
        return None, f"pid {a['pid']} did not exit; not starting a duplicate"
    sess = tmux_session_name(a["name"])
    args = ["tmux", "new-session", "-d", "-s", sess, "-c", a["cwd"]]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    args.append("bash -c " + shlex.quote(shlex.join(cmd) + "; exec bash"))
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0:
        return None, f"tmux failed: {r.stderr.strip()} — resume manually: {shlex.join(cmd)}"
    return sess, f"moved {a['name']} → tmux session '{sess}'"


def kill_plan(a):
    """What killing this agent will close: ('session', name), ('pane', id) or (None, None)."""
    p = a["pane"]
    if not p:
        return None, None
    out = sh("tmux", "list-panes", "-s", "-t", p["session"], "-F", "#{pane_id}", check=True)
    panes = (out or "").split()
    if panes == [p["pane"]]:
        return "session", p["session"]
    return "pane", p["pane"]


def kill_agent(a, plan):
    """Stop the agent (SIGTERM, then SIGKILL after 5 s), then close its tmux pane or session."""
    pid = a["pid"]
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError as e:
        return f"could not stop {a['name']}: {e}"
    for _ in range(50):
        if not proc_alive(pid, a.get("proc_start")):
            break
        time.sleep(0.1)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    kind, target = plan
    if kind == "session":
        sh("tmux", "kill-session", "-t", target)
        closed = f" and closed tmux session '{target}'"
    elif kind == "pane":
        sh("tmux", "kill-pane", "-t", target)
        closed = " and closed its tmux pane"
    else:
        closed = ""
    return f"killed {a['name']}{closed} · resume later: claude --resume {a['sid']}"


# ───────────────────────────── demo ─────────────────────────────

DEMO = False

_DEMO_PANE = """\
● I'll add the limiter as middleware so every /v2 route gets it without touching
  the handlers. Limits come from config, keyed by API token.

● Write(src/middleware/rateLimit.ts)
  ⎿  Wrote 48 lines to src/middleware/rateLimit.ts

● Update(src/routes/v2/index.ts)
  ⎿  Updated src/routes/v2/index.ts with 2 additions

● Bash(npm test -- rateLimit)
  ⎿  Running…

✻ Running tests… (38s · ↓ 2.1k tokens)

────────────────────────────────────────────────────────────────────────────────
❯
────────────────────────────────────────────────────────────────────────────────
"""

# name, status, minutes since update, tmux "session:window" or None, project, topic, doing
_DEMO_AGENTS = [
    ("api-gateway", "busy", 0, "work:1", "code/api-gateway", "Rate limiting for public API",
     "Adding token-bucket rate limiting to /v2 routes"),
    ("data-pipeline", "busy", 2, "data:0", "code/data-pipeline", "Events warehouse backfill",
     "Backfilling March events into DuckDB"),
    ("docs", "idle", 6, "work:2", "code/docs-site", "Docs site migration",
     "Migrating remaining guides from Docusaurus to Astro"),
    ("infra", "shell", 1, "ops:0", "code/infra", "Staging VPC upgrade",
     "Planning the Terraform 1.9 upgrade for staging"),
    ("parser-bench", "idle", 41, "work:3", "code/fastjson", "JSON parser performance",
     "Benchmarking the SIMD parser against serde_json"),
    ("release-bot", "idle", 180, "ops:1", "code/release-bot", "Changelog automation",
     "Generating 2.4.0 release notes from merged PRs"),
    ("mobile-app", "idle", 12, None, "code/mobile-app", "Settings screen polish",
     "Fixing dark-mode contrast on the iOS settings screen"),
    ("blog", "idle", 95, None, "writing/blog", "Blog post draft",
     "Drafting a post on structured concurrency"),
    ("scratch-7c", "idle", 1500, None, "scratch", "WebGPU experiment",
     "Prototyping a WebGPU particle demo"),
]

_DEMO_TAIL = {
    "mobile-app": ["› the toggles are unreadable in dark mode", "",
                   "Fixed. The toggle labels used a hard-coded #333, so in dark mode they sat at a "
                   "1.6:1 contrast ratio. They now use the semantic `label` color and pass WCAG AA "
                   "in both themes.", "",
                   "I also found the same hard-coded color in two other screens (Profile and "
                   "Notifications). Want me to fix those as well?"],
}


def demo_agents():
    now = time.time()
    out = []
    for i, (name, status, mins, where, proj, topic, doing) in enumerate(_DEMO_AGENTS):
        pane = None
        if where:
            sess, win = where.split(":")
            pane = dict(pane=f"%{11 + i}", session=sess, window=win, wname="claude", attached=True)
        out.append(dict(
            pid=41200 + i * 137, sid=f"demo-{i}", name=name, status=status,
            cwd=os.path.join(HOME, proj), updated=now - mins * 60, started=now - (mins + 50) * 60 - i * 900,
            version="", tty=f"/dev/pts/{4 + i}", pane=pane, topic=topic, demo_doing=doing,
            preview=(_DEMO_PANE.splitlines() if i == 0 else ["● " + doing + ".", "", "❯"]) if pane
            else _DEMO_TAIL.get(name, ["› " + topic.lower(), "", doing + "."]),
        ))
    return out


class DemoSummarizer:
    error = None

    def __init__(self):
        self.text = {}

    def consider(self, a):
        self.text[a["sid"]] = a.get("demo_doing")

    def get(self, sid):
        return self.text.get(sid)

    def busy(self):
        return 0

    def stop(self):
        pass


# ───────────────────────────── UI ─────────────────────────────

STATUS_COLOR = {"busy": 2, "idle": 3, "shell": 4}
ATTN = re.compile(r"wait|perm|input|ask|block", re.I)


def ago(ts):
    if not ts:
        return ""
    s = max(0, int(time.time() - ts))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit}"
    return f"{s}s"


def short(path):
    return "~" + path[len(HOME):] if path.startswith(HOME) else path


class App:
    def __init__(self, scr, popup, state):
        self.scr, self.popup, self.state = scr, popup, state
        self.summ = state.setdefault(
            "summ", DemoSummarizer() if DEMO else Summarizer(enabled=not state.get("no_ai")))
        self.agents, self.sel_pid, self.top = [], state.get("sel_pid"), 0
        self.filter, self.filtering = state.get("filter", ""), False
        self.msg, self.msg_t = state.pop("msg", ""), time.time()
        self.confirm = None
        self.last_load = 0
        curses.curs_set(0)
        curses.use_default_colors()
        for i, c in enumerate([curses.COLOR_CYAN, curses.COLOR_YELLOW, curses.COLOR_GREEN,
                               curses.COLOR_MAGENTA, curses.COLOR_RED, curses.COLOR_BLUE], 1):
            curses.init_pair(i, c, -1)
        scr.timeout(250)

    def flash(self, m):
        self.msg, self.msg_t = m, time.time()

    def visible(self):
        f = self.filter.lower()
        return [a for a in self.agents if not f or f in a["name"].lower() or f in a["cwd"].lower() or f in a["topic"].lower()
                or f in (self.summ.get(a["sid"]) or "").lower()
                or (a["pane"] and f in a["pane"]["session"].lower())]

    def selected(self, vis):
        for i, a in enumerate(vis):
            if a["pid"] == self.sel_pid:
                return i
        return 0 if vis else -1

    def reload(self):
        self.agents = demo_agents() if DEMO else load_agents()
        for a in self.agents:
            try:
                if not DEMO:
                    a["topic"] = describe(a)
                self.summ.consider(a)
            except OSError:
                a.setdefault("topic", "")
        self.last_load = time.time()

    def draw(self):
        scr = self.scr
        scr.erase()
        H, W = scr.getmaxyx()
        vis = self.visible()
        si = self.selected(vis)
        if si >= 0:
            self.sel_pid = vis[si]["pid"]

        n_tmux = sum(1 for a in self.agents if a["pane"])
        n_busy = sum(1 for a in self.agents if a["status"] == "busy")
        head = f" CCon  {len(self.agents)} agents · {n_busy} busy · {n_tmux} in tmux "
        if DEMO:
            head += "· demo "
        if self.summ.busy():
            head += f"· summarizing {self.summ.busy()}… "
        elif self.summ.error:
            head += f"· AI summary: {self.summ.error} "
        scr.addnstr(0, 0, head.ljust(W), W, curses.A_REVERSE | curses.A_BOLD)

        list_h = max(3, min(len(vis) + 1, (H - 4) // 2))
        nw = min(18, max([len(a["name"]) for a in self.agents] + [4]))
        show_proj = W >= 130
        cols = f"   {'NAME':<{nw}} {'STATUS':<6} {'AGE':>4}  {'WHERE':<16} "
        if show_proj:
            cols += f"{'PROJECT':<24} "
        cols += "DOING"
        scr.addnstr(1, 0, cols, W - 1, curses.A_DIM)
        rows = list_h - 1
        if si >= 0:
            if si < self.top:
                self.top = si
            elif si >= self.top + rows:
                self.top = si - rows + 1
        for r, a in enumerate(vis[self.top:self.top + rows]):
            y = 2 + r
            is_sel = self.top + r == si
            attr = curses.A_REVERSE if is_sel else 0
            st = a["status"]
            cp = 5 if ATTN.search(st) else STATUS_COLOR.get(st, 1)
            where = f"{a['pane']['session']}:{a['pane']['window']}" if a["pane"] else "terminal"
            scr.addnstr(y, 0, " " * (W - 1), W - 1, attr)
            scr.addnstr(y, 1, "●", 1, curses.color_pair(cp) | attr | curses.A_BOLD)
            x = 2

            def put(text, a_):
                nonlocal x
                if x < W - 1:
                    scr.addnstr(y, x, text, W - 1 - x, a_)
                x += len(text)

            name = a["name"] if len(a["name"]) <= nw else a["name"][:nw - 1] + "…"
            # the selected row is one plain reverse bar; colors/dim only on unselected rows
            def look(extra):
                return attr if is_sel else extra

            put(f" {name:<{nw}} ", attr | curses.A_BOLD)
            put(f"{st[:6]:<6} ", look(curses.color_pair(cp)))
            put(f"{ago(a['updated']):>4}  ", look(curses.A_DIM))
            put(f"{where[:16]:<16} ", look(curses.color_pair(1) if a["pane"] else curses.A_DIM))
            if show_proj:
                proj = short(a["cwd"])
                put(f"{proj if len(proj) <= 24 else '…' + proj[-23:]:<24} ", look(curses.A_DIM))
            doing = self.summ.get(a["sid"])
            put(doing or a["topic"], attr if doing else look(curses.A_DIM))
        if not vis:
            scr.addnstr(2, 3, "no agents match" if self.filter else "no live agents", W - 4, curses.A_DIM)

        # preview
        py = 1 + list_h
        if si >= 0 and py < H - 2:
            a = vis[si]
            src = f"tmux {a['pane']['pane']}" if a["pane"] else "last messages (not in tmux)"
            topic = f"{a['topic'][:40]} · " if a["topic"] else ""
            title = f"─ {a['name']} · {topic}{short(a['cwd'])} · {src} · pid {a['pid']} · up {ago(a['started'])} "
            scr.addnstr(py, 0, title.ljust(W, "─"), W - 1, curses.color_pair(6))
            ph = H - py - 2
            if a["pane"]:
                lines = a["preview"] if DEMO else pane_capture(a)
                body = [l[:W - 2] for l in lines][-ph:]
            else:
                body = []
                for l in a["preview"] if DEMO else transcript_tail(a):
                    body += textwrap.wrap(l, W - 3) or [""]
                body = body[:ph]
            for i, l in enumerate(body):
                scr.addnstr(py + 1 + i, 1, l, W - 2)

        # footer
        if self.confirm:
            foot, fattr = self.confirm[0], curses.color_pair(5) | curses.A_BOLD
        elif self.filtering:
            foot, fattr = f" /{self.filter}▏  (Enter keep · Esc clear)", curses.A_BOLD
        elif self.msg and time.time() - self.msg_t < 4:
            foot, fattr = " " + self.msg, curses.color_pair(2)
        else:
            foot = " ↑↓ move · ⏎ open · / filter · m move to tmux · x kill · r refresh · q quit"
            if self.filter:
                foot += f"   [filter: {self.filter}]"
            fattr = curses.A_DIM
        scr.addnstr(H - 1, 0, foot.ljust(W - 1), W - 1, fattr)
        scr.refresh()
        return vis, si

    def run(self):
        try:
            return self._run()
        finally:  # remembered across attach/detach round trips
            self.state.update(sel_pid=self.sel_pid, filter=self.filter)

    def _run(self):
        self.reload()
        while True:
            if time.time() - self.last_load > REFRESH_S:
                self.reload()
            vis, si = self.draw()
            try:
                k = self.scr.get_wch()
            except curses.error:
                continue
            if k == curses.KEY_RESIZE:
                continue

            if self.confirm:
                _, action = self.confirm
                self.confirm = None
                if k in ("y", "Y"):
                    res = action()
                    if res:
                        return res
                continue

            if self.filtering:
                if k in ("\n", "\r", curses.KEY_ENTER):
                    self.filtering = False
                elif k == "\x1b":
                    self.filter, self.filtering = "", False
                elif k in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    self.filter = self.filter[:-1]
                elif isinstance(k, str) and k.isprintable():
                    self.filter += k
                continue

            if k in ("q", "\x1b"):
                if k == "\x1b" and self.filter:
                    self.filter = ""
                    continue
                return None
            if k in (curses.KEY_DOWN, "j") and vis:
                self.sel_pid = vis[min(si + 1, len(vis) - 1)]["pid"]
            elif k in (curses.KEY_UP, "k") and vis:
                self.sel_pid = vis[max(si - 1, 0)]["pid"]
            elif k in (curses.KEY_HOME, "g") and vis:
                self.sel_pid = vis[0]["pid"]
            elif k in (curses.KEY_END, "G") and vis:
                self.sel_pid = vis[-1]["pid"]
            elif k == "/":
                self.filtering = True
            elif k == "r":
                self.reload()
                self.flash("refreshed")
            elif k in ("\n", "\r", curses.KEY_ENTER) and si >= 0 and DEMO:
                a = vis[si]
                self.flash(f"demo: would switch to tmux {a['pane']['session']}:{a['pane']['window']}"
                           if a["pane"] else f"demo: would focus the terminal window of {a['name']}")
            elif k in ("\n", "\r", curses.KEY_ENTER) and si >= 0:
                a = vis[si]
                if a["pane"]:
                    how = jump(a)
                    if how == "exec":
                        return ("attach", a["pane"]["session"])
                    if how == "noclient":
                        self.flash("can't tell which tmux client is showing ccon — run with --client <tty>")
                        continue
                    if self.popup:
                        return None
                    self.flash(f"switched to {a['pane']['session']} — come back with prefix + L")
                elif focus_terminal(a):
                    self.flash(f"focused terminal window for {a['name']}")
                else:
                    self.flash(f"{a['name']} runs in a plain terminal ({a['tty']}) — press m to move it into tmux")
            elif k == "x" and si >= 0:
                a = vis[si]
                plan = ("session", a["pane"]["session"]) if DEMO and a["pane"] else (
                    (None, None) if DEMO else kill_plan(a))
                what = {"session": f" and close tmux session '{plan[1]}'",
                        "pane": " and close its tmux pane (the session has other panes)",
                        None: " (its terminal tab stays open)"}[plan[0]]
                busy = " — it is BUSY" if a["status"] == "busy" else ""
                if DEMO:
                    def do(a=a, what=what):
                        self.flash(f"demo: would kill {a['name']}{what}")
                else:
                    def do(a=a, plan=plan):
                        import threading

                        def work():
                            self.flash(kill_agent(a, plan))
                            self.last_load = 0  # refresh the list right away
                        self.flash(f"killing {a['name']}…")
                        threading.Thread(target=work, daemon=True).start()
                self.confirm = (f" Kill {a['name']}{what}{busy}? [y/N]", do)
            elif k == "m" and si >= 0:
                a = vis[si]
                if a["pane"]:
                    self.flash(f"{a['name']} is already in tmux")
                elif a["status"] != "idle":
                    self.flash(f"{a['name']} is {a['status']} — wait until it's idle")
                else:
                    def do(a=a):
                        if DEMO:
                            self.flash(f"demo: would stop {a['name']} and resume it in tmux")
                            return None
                        sess, m = move_to_tmux(a)
                        self.flash(m)
                        self.reload()
                        if sess:
                            for b in self.agents:
                                if b["pane"] and b["pane"]["session"] == sess:
                                    self.sel_pid = b["pid"]
                        return None
                    self.confirm = (f" Stop {a['name']} (pid {a['pid']}) and resume it in tmux? [y/N]", do)


def main():
    global CLIENT_OVERRIDE, DEMO
    args = sys.argv[1:]
    popup = "--popup" in args
    if any(x in ("-h", "--help") for x in args):
        print(__doc__)
        return
    if "--version" in args:
        print(f"ccon {__version__}")
        return
    DEMO = "--demo" in args
    if "--client" in args and args.index("--client") + 1 < len(args):
        CLIENT_OVERRIDE = args[args.index("--client") + 1]
    os.environ.setdefault("ESCDELAY", "25")
    state = {"no_ai": "--no-ai" in args}
    while True:
        res = curses.wrapper(lambda scr: App(scr, popup, state).run())
        if not (res and res[0] == "attach"):
            break
        # Outside tmux: attach as a child, so detaching (prefix + d) lands back in ccon.
        subprocess.call(["tmux", "attach-session", "-t", res[1]])
        state["msg"] = f"back from {res[1]} — ⏎ to jump again, q to quit"
    if "summ" in state:
        state["summ"].stop()


if __name__ == "__main__":
    main()
