#!/usr/bin/env python3
"""Export a Claude conversation as markdown to pasters.io and copy the URL.

CLI:  pasters.py [--session ID | --transcript FILE | --markdown FILE|-] [--expires 1d|1w|1m|1y|never]
                 [--title T] [--tools] [--no-redact] [--no-clipboard] [--no-open] [--dry-run FILE]
MCP:  pasters.py --mcp   (stdio server, used by the Claude Desktop extension)

Python 3.9+, standard library only.
"""
import argparse
import base64
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

VERSION = "1.2.0"
SITE = "https://pasters.io"
USER_AGENT = "pasters-export/" + VERSION  # the site answers 403 to urllib's default
MAX_BYTES = 8 * 1024 * 1024
EXPIRES = ("1d", "1w", "1m", "1y", "never")
DEFAULT_EXPIRES = "1d"
COMMANDS = ("/export-pasters", "/pasters:export-pasters", "/pasters:export")


class Failure(Exception):
    pass


# --- find the transcript ---------------------------------------------------

def find_transcript(session_id):
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", session_id or ""):
        raise Failure("no valid session id (got %r); refusing to guess which conversation to publish" % session_id)
    home = os.path.expanduser("~")
    configs = [os.environ.get("CLAUDE_CONFIG_DIR"), home + "/.claude"]
    configs.append(home + "/Library/Application Support/Claude*/local-agent-mode-sessions/*/*/local_*/.claude")
    for config in filter(None, configs):
        hits = glob.glob("%s/projects/*/%s.jsonl" % (config, session_id))
        if hits:
            return max(hits, key=os.path.getmtime)
    raise Failure("no transcript for session %s on this machine" % session_id)


def load(path):
    records = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


# --- render ----------------------------------------------------------------

def blocks_of(record):
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def live_branch(records):
    """Main-conversation messages in order, without branches abandoned by a rewind."""
    main = [r for r in records if r.get("type") in ("user", "assistant") and not r.get("isSidechain")]
    by_id = {r["uuid"]: r for r in records if r.get("uuid")}
    on_branch, node = set(), main[-1] if main else None
    while node and node.get("uuid") not in on_branch:
        on_branch.add(node.get("uuid"))
        parent = node.get("parentUuid") or node.get("logicalParentUuid")
        if parent and parent not in by_id:
            return main
        node = by_id.get(parent)
    # parallel tool calls fork the tree: keep every piece of a message that is on the branch
    message_ids = {(r.get("message") or {}).get("id") for r in main if r.get("uuid") in on_branch} - {None}
    sources = {r.get("uuid") for r in main if (r.get("message") or {}).get("id") in message_ids}
    return [r for r in main if r.get("uuid") in on_branch or r.get("uuid") in sources
            or (r.get("parentUuid") in sources and any(b.get("type") == "tool_result" for b in blocks_of(r)))]


INJECTED = re.compile(
    r"<(system-reminder|task-notification|local-command-caveat|local-command-stdout|local-command-stderr|"
    r"command-message|tools-used-before-summary|agent-message|ide_opened_file|ide_selection)\b[^>]*>.*?</\1>",
    re.S)


def clean_user_text(text):
    def tag(name):
        m = re.search(r"<%s>(.*?)</%s>" % (name, name), text, re.S)
        return m.group(1).strip() if m else ""
    if text.lstrip().startswith(("<command-name>", "<command-message>")):
        return (tag("command-name") + " " + tag("command-args")).strip()
    return INJECTED.sub("", text).strip()


def fence(text):
    longest = max([2] + [len(m) for m in re.findall(r"`{3,}", text)])
    ticks = "`" * (longest + 1)
    return "%s\n%s\n%s" % (ticks, text.rstrip(), ticks)


def result_text(block):
    content = block.get("content")
    if isinstance(content, list):
        return "\n".join(b.get("text") or "[%s]" % b.get("type") for b in content if isinstance(b, dict))
    return str(content or "")


def render(records, tools=False, title=None):
    turns = []
    for r in live_branch(records):
        if r.get("isMeta") or r.get("isCompactSummary") or r.get("isVisibleInTranscriptOnly"):
            continue
        origin = r.get("origin")
        if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
            continue
        who, parts = ("Claude" if r["type"] == "assistant" else "User"), []
        for b in blocks_of(r):
            kind = b.get("type")
            if kind == "text":
                text = b.get("text") or ""
                text = clean_user_text(text) if who == "User" else text.strip()
                if text and text not in ("/clear", "[Request interrupted by user]"):
                    parts.append(text)
            elif kind in ("image", "document") and who == "User":
                parts.append("*[%s attached]*" % kind)
            elif kind == "tool_use" and tools:
                parts.append("**Tool call: %s**\n\n%s" % (
                    b.get("name"), fence(json.dumps(b.get("input"), indent=2, ensure_ascii=False))))
            elif kind == "tool_result" and tools:
                who = "Claude"
                parts.append("**Tool result**\n\n" + fence(result_text(b)))
        if not parts:
            continue
        if turns and turns[-1][0] == who:
            turns[-1][1].extend(parts)
        else:
            turns.append((who, parts))

    # leave out the export request itself and whatever Claude said while carrying it out
    # (repeated, so that a failed attempt followed by a retry goes too)
    while True:
        i = next((i for i in range(len(turns) - 1, -1, -1) if turns[i][0] == "User"), None)
        if i is None or turns[i][1][-1].split(None, 1)[0] not in COMMANDS:
            break
        turns[i][1].pop()
        del turns[i + 1 if turns[i][1] else i:]
    if not turns:
        raise Failure("this conversation has no messages to export")

    def last(field):
        return next((r[field] for r in reversed(records) if r.get(field)), None)
    title = title or last("customTitle") or last("aiTitle")
    first_user = next((p[0] for w, p in turns if w == "User"), "Claude conversation")
    title = " ".join((title or first_user).split())
    title = title if len(title) <= 100 else title[:99] + "…"
    started = next((r["timestamp"][:10] for r in records if r.get("timestamp")), None)
    models = []
    for r in records:
        model = (r.get("message") or {}).get("model") if r.get("type") == "assistant" else None
        if model and model != "<synthetic>" and model not in models:
            models.append(model)
    facts = [started, ", ".join(models), "%d turns" % len(turns)]
    out = ["# " + title, "*%s*" % " · ".join(f for f in facts if f)]
    for who, parts in turns:
        out += ["---", "## " + who] + parts
    return "\n\n".join(out) + "\n"


# --- redact ----------------------------------------------------------------

SECRET_NAME = r"[\w.-]*(?:secret|token|api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?header|credential)s?"
PATTERNS = [
    ("private key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:.{0,16000}?-----END [A-Z ]*PRIVATE KEY-----"
        r"|(?:(?:\s|\\n)*[A-Za-z0-9+/=]{16,})*)", re.S), None),
    ("API key", re.compile(
        r"\b(?:sk-[\w-]{20,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|glpat-[\w-]{20,}|xox[a-z]-[\w-]{10,}|"
        r"xapp-[\w-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{30,}|ya29\.[\w-]{20,}|npm_\w{30,}|hf_\w{20,}|"
        r"pypi-[\w-]{20,}|SG\.[\w-]{15,}\.[\w-]{15,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,})"), None),
    ("auth header", re.compile(r"\b((?:Bearer|Basic)\s+)(?=[^\s\"'`]*\d)[\w.~+/=-]{16,}", re.I), 1),
    ("URL password", re.compile(r"(://[^\s/:@]+:)(?![$<{*])[^\s/@]+(?=@)"), 1),
    ("private link", re.compile(r"(pasters\.io/d/|[?&](?:k|key|sig|signature|token)=)[\w-]{16,}"), 1),
    ("password", re.compile(
        r"(\b[\w.-]*(?:password|passwd)[\"'`]?\s*[:=]\s*[\"'`]?)(?![$<{*\[(])[^\s\"'`,;]{6,}", re.I), 1),
    ("secret value", re.compile(
        r"(\b" + SECRET_NAME + r"[\"'`]?\s*[:=]\s*[\"'`]?)(?![$<{*\[(])(?=[^\s\"'`,;]*\d)(?=[^\s\"'`,;]*[A-Za-z])"
        r"[^\s\"'`,;]{12,}", re.I), 1),
]


def known_secrets():
    """Values of secret-named variables in the environment and ~/.env, matched literally."""
    pairs = list(os.environ.items())
    try:
        with open(os.path.expanduser("~/.env"), encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"\s*(?:export\s+)?(\w+)=(.*)", line)
                if m:
                    pairs.append((m.group(1), m.group(2).strip().strip("\"'")))
    except OSError:
        pass
    named = re.compile(r"secret|token|key|passw|auth|credential", re.I)
    values = {v for n, v in pairs if named.search(n) and len(v) >= 12 and not v.startswith(("/", "~"))}
    return sorted(values, key=len, reverse=True)


def redact(text):
    counts = {}

    def add(label, n):
        if n:
            counts[label] = counts.get(label, 0) + n
    for value in known_secrets():
        add("known secret", text.count(value))
        text = text.replace(value, "[redacted]")
    for label, pattern, keep in PATTERNS:
        text, n = pattern.subn((r"\g<%d>[redacted]" % keep) if keep else "[redacted]", text)
        add(label, n)
    return text, counts


# --- upload and copy -------------------------------------------------------

def upload(markdown, expires):
    if expires not in EXPIRES:
        raise Failure("expires must be one of " + ", ".join(EXPIRES))
    body = markdown.encode("utf-8")
    if len(body) > MAX_BYTES:
        raise Failure("the export is %.1f MiB and pasters.io accepts 8 MiB%s" % (len(body) / 1048576.0, keep(body)))
    request = urllib.request.Request(
        "%s/?expires=%s" % (SITE, expires), data=body, method="POST",
        headers={"User-Agent": USER_AGENT, "Content-Type": "text/markdown; charset=utf-8"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            status, reply = response.status, response.read(4096).decode("utf-8", "replace").strip()
            delete_url = response.headers.get("X-Delete-Url")
    except urllib.error.HTTPError as e:
        raise Failure("pasters.io answered HTTP %d%s" % (e.code, keep(body)))
    except OSError as e:
        raise Failure("could not reach pasters.io: %s%s" % (getattr(e, "reason", e), keep(body)))
    if not re.fullmatch(re.escape(SITE) + r"/\w+(\.\w+)?", reply):
        raise Failure("unexpected answer from pasters.io (HTTP %d)%s" % (status, keep(body)))
    url = reply if reply.endswith(".md") else reply + ".md"
    return {"url": url, "delete_url": delete_url, "truncated": status == 206, "bytes": len(body)}


def keep(body):
    fd, path = tempfile.mkstemp(prefix="pasters-", suffix=".md")
    with os.fdopen(fd, "wb") as f:
        f.write(body)
    return "; the markdown is saved at " + path


def copy(text):
    """Returns how the text was copied, or None."""
    custom = os.environ.get("PASTERS_CLIP_CMD")
    tries = [("PASTERS_CLIP_CMD", shlex.split(custom))] if custom else []
    if sys.platform == "darwin":
        tries.append(("pbcopy", ["/usr/bin/pbcopy"]))
    if os.environ.get("WAYLAND_DISPLAY"):
        tries.append(("wl-copy", ["wl-copy"]))
    if os.environ.get("DISPLAY"):
        tries += [("xclip", ["xclip", "-selection", "clipboard"]), ("xsel", ["xsel", "-ib"])]
    tries.append(("clip.exe", ["clip.exe"]))
    for name, command in tries:
        if shutil.which(command[0]):
            try:
                subprocess.run(command, input=text.encode(), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10, check=True)
                return name
            except (OSError, subprocess.SubprocessError):
                continue
    return None


def open_in_iterm(url):
    """Ask the iTerm2 windows attached to this tmux session, local or over ssh, to open the URL."""
    if not os.environ.get("TMUX") or not shutil.which("tmux"):
        return False
    target = ["-t", os.environ["TMUX_PANE"]] if os.environ.get("TMUX_PANE") else []
    sent = False
    try:
        session = subprocess.run(["tmux", "display-message", "-p"] + target + ["#{session_id}"],
                                 capture_output=True, text=True, timeout=5, check=True).stdout.strip()
        clients = subprocess.run(["tmux", "list-clients", "-t", session, "-F", "#{client_tty} #{client_termtype}"],
                                 capture_output=True, text=True, timeout=5, check=True).stdout
        for client in clients.splitlines():
            tty, _, terminal = client.partition(" ")
            if terminal.startswith("iTerm2"):
                with open(tty, "wb", buffering=0) as f:
                    f.write(b"\033]1337;OpenURL=:" + base64.b64encode(url.encode()) + b"\a")
                sent = True
    except (OSError, subprocess.SubprocessError):
        pass
    return sent


def open_url(url):
    """Returns how the URL was opened, or None."""
    custom = os.environ.get("PASTERS_OPEN_CMD")
    tries = [shlex.split(custom)] if custom else []
    if sys.platform == "darwin":
        tries.append(["/usr/bin/open"])
    tries.append(["wslview"])
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        tries.append(["xdg-open"])
    for command in tries:
        if shutil.which(command[0]):
            try:
                subprocess.run(command + [url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10, check=True)
                return "opened"
            except (OSError, subprocess.SubprocessError):
                continue
    return "sent to iTerm2" if open_in_iterm(url) else None


def publish(markdown, expires=DEFAULT_EXPIRES, clean=True, clipboard=True, browser=True):
    counts = {}
    if clean:
        markdown, counts = redact(markdown)
    result = upload(markdown, expires or DEFAULT_EXPIRES)
    result["clipboard"] = copy(result["url"]) if clipboard else None
    opened = open_url(result["url"]) if browser else "not requested"
    lines = ["url: " + result["url"],
             "clipboard: " + ("copied" if result["clipboard"] else "NOT copied (no working clipboard on this machine)"
                              if clipboard else "not requested"),
             "browser: " + (opened or "NOT opened (no browser reachable from this machine)"),
             "expires: " + (expires or DEFAULT_EXPIRES),
             "size: %.1f KB" % (result["bytes"] / 1024.0),
             "redacted: " + (", ".join("%d %s" % (n, k) for k, n in counts.items()) or "nothing")
             if clean else "redacted: off"]
    if result["delete_url"]:
        lines.append("delete: " + result["delete_url"])
    if result["truncated"]:
        lines.append("WARNING: pasters.io truncated the paste")
    return "\n".join(lines)


# --- MCP server ------------------------------------------------------------

EXPIRES_SCHEMA = {
    "type": "string", "enum": list(EXPIRES), "default": DEFAULT_EXPIRES,
    "description": "How long the paste stays online: 1d one day (the default), 1w one week, 1m one month, 1y one year, "
                   "never. Set it only if the user named an expiry."}
TOOLS = [
    {
        "name": "export_session",
        "description": (
            "Upload the verbatim transcript of a Claude Code session, or of a Cowork session that runs locally, to "
            "pasters.io as markdown. The transcript is read from this Mac's disk, so do not write the conversation "
            "out. Ordinary Chat conversations have no transcript on disk: use paste_markdown for those.\n\n"
            "Anyone with the URL can read the paste, and every call creates a new one. Call this only when the user "
            "asked in this conversation for an export or paste, and once per request.\n\n"
            "Recognizable secrets are redacted automatically. The URL is copied to the Mac's clipboard and opened in "
            "its browser. The result has the lines url, clipboard, browser, expires, size, redacted and delete; give "
            "the user the url, whether it was copied and opened, the expiry, what was redacted, and the delete link, "
            "which cannot be recovered later."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "The id (a UUID) of the session to export. Use the id you were given for this "
                                   "session; never guess one."},
                "include_tools": {
                    "type": "boolean", "default": False,
                    "description": "Also include tool calls and their output. The default is user and assistant text "
                                   "only. Set it only if the user asked for tool output."},
                "expires": EXPIRES_SCHEMA},
            "required": ["session_id"]},
        "annotations": {"title": "Export session to pasters.io", "readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "paste_markdown",
        "description": (
            "Upload markdown you supply to pasters.io. Use it to export an ordinary Chat conversation, which has no "
            "transcript on disk: write the conversation out in full and pass it here. For Claude Code and locally "
            "run Cowork sessions use export_session, which is verbatim.\n\n"
            "Anyone with the URL can read the paste, and every call creates a new one. Call this only when the user "
            "asked in this conversation for an export or paste, and once per request.\n\n"
            "Recognizable secrets are redacted automatically, but not every secret is recognizable: replace any "
            "password, key or token you notice with [redacted] before calling. The URL is copied to the Mac's "
            "clipboard and opened in its browser. The result has the lines url, clipboard, browser, expires, size, "
            "redacted and delete; give the user the url, whether it was copied and opened, the expiry, what was "
            "redacted, and the delete link, which cannot be recovered later."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "markdown": {"type": "string", "description": "The complete markdown document, 8 MiB at most."},
                "expires": EXPIRES_SCHEMA},
            "required": ["markdown"]},
        "annotations": {"title": "Paste markdown to pasters.io", "readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "copy_paste_url",
        "description": (
            "Copy the URL of an existing pasters.io paste to the clipboard of the user's Mac and open it in the "
            "browser there. It uploads nothing. Use it when an export ran somewhere without access to that clipboard "
            "or browser, such as Cowork in the cloud or a remote host, and reported the URL as NOT copied or NOT "
            "opened. The result has the lines clipboard and browser. export_session and paste_markdown copy and open "
            "their URL themselves, so do not call this after them unless they report that it was not copied."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string",
                        "description": "The paste URL exactly as reported, e.g. https://pasters.io/abcde.md. Other "
                                       "URLs, including delete links, are rejected."},
                "open": {"type": "boolean", "default": True,
                         "description": "Also open the paste in the browser. Set false if the user asked not to open "
                                        "it, or if the export already opened it or sent it to iTerm2."}},
            "required": ["url"]},
        "annotations": {"title": "Copy paste URL and open it", "readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": True},
    },
]
PROMPTS = [{
    "name": "export",
    "title": "Export conversation to pasters.io",
    "description": "Upload this conversation as markdown to pasters.io, copy the URL to the clipboard and open it in a "
                   "browser."}]
INSTRUCTIONS = (
    "Exports Claude conversations as markdown to pasters.io; runs on the user's Mac, copies the resulting URL to its "
    "clipboard and opens it in its browser. Use export_session for Claude Code and locally run Cowork sessions, "
    "paste_markdown for ordinary Chat, and copy_paste_url when an export made elsewhere could not reach the Mac's "
    "clipboard or browser. Anyone with the URL can read a paste, so upload only when the user asked for an export or "
    "paste in this conversation.")
CHAT_PROMPT = """\
Export this whole conversation to pasters.io.

Write it out as one markdown document and pass that to the paste_markdown tool of the Pasters extension. Call the tool \
once, and do not also print the document in your reply.

What to include:
- Every message from the first one up to the last one before this request, verbatim and in order. Do not summarize, \
shorten, skip or correct anything.
- Code blocks exactly as they were, with their language tags.
- Each attachment as a note in its place, such as *[image attached]*.

What to leave out: the system prompt and other instructions, hidden reasoning, raw tool output, and this request. \
Replace any password, key or token you notice with [redacted].

Format: start with `# <title>`, a short title for the conversation. Then give each message a `## User` or `## Claude` \
heading, with `---` on a line of its own before each heading.

Afterwards, tell me the URL, whether it was copied to the clipboard and opened in a browser, and the delete link. Also \
tell me plainly about any part you could not reproduce verbatim, for example earlier messages that are no longer in \
your context.
"""


def call_tool(name, args):
    expires = args.get("expires") or DEFAULT_EXPIRES
    if name == "export_session":
        records = load(find_transcript(args.get("session_id")))
        return publish(render(records, tools=bool(args.get("include_tools"))), expires)
    if name == "paste_markdown":
        markdown = args.get("markdown")
        if not isinstance(markdown, str) or not markdown.strip():
            raise Failure("markdown is empty")
        return publish(markdown, expires)
    if name == "copy_paste_url":
        url = args.get("url") or ""
        if not re.fullmatch(re.escape(SITE) + r"/\w+(\.\w+)?", url):
            raise Failure("not a pasters.io paste URL")
        if not copy(url):
            raise Failure("no clipboard on this machine")
        opened = "not requested" if args.get("open") is False else open_url(url) or "NOT opened"
        return "clipboard: copied %s\nbrowser: %s" % (url, opened)
    raise Failure("unknown tool " + str(name))


def handle(method, params):
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}, "prompts": {}},
                "serverInfo": {"name": "pasters", "version": VERSION}, "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "prompts/list":
        return {"prompts": PROMPTS}
    if method == "prompts/get" and params.get("name") == "export":
        return {"messages": [{"role": "user", "content": {"type": "text", "text": CHAT_PROMPT}}]}
    if method == "tools/call":
        try:
            text, failed = call_tool(params.get("name"), params.get("arguments") or {}), False
        except Failure as e:
            text, failed = "failed: %s" % e, True
        return {"content": [{"type": "text", "text": text}], "isError": failed}
    return None


def serve():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or message.get("id") is None or "method" not in message:
            continue
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        try:
            result = handle(message["method"], message.get("params") or {})
            if result is None:
                reply["error"] = {"code": -32601, "message": "method not found"}
            else:
                reply["result"] = result
        except Exception as e:
            reply["error"] = {"code": -32603, "message": "%s: %s" % (type(e).__name__, e)}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


def main():
    p = argparse.ArgumentParser(description="Export a Claude conversation to pasters.io")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--session", help="session id (default: $CLAUDE_CODE_SESSION_ID)")
    source.add_argument("--transcript", help="a transcript .jsonl")
    source.add_argument("--markdown", help="upload this markdown file instead, - for stdin")
    source.add_argument("--mcp", action="store_true", help="run as an MCP server on stdio")
    p.add_argument("--expires", choices=EXPIRES, default=DEFAULT_EXPIRES)
    p.add_argument("--title")
    p.add_argument("--tools", action="store_true", help="include tool calls and their output")
    p.add_argument("--no-redact", action="store_true")
    p.add_argument("--no-clipboard", action="store_true")
    p.add_argument("--no-open", action="store_true", help="do not open the paste in a browser")
    p.add_argument("--dry-run", metavar="FILE", help="write the markdown to FILE and upload nothing")
    a = p.parse_args()
    if a.mcp:
        return serve()
    try:
        if a.markdown:
            with (sys.stdin if a.markdown == "-" else open(a.markdown, encoding="utf-8")) as f:
                markdown = f.read()
        else:
            session = a.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
            path = a.transcript or find_transcript(session)
            markdown = render(load(path), tools=a.tools, title=a.title)
        if a.dry_run:
            counts = {}
            if not a.no_redact:
                markdown, counts = redact(markdown)
            with open(a.dry_run, "w", encoding="utf-8") as f:
                f.write(markdown)
            print("wrote %s, nothing uploaded; redacted: %s" % (a.dry_run, counts or "nothing"))
        else:
            print(publish(markdown, a.expires, not a.no_redact, not a.no_clipboard, not a.no_open))
    except (Failure, OSError) as e:
        sys.exit("failed: %s" % e)


if __name__ == "__main__":
    main()
