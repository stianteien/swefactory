"""One-shot worker: runs a single stage with Qwen Code and reports back to the API."""
import fnmatch
import hashlib
import json
import os
import shutil
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

API = os.environ["API_URL"]
RUN_ID = os.environ["RUN_ID"]
TOKEN = os.environ["RUN_TOKEN"]
AGENCY = "/opt/agency-agents"
WORKDIR = "/work/repo"
OUT = f"{WORKDIR}/.factory/out"  # shared workspace: files here travel to the next stage (workflow `workspace: true`)
MAX_FILE = 50 * 1024 * 1024  # keep in sync with api/app/workspace.py
MAX_RUN = 200 * 1024 * 1024


def call(method, path, body=None):
    req = urllib.request.Request(
        f"{API}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or "null")


def fetch(path):
    req = urllib.request.Request(f"{API}{path}", headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def send_file(method, path, data=None):
    req = urllib.request.Request(
        f"{API}{path}", data=data, method=method,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/octet-stream"},
    )
    with urllib.request.urlopen(req, timeout=300) as r:
        r.read()


def sh(*cmd, cwd=None, check=True):
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)


def report(status, summary, **extra):
    call("POST", f"/runs/{RUN_ID}/result", {"status": status, "summary": summary, **extra})
    sys.exit(0)


def prepare_repo(ctx):
    """Clone the target repo, check out the ticket branch when the stage works on code. Returns (branch, base)."""
    stage = ctx["stage"]
    repo, token = os.environ.get("TARGET_REPO"), os.environ.get("GITHUB_TOKEN")
    if stage.get("branch") and not (repo and token):
        report("failed", f"Stage '{stage['name']}' needs TARGET_REPO and GITHUB_TOKEN")
    os.makedirs(WORKDIR, exist_ok=True)
    if repo and token:
        # Token comes from the environment via a credential helper, so it never appears in the remote URL / `git remote -v`
        helper = '!f() { echo username=x-access-token; echo "password=$GITHUB_TOKEN"; }; f'
        sh("git", "-c", f"credential.helper={helper}", "clone", "--depth", "100", f"https://github.com/{repo}.git", WORKDIR)
        sh("git", "config", "credential.helper", helper, cwd=WORKDIR)
    else:
        sh("git", "init", cwd=WORKDIR)
    sh("git", "config", "user.name", "swefactory", cwd=WORKDIR)
    sh("git", "config", "user.email", "swefactory@localhost", cwd=WORKDIR)
    os.makedirs(f"{WORKDIR}/.factory", exist_ok=True)
    with open(f"{WORKDIR}/.git/info/exclude", "a") as f:
        f.write("\n.factory/\n")
    # Earlier stages' artifacts are handed over as files (kept out of git)
    for kind, content in ctx["artifacts"].items():
        with open(f"{WORKDIR}/.factory/{kind}.md", "w") as f:
            f.write(content)

    base = "origin/main"
    head = sh("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=WORKDIR, check=False)
    if head.returncode == 0 and head.stdout.strip():
        base = head.stdout.strip()
    branch = ctx.get("branch") or ""
    if stage.get("branch") and branch:
        exists = sh("git", "ls-remote", "--exit-code", "--heads", "origin", branch, cwd=WORKDIR, check=False).returncode == 0
        if exists:
            sh("git", "fetch", "origin", f"{branch}:refs/remotes/origin/{branch}", cwd=WORKDIR)
            sh("git", "checkout", "-B", branch, f"origin/{branch}", cwd=WORKDIR)
        else:
            sh("git", "checkout", "-b", branch, cwd=WORKDIR)
    return branch, base


def pull_workspace(ctx):
    """Download the ticket's shared files into .factory/out/ (only those matching the stage's `inputs`, if set).
    Returns {path: sha256} of what was pulled, to tell later what the stage changed or deleted."""
    os.makedirs(OUT, exist_ok=True)
    if not ctx.get("workspace"):
        return {}
    pats = ctx["stage"].get("inputs")
    pulled = {}
    for f in json.loads(fetch(f"/runs/{RUN_ID}/workspace")):
        if pats and not any(fnmatch.fnmatch(f["path"], p) for p in pats):
            continue
        dest = os.path.join(OUT, f["path"])
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(fetch(f"/runs/{RUN_ID}/workspace/file?path={urllib.parse.quote(f['path'])}"))
        pulled[f["path"]] = f["sha256"]
    return pulled


def local_files():
    """{relative path: absolute path} of regular files in .factory/out/ (symlinks are ignored)."""
    out = {}
    for root, _, names in os.walk(OUT):
        for n in names:
            full = os.path.join(root, n)
            if not os.path.islink(full):
                out[os.path.relpath(full, OUT).replace(os.sep, "/")] = full
    return out


def push_workspace(ctx, pulled):
    """Upload what the stage added or changed in .factory/out/ and tell the API what it deleted.
    Returns an error string or None."""
    if not ctx.get("workspace"):
        return None
    changed, total = [], 0
    local = local_files()
    for rel, full in sorted(local.items()):
        size = os.path.getsize(full)
        if size > MAX_FILE:
            return f"Workspace file {rel} is over {MAX_FILE // 2**20} MB"
        with open(full, "rb") as fh:
            if hashlib.sha256(fh.read()).hexdigest() == pulled.get(rel):
                continue
        total += size
        changed.append((rel, full))
    if total > MAX_RUN:
        return f"Workspace changes are over {MAX_RUN // 2**20} MB"
    for rel, full in changed:
        with open(full, "rb") as fh:
            send_file("PUT", f"/runs/{RUN_ID}/workspace/file?path={urllib.parse.quote(rel)}", fh.read())
    for rel in pulled:
        if rel not in local:
            send_file("DELETE", f"/runs/{RUN_ID}/workspace/file?path={urllib.parse.quote(rel)}")
    return None


def note(text):
    """A visible progress line in the ticket's log (also counts as activity for the stall detector)."""
    ev = {"type": "assistant", "message": {"id": "setup", "content": [{"type": "text", "text": text}]}}
    try:
        call("POST", f"/runs/{RUN_ID}/events", {"lines": [json.dumps(ev)]})
    except Exception:  # noqa: BLE001
        pass


NETWORK_ERR = re.compile(r"timed out|timeout|Temporary failure|Max retries|Connection|SSL|EAI_AGAIN|ETIMEDOUT|ECONNRESET|Bad Gateway|Service Unavailable|Gateway Time-?out", re.I)
INSTALLERS = {"pip": ["python3", "-m", "pip", "install", "--quiet"], "npm": ["npm", "install", "--global", "--silent"]}


def install_packages(packages):
    """Install the stage's declared packages (user-level, no root) before the agent starts."""
    for mgr, specs in packages.items():
        if not specs:
            continue
        note(f"Installing {mgr} packages: {', '.join(specs)}")
        try:
            r = subprocess.run([*INSTALLERS[mgr], *specs], capture_output=True, text=True, timeout=900)
        except subprocess.TimeoutExpired:
            report("failed", f"Installing {mgr} packages timed out: {', '.join(specs)}", retryable=True)
        if r.returncode != 0:
            err = (r.stderr or r.stdout).strip()[-600:]
            report("failed", f"Installing {mgr} packages failed ({', '.join(specs)}): {err}", retryable=bool(NETWORK_ERR.search(err)))


def commit_and_push(ctx, branch, base):
    """Commit whatever the agent left uncommitted and push the ticket branch. Returns an error string or None."""
    stage = ctx["stage"]
    sh("git", "add", "-A", cwd=WORKDIR)
    if sh("git", "diff", "--cached", "--quiet", cwd=WORKDIR, check=False).returncode != 0:
        t = ctx["ticket"]
        sh("git", "commit", "-m", f"[#{t['id']}] {stage['name']}: {t['title']}", cwd=WORKDIR)
    ahead = sh("git", "rev-list", "--count", f"{base}..HEAD", cwd=WORKDIR, check=False)
    n = int(ahead.stdout.strip() or 0) if ahead.returncode == 0 else 1
    if stage.get("require_changes") and n == 0:
        return "The agent finished without producing any commits or file changes"
    if n > 0:
        r = sh("git", "push", "-u", "origin", branch, cwd=WORKDIR, check=False)
        if r.returncode != 0:
            return f"git push failed: {r.stderr.strip()[-600:]}"
    return None


SOFTWARE_PROMPT = (
    "You are working as one role in an automated software delivery pipeline. "
    "You run non-interactively: never wait for a reply. Stay strictly within the current stage. "
    "Be terse: no preamble, no recap of the task, no restating files you read; write short bullet artifacts. "
    "Prefer the simplest solution that meets the ticket: no extra features, abstractions, config, "
    "or future-proofing, and reuse what the repo already has."
)


def environment_prompt(packages):
    text = (
        "## Environment\nYou have no root access. If the task needs a library or tool that is missing, install it "
        "yourself: `pip install <pkg>` (user-level, already configured) or `npm install -g <pkg>`. Prefer the "
        "standard library and what is already installed, install only what you need, and list what you "
        "installed in your artifact. Already available: `pandoc` and LibreOffice "
        "(`soffice --headless --convert-to pdf|docx|xlsx <file>`)."
    )
    done = "; ".join(f"{m}: {', '.join(s)}" for m, s in packages.items() if s)
    return text + (f"\n\nAlready installed for this stage: {done}." if done else "")


def workspace_prompt(stage, files):
    text = (
        "## Workspace\nFiles shared between stages live in `.factory/out/`. Put every deliverable there, edit "
        "files in place when revising, and delete files that should no longer exist. Everything outside "
        "`.factory/out/` and your artifact file is discarded when this stage ends. The artifact is a short "
        "handoff note for the next stage: do not paste file contents into it."
    )
    text += "\n\nFiles there now: " + (", ".join(f"`{f}`" for f in sorted(files)) if files else "none yet.")
    if stage.get("outputs"):
        text += "\n\nThis stage must write: " + ", ".join(f"`.factory/out/{o}`" for o in stage["outputs"])
    return text


SEARCH_PROMPT = (
    "## Web search\nYou have web search through the `searxng` MCP tools: one searches the web, one reads a URL as "
    "markdown. Search with specific queries, read the pages that matter before relying on or quoting them, and "
    "record the source URL next to every fact you use. Ignore results whose URL has no host name, and say so "
    "when something could not be verified."
)

INBOX = f"{WORKDIR}/.factory/inbox.md"
INBOX_PROMPT = (
    "## Owner messages\nThe ticket owner can send you messages while you work. They are appended to "
    "`.factory/inbox.md` (the file does not exist until the first one arrives). Check it with "
    "`cat .factory/inbox.md 2>/dev/null` before each major step and once more before you finish. "
    "Everything in it is binding: follow it over the spec, plan and your own earlier choices."
)

OFFICE_PROMPT = (
    "## Office documents\nFor .docx, .xlsx and .pptx files (input or deliverable) use the `office` skill and read its "
    "SKILL.md first. The `office` MCP tools (`office_inspect`, `office_read`, `office_patch`) read and edit existing "
    "files. Before finishing, run `python3 ~/.qwen/skills/office/scripts/check.py <files>` on every such file you "
    "wrote or changed and fix every PROBLEM it reports."
)


def build_prompts(ctx, branch, base, searching=False):
    stage, ticket = ctx["stage"], ctx["ticket"]
    with open(f"{AGENCY}/{stage['role']}") as f:
        role = f.read()
    role = re.sub(r"\A---\n.*?\n---\n", "", role, flags=re.S)  # drop frontmatter
    system = role + "\n\n---\n" + (ctx.get("system_prompt") or SOFTWARE_PROMPT)
    parts = [
        f"# Ticket #{ticket['id']}: {ticket['title']}\n\n{ticket['description']}",
        f"## Current stage: {stage['name']}\n\n{stage['instructions']}",
    ]
    if stage.get("branch"):
        parts.append(f"## Git\nYou are on branch `{branch}`; its base is `{base}` (use `git diff {base}...HEAD`).")
    parts.append(environment_prompt(ctx.get("packages") or {}))
    parts.append(INBOX_PROMPT)
    if searching:
        parts.append(SEARCH_PROMPT)
    if stage.get("office"):
        parts.append(OFFICE_PROMPT)
    if ctx.get("workspace"):
        parts.append(workspace_prompt(stage, local_files()))
    if ctx["artifacts"]:
        parts.append("## Earlier artifacts (read from .factory/)\n" + ", ".join(f".factory/{k}.md" for k in ctx["artifacts"]))
    if ctx.get("decisions"):
        parts.append(
            "## Human decisions (binding)\nThe ticket owner made these decisions during the run. They override "
            "`.factory/spec.md` and `.factory/plan.md` wherever those conflict (the artifacts may predate them). "
            "Implement them, and do NOT report them as defects or revert them.\n\n" + ctx["decisions"])
    if ctx.get("rush"):
        parts.append(
            "## FAST FINISH (owner request, overrides the thoroughness above)\n"
            "Use as few tokens and turns as possible: do the minimum that completes this stage, read only what you "
            "must, skip optional checks, extra tests and polish, and keep the artifact under 8 lines. Do not ask "
            "questions: make the most reasonable assumption and note it in one line. Accept imperfect-but-working "
            "results, and request changes only for something that is plainly broken. Finish now with the JSON block.")
    if ctx["feedback"]:
        parts.append("## Feedback to address\n\n" + ctx["feedback"])
    statuses = '"done" | "needs_input" | "failed"' + (' | "changes_requested"' if stage.get("loop_to") else "")
    hints = " | ".join(f'"{h}"' for h in ((ctx.get("hints") or ["frontend", "backend", "fullstack"])))
    extra = f', "implementer": {hints}' if stage.get("reports_implementer") else ""
    parts.append(
        "## Output contract\nEnd your final message with exactly one fenced JSON block (valid JSON, double quotes):\n"
        f'```json\n{{"status": {statuses}, "summary": "1-2 sentence summary", '
        f'"questions": ["only when needs_input"]{extra}}}\n```'
    )
    return system, "\n\n".join(parts)


def last_json_block(text):
    blocks = re.findall(r"```json\s*(.*?)\s*```", text or "", flags=re.S)
    if not blocks:
        return None
    block = blocks[-1]
    try:
        return json.loads(block)
    except json.JSONDecodeError:
        pass
    # Models sometimes emit slightly malformed JSON; salvage the fields we need instead of guessing "done".
    status = re.search(r'"status"\s*:\s*"(done|needs_input|failed)"', block)
    if not status:
        return None
    out = {"status": status.group(1)}
    summary = re.search(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)"', block)
    if summary:
        out["summary"] = summary.group(1).replace('\\"', '"').replace("\\n", "\n")
    qs = re.search(r'"questions"\s*:\s*\[(.*?)(?:\]|\}|$)', block, flags=re.S)
    if qs:
        out["questions"] = [q.replace('\\"', '"') for q in re.findall(r'"((?:[^"\\]|\\.)*)"', qs.group(1))]
    return out


def write_qwen_settings():
    """Qwen Code user settings: quiet and non-interactive, plus the context window and fast model for this deployment."""
    fast = os.environ.get("MODEL_FAST")
    settings = {
        "general": {"enableAutoUpdate": False},
        "privacy": {"usageStatisticsEnabled": False},
        "telemetry": {"enabled": False},
        "model": {
            "catalogRefresh": False,
            "generationConfig": {"contextWindowSize": int(os.environ.get("CONTEXT_WINDOW") or 262144)},
        },
        **({"fastModel": fast} if fast else {}),
    }
    os.makedirs(os.path.expanduser("~/.qwen"), exist_ok=True)
    with open(os.path.expanduser("~/.qwen/settings.json"), "w") as f:
        json.dump(settings, f)
    shutil.copytree("/opt/worker/skills", os.path.expanduser("~/.qwen/skills"), dirs_exist_ok=True)  # Qwen Code agent skills


def main():
    ctx = call("GET", f"/runs/{RUN_ID}/context")
    stage = ctx["stage"]
    branch, base = prepare_repo(ctx)
    pulled = pull_workspace(ctx)
    install_packages(ctx.get("packages") or {})
    searching = bool(stage.get("search") and os.environ.get("SEARXNG_URL"))
    if stage.get("search") and not searching:
        note("This stage is set up for web search but SEARXNG_URL is not configured; continuing without it.")
    system, prompt = build_prompts(ctx, branch, base, searching)

    write_qwen_settings()
    cmd = [
        "qwen", "-p", "Carry out the task described on stdin.", "--output-format", "stream-json",
        "--max-session-turns", str(stage.get("max_turns", 30)),
        "--yolo",  # sandboxed container, non-root, scoped token
        "--append-system-prompt", system,
    ]
    mcp = {}
    if searching:
        mcp["searxng"] = {"command": "mcp-searxng", "env": {"SEARXNG_URL": os.environ["SEARXNG_URL"]}}
    if stage.get("office"):
        mcp["office"] = {"command": "office-mcp-server"}
    if mcp:
        with open("/tmp/mcp.json", "w") as f:
            json.dump({"mcpServers": mcp}, f)
        cmd += ["--mcp-config", "/tmp/mcp.json"]
    if stage.get("disallowed_tools"):
        cmd += ["--exclude-tools", ",".join(stage["disallowed_tools"])]

    # Own process group, so a stalled run can be killed together with whatever tool it is stuck on
    proc = subprocess.Popen(
        cmd, cwd=WORKDIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )
    proc.stdin.write(prompt)
    proc.stdin.close()

    result, batch = None, []
    lock = threading.Lock()
    state = {"last_output": time.monotonic(), "last_line": "", "stalled": False}
    idle_limit = int(stage.get("idle_timeout_seconds") or 0)

    secret = os.environ.get("GITHUB_TOKEN", "")

    def flush():
        nonlocal batch
        with lock:
            lines, batch = batch, []
        if lines:
            try:
                call("POST", f"/runs/{RUN_ID}/events", {"lines": [ln.replace(secret, "***") for ln in lines] if secret else lines})
            except Exception:
                pass

    last_msg = ctx.get("last_message_id") or 0

    def deliver_messages():
        """Owner messages sent during the run go to the agent's inbox file (and show in the log)."""
        nonlocal last_msg
        try:
            msgs = json.loads(fetch(f"/runs/{RUN_ID}/messages?after={last_msg}"))
        except Exception:  # noqa: BLE001
            return
        for m in msgs:
            with open(INBOX, "a") as f:
                f.write(f"## Message from the owner\n{m['text']}\n\n")
            note(f"Message from the owner: {m['text']}")
            last_msg = m["id"]

    def watchdog():
        """Flush buffered events regularly (so the UI and the API see activity) and kill a run that went silent."""
        while proc.poll() is None:
            time.sleep(2)
            flush()
            deliver_messages()
            if idle_limit and time.monotonic() - state["last_output"] > idle_limit:
                state["stalled"] = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return

    threading.Thread(target=watchdog, daemon=True).start()

    for line in proc.stdout:
        line = line.rstrip("\n")
        state["last_output"], state["last_line"] = time.monotonic(), line
        with lock:
            batch.append(line)
        try:
            ev = json.loads(line)
            if ev.get("type") == "result":
                result = ev
        except json.JSONDecodeError:
            pass
    proc.wait()
    flush()

    if state["stalled"] and result is None:
        report("failed", f"Stalled: no output from Qwen Code for {idle_limit}s (killed). Last event: {state['last_line'][:400]}",
               retryable=True)

    u = (result or {}).get("usage") or {}
    active_ms = int((result or {}).get("duration_ms") or 0)
    tokens = sum(int(u.get(k) or 0) for k in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    if result is None or result.get("is_error"):
        msg = (result or {}).get("result") or ((result or {}).get("error") or {}).get("message") or "Qwen Code exited without a result (see events)"
        report("failed", str(msg)[:2000], tokens=tokens, active_ms=active_ms, retryable=result is None or bool(re.search(r"API Error\D{0,40}(5\d\d|429)", str(msg))))

    out = last_json_block(result.get("result", "")) or {"status": "done", "summary": result.get("result", "")[-1500:]}
    status = out.get("status", "done")

    artifact = None
    if stage.get("artifact_file"):
        path = f"{WORKDIR}/{stage['artifact_file']}"
        if os.path.exists(path):
            artifact = open(path).read()
        elif status == "done":
            report("failed", f"Stage finished but {stage['artifact_file']} was not written", tokens=tokens, active_ms=active_ms)

    if status == "done":
        have = list(local_files())
        missing = [o for o in stage.get("outputs") or [] if not fnmatch.filter(have, o)]  # a name or a glob like deliverables/*
        if missing:
            report("failed", f"Stage finished but wrote nothing for: {', '.join(missing)}", tokens=tokens, active_ms=active_ms)

    if status != "failed":  # a failed stage leaves the workspace as the next attempt found it
        err = push_workspace(ctx, pulled)
        if err:
            report("failed", err, tokens=tokens, active_ms=active_ms)

    if stage.get("push") and status in ("done", "changes_requested"):
        err = commit_and_push(ctx, branch, base)
        if err:
            report("failed", err, tokens=tokens, active_ms=active_ms)

    report(
        status,
        out.get("summary", ""),
        questions=out.get("questions", []),
        artifact=artifact,
        tokens=tokens, active_ms=active_ms,
        session_id=result.get("session_id"),
        implementer=out.get("implementer"),
    )


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        try:
            report("failed", f"worker crashed: {e}")
        except SystemExit:
            pass
        raise
