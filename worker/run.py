"""One-shot worker: runs a single stage with Claude Code and reports back to the API."""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request

API = os.environ["API_URL"]
RUN_ID = os.environ["RUN_ID"]
TOKEN = os.environ["RUN_TOKEN"]
AGENCY = "/opt/agency-agents"
WORKDIR = "/work/repo"


def call(method, path, body=None):
    req = urllib.request.Request(
        f"{API}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or "null")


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


def build_prompts(ctx, branch, base):
    stage, ticket = ctx["stage"], ctx["ticket"]
    with open(f"{AGENCY}/{stage['role']}") as f:
        role = f.read()
    role = re.sub(r"\A---\n.*?\n---\n", "", role, flags=re.S)  # drop frontmatter
    system = (
        role
        + "\n\n---\nYou are working as one role in an automated software delivery pipeline. "
        "You run non-interactively: never wait for a reply. Stay strictly within the current stage. "
        "Be terse: no preamble, no recap of the task, no restating files you read; write short bullet artifacts. "
        "Prefer the simplest solution that meets the ticket: no extra features, abstractions, config, "
        "or future-proofing, and reuse what the repo already has."
    )
    parts = [
        f"# Ticket #{ticket['id']}: {ticket['title']}\n\n{ticket['description']}",
        f"## Current stage: {stage['name']}\n\n{stage['instructions']}",
    ]
    if stage.get("branch"):
        parts.append(f"## Git\nYou are on branch `{branch}`; its base is `{base}` (use `git diff {base}...HEAD`).")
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
    extra = ', "implementer": "frontend" | "backend" | "fullstack"' if stage["name"] == "plan" else ""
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


def main():
    ctx = call("GET", f"/runs/{RUN_ID}/context")
    stage = ctx["stage"]
    branch, base = prepare_repo(ctx)
    system, prompt = build_prompts(ctx, branch, base)

    cmd = [
        "claude", "-p", "--output-format", "stream-json", "--verbose",
        "--max-turns", str(stage.get("max_turns", 30)),
        "--dangerously-skip-permissions",  # sandboxed container, non-root, scoped token
        "--append-system-prompt", system,
    ]
    if stage.get("disallowed_tools"):
        cmd += ["--disallowedTools", ",".join(stage["disallowed_tools"])]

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

    def watchdog():
        """Flush buffered events regularly (so the UI and the API see activity) and kill a run that went silent."""
        while proc.poll() is None:
            time.sleep(2)
            flush()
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
        report("failed", f"Stalled: no output from Claude Code for {idle_limit}s (killed). Last event: {state['last_line'][:400]}",
               retryable=True)

    u = (result or {}).get("usage") or {}
    active_ms = int((result or {}).get("duration_ms") or 0)
    tokens = sum(int(u.get(k) or 0) for k in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    if result is None or result.get("is_error"):
        msg = (result or {}).get("result") or "Claude Code exited without a result (see events)"
        report("failed", str(msg)[:2000], tokens=tokens, active_ms=active_ms, retryable=result is None or bool(re.search(r"API Error: (5\d\d|429)", str(msg))))

    out = last_json_block(result.get("result", "")) or {"status": "done", "summary": result.get("result", "")[-1500:]}
    status = out.get("status", "done")

    artifact = None
    if stage.get("artifact_file"):
        path = f"{WORKDIR}/{stage['artifact_file']}"
        if os.path.exists(path):
            artifact = open(path).read()
        elif status == "done":
            report("failed", f"Stage finished but {stage['artifact_file']} was not written", tokens=tokens, active_ms=active_ms)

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
