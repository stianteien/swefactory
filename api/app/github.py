"""Minimal GitHub client. Every call takes the project (needs .repo and .token) so each project uses its own PAT."""
import re

import httpx


class GitHubError(Exception):
    pass


def parse_repo(value: str) -> str:
    """Accept 'owner/name', 'https://github.com/owner/name(.git)' or 'git@github.com:owner/name.git'."""
    v = value.strip().removesuffix("/").removesuffix(".git")
    m = re.search(r"github\.com[/:]([\w.-]+)/([\w.-]+)$", v) or re.fullmatch(r"([\w.-]+)/([\w.-]+)", v)
    if not m:
        raise GitHubError("Repository must look like 'owner/name' or https://github.com/owner/name")
    return f"{m.group(1)}/{m.group(2)}"


def _client(repo: str, token: str) -> httpx.Client:
    return httpx.Client(
        base_url=f"https://api.github.com/repos/{repo}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30,
    )


def _check(r: httpx.Response):
    if r.status_code >= 400:
        try:
            msg = r.json().get("message", r.text)
            errs = r.json().get("errors")
        except ValueError:
            msg, errs = r.text, None
        raise GitHubError(f"GitHub {r.status_code}: {msg}{' ' + str(errs) if errs else ''}")
    return r.json()


def _diagnose_no_access(c: httpx.Client, repo: str, r: httpx.Response) -> str:
    """GitHub answers 404 for a private repo the token can't see, so work out why."""
    sso = r.headers.get("x-github-sso", "")
    me = c.get("https://api.github.com/user")
    if me.status_code == 401:
        return "GitHub says this token is invalid or expired (Bad credentials). Check you pasted the whole token, with no extra characters."
    login = me.json().get("login", "?") if me.status_code == 200 else "?"
    if "required" in sso:
        return f"The token is valid (user {login}) but the organisation enforces SAML SSO. Open the token in GitHub and click 'Configure SSO' → Authorize for that organisation."
    visible = []
    lst = c.get("https://api.github.com/user/repos", params={"per_page": 100, "sort": "updated"})
    if lst.status_code == 200:
        visible = [x["full_name"] for x in lst.json()]
    owner = repo.split("/")[0]
    near = [v for v in visible if v.lower() == repo.lower() and v != repo]
    if near:
        return f"Repository names are matched exactly: use '{near[0]}'."
    hints = (
        f"The token is valid (user {login}) but cannot see '{repo}'. Check: (1) 'Repository access' includes this repo; "
        f"(2) 'Resource owner' is '{owner}' (a token owned by your user cannot see an organisation's repos); "
        f"(3) if '{owner}' is an organisation, an owner may have to approve the token; (4) the owner/name spelling."
    )
    if visible:
        hints += f" Repos this token can see: {', '.join(visible[:8])}{' …' if len(visible) > 8 else ''}."
    else:
        hints += " This token can see no repositories at all."
    return hints


def validate(repo: str, token: str) -> dict:
    """Check the PAT can see the repo, can push, and the repo has at least one commit. Returns repo info."""
    try:
        with _client(repo, token) as c:
            r = c.get(f"https://api.github.com/repos/{repo}")  # absolute: an empty relative path gets a trailing slash -> 404
            if r.status_code == 401:
                raise GitHubError("GitHub says this token is invalid or expired (Bad credentials).")
            if r.status_code in (403, 404):
                raise GitHubError(_diagnose_no_access(c, repo, r))
            info = _check(r)
            perms = info.get("permissions")
            if perms is not None and not perms.get("push"):
                raise GitHubError("Your GitHub account has no write access to this repo, so the token cannot push.")
            # GitHub reports the *account's* role above, not the token's own permissions. Probe the token with requests that
            # are invalid on purpose: 403 "not accessible" = permission missing, 422/409 = permission present (nothing changes).
            def denied(path: str, payload: dict) -> bool:
                pr = c.post(path, json=payload)
                return pr.status_code == 403 and "not accessible" in pr.text.lower()

            missing = []
            if denied("/git/refs", {"ref": "refs/heads/swefactory-permission-check", "sha": "0" * 40}):
                missing.append("Contents: Read and write")
            if denied("/pulls", {}):
                missing.append("Pull requests: Read and write")
            if missing:
                raise GitHubError(
                    "The token can see the repo but is missing permission: " + " and ".join(missing)
                    + ". Edit the token on GitHub (Settings → Developer settings → Fine-grained tokens → this token → Repository permissions), save, then try again."
                )
            if c.get("/commits", params={"per_page": 1}).status_code == 409:
                raise GitHubError("The repository is empty. Add an initial commit (e.g. a README) first so PRs have a base branch")
    except httpx.HTTPError as e:
        raise GitHubError(f"Could not reach GitHub: {e}")
    return {"full_name": info["full_name"], "default_branch": info["default_branch"], "private": info["private"]}


def open_pr(p, branch: str, title: str, body: str) -> tuple[int, str]:
    with _client(p.repo, p.token) as c:
        r = c.post("/pulls", json={"title": title, "head": branch, "base": p.default_branch, "body": body})
        if r.status_code == 422:  # probably already exists (re-run after rework)
            owner = p.repo.split("/")[0]
            existing = _check(c.get("/pulls", params={"head": f"{owner}:{branch}", "state": "open"}))
            if existing:
                pr = existing[0]
                c.patch(f"/pulls/{pr['number']}", json={"body": body})
                return pr["number"], pr["html_url"]
        pr = _check(r)
        return pr["number"], pr["html_url"]


def pr_status(p, number: int) -> dict:
    with _client(p.repo, p.token) as c:
        pr = _check(c.get(f"/pulls/{number}"))
        checks = _check(c.get(f"/commits/{pr['head']['sha']}/check-runs")).get("check_runs", [])
    return {
        "number": number,
        "url": pr["html_url"],
        "state": "merged" if pr.get("merged") else pr["state"],
        "mergeable": pr.get("mergeable"),
        "mergeable_state": pr.get("mergeable_state"),
        "additions": pr["additions"],
        "deletions": pr["deletions"],
        "changed_files": pr["changed_files"],
        "checks": [{"name": k["name"], "status": k["status"], "conclusion": k["conclusion"]} for k in checks],
    }


def merge(p, number: int):
    with _client(p.repo, p.token) as c:
        _check(c.put(f"/pulls/{number}/merge", json={"merge_method": "squash"}))
