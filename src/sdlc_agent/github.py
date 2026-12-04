"""GitHub as a GitHub App: the agent has its own identity, scoped permissions and short-lived tokens.

App JWT (10 min) -> installation token (1 h, cached) -> REST calls and git push. The token is passed to git on the
push command line only; it is never written to the checkout or visible to the sandbox.

Labels carry the durable state of each issue, so a restarted service loses nothing:
    agent:ready         a human asks the agent to work on the issue
    agent:working       a run is in progress (a stale one is re-queued by the reconciler)
    agent:pr-opened     a pull request is waiting for review
    agent:needs-human   handed back, with the reason in a comment
    agent:needs-info    a question for the reporter
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import jwt

API = "https://api.github.com"
LABELS = {
    "agent:ready": ("0e8a16", "Ask the SDLC agent to work on this issue"),
    "agent:working": ("fbca04", "The SDLC agent is working on this"),
    "agent:pr-opened": ("1d76db", "The SDLC agent opened a pull request"),
    "agent:needs-human": ("d93f0b", "The SDLC agent handed this back"),
    "agent:needs-info": ("c5def5", "The SDLC agent has a question"),
    "needs-clinical-review": ("b60205", "Changes medical policy criteria: clinical sign-off required"),
}
STATE_LABELS = ["agent:ready", "agent:working", "agent:pr-opened", "agent:needs-human", "agent:needs-info"]


class GitHubError(RuntimeError):
    pass


@dataclass
class Bot:
    name: str
    email: str


class GitHubApp:
    def __init__(self, app_id: str, private_key: str, transport: httpx.BaseTransport | None = None):
        self.app_id, self.private_key = app_id, private_key
        self._tokens: dict[str, tuple[str, float]] = {}
        self.client = httpx.Client(base_url=API, timeout=30, transport=transport,
                                   headers={"Accept": "application/vnd.github+json",
                                            "X-GitHub-Api-Version": "2022-11-28"})  # fmt: skip
        self._bot: Bot | None = None

    def _jwt(self) -> str:
        now = int(time.time())
        return str(
            jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self.private_key, algorithm="RS256")
        )

    def token(self, repo: str) -> str:
        cached = self._tokens.get(repo)
        if cached and cached[1] - time.time() > 300:
            return cached[0]
        auth = {"Authorization": f"Bearer {self._jwt()}"}
        inst = self.client.get(f"/repos/{repo}/installation", headers=auth)
        if inst.status_code != 200:
            raise GitHubError(f"the app is not installed on {repo} (HTTP {inst.status_code})")
        r = self.client.post(f"/app/installations/{inst.json()['id']}/access_tokens", headers=auth)
        r.raise_for_status()
        token = str(r.json()["token"])
        self._tokens[repo] = (token, time.time() + 3300)
        return token

    def bot(self) -> Bot:
        if self._bot is None:
            app = self.client.get("/app", headers={"Authorization": f"Bearer {self._jwt()}"}).json()
            slug = app["slug"]
            user = self.client.get(f"/users/{slug}[bot]").json()
            self._bot = Bot(f"{slug}[bot]", f"{user['id']}+{slug}[bot]@users.noreply.github.com")
        return self._bot

    def repo(self, repo: str) -> Repo:
        return Repo(self, repo)


class Repo:
    def __init__(self, app: GitHubApp, name: str):
        self.app, self.name = app, name

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        r = self.app.client.request(method, f"/repos/{self.name}{path}",
                                    headers={"Authorization": f"Bearer {self.app.token(self.name)}"}, **kw)  # fmt: skip
        if r.status_code >= 400:
            raise GitHubError(f"{method} {path}: HTTP {r.status_code} {r.text[:200]}")
        return r.json() if r.content else None

    # issues
    def issue(self, number: int) -> dict[str, Any]:
        result: dict[str, Any] = self._req("GET", f"/issues/{number}")
        return result

    def issues_with_label(self, label: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self._req("GET", "/issues", params={"labels": label, "state": "open"})
        return [i for i in result if "pull_request" not in i]

    def comment(self, number: int, body: str) -> None:
        self._req("POST", f"/issues/{number}/comments", json={"body": body})

    def ensure_labels(self) -> None:
        existing = {lb["name"] for lb in self._req("GET", "/labels", params={"per_page": 100})}
        for name, (color, desc) in LABELS.items():
            if name not in existing:
                self._req("POST", "/labels", json={"name": name, "color": color, "description": desc})

    def set_state(self, number: int, state: str | None, extra: list[str] | None = None) -> None:
        """Replace the agent:* state label (None removes it), keeping every other label."""
        current = [lb["name"] for lb in self.issue(number)["labels"]]
        keep = [lb for lb in current if lb not in STATE_LABELS]
        labels = keep + ([state] if state else []) + (extra or [])
        self._req("PUT", f"/issues/{number}/labels", json={"labels": sorted(set(labels))})

    # pull requests
    def default_branch(self) -> str:
        return str(self._req("GET", "")["default_branch"])

    def find_pr(self, branch: str) -> dict[str, Any] | None:
        owner = self.name.split("/")[0]
        prs = self._req("GET", "/pulls", params={"head": f"{owner}:{branch}", "state": "open"})
        return prs[0] if prs else None

    def pr(self, number: int) -> dict[str, Any]:
        result: dict[str, Any] = self._req("GET", f"/pulls/{number}")
        return result

    def open_pr(self, branch: str, base: str, title: str, body: str, labels: list[str]) -> dict[str, Any]:
        pr: dict[str, Any] = self._req("POST", "/pulls", json={"head": branch, "base": base, "title": title,
                                                               "body": body, "draft": False})  # fmt: skip
        if labels:
            self._req("POST", f"/issues/{pr['number']}/labels", json={"labels": labels})
        return pr

    def review_comments(self, pr: int, review_id: int) -> list[str]:
        comments = self._req("GET", f"/pulls/{pr}/reviews/{review_id}/comments")
        return [f"{c['path']}:{c.get('line') or c.get('original_line')}: {c['body']}" for c in comments]

    # actions: runs execute as workflow runs in the runner repository
    def dispatch(self, event_type: str, payload: dict[str, Any]) -> None:
        self._req("POST", "/dispatches", json={"event_type": event_type, "client_payload": payload})

    def workflow_runs(self, workflow: str, limit: int = 30) -> list[dict[str, Any]]:
        data = self._req("GET", f"/actions/workflows/{workflow}/runs", params={"per_page": limit})
        runs: list[dict[str, Any]] = data.get("workflow_runs", [])
        return runs

    # git
    def clone(self, dest: Path, branch: str | None = None) -> None:
        url = f"https://x-access-token:{self.app.token(self.name)}@github.com/{self.name}.git"
        args = ["git", "clone", "--depth", "50", "-q"] + (["--branch", branch] if branch else []) + [url, str(dest)]
        _git(args)
        _git(["git", "-C", str(dest), "remote", "set-url", "origin", f"https://github.com/{self.name}.git"])

    def fetch_base(self, checkout: Path, branch: str) -> str:
        """Fetch `branch` into a checkout of another branch; returns the merge base (the code before the PR)."""
        url = f"https://x-access-token:{self.app.token(self.name)}@github.com/{self.name}.git"
        refspec = f"{branch}:refs/remotes/origin/{branch}"
        _git(["git", "-C", str(checkout), "fetch", "-q", "--depth", "50", url, refspec])
        proc = subprocess.run(["git", "-C", str(checkout), "merge-base", "HEAD", f"origin/{branch}"],
                              capture_output=True, text=True, timeout=60)  # fmt: skip
        return proc.stdout.strip() or f"origin/{branch}"

    def push(self, checkout: Path, branch: str) -> None:
        url = f"https://x-access-token:{self.app.token(self.name)}@github.com/{self.name}.git"
        _git(["git", "-C", str(checkout), "push", "-q", url, f"HEAD:refs/heads/{branch}"])


def _git(args: list[str]) -> None:
    proc = subprocess.run(args, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        err = proc.stderr
        for part in args:  # never let a tokenised URL reach an error message
            if "x-access-token:" in part:
                err = err.replace(part, "https://***@github.com/...")
        raise GitHubError(f"git {args[1] if args[1] != '-C' else args[3]} failed: {err.strip()[:300]}")
