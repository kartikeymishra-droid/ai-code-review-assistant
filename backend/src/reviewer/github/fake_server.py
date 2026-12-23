"""A small imitation of the GitHub REST API, for local demos and tests only.

It serves fixture repositories over HTTP so the real adapter, token exchange, pagination
and error handling run unchanged. It enforces the inline-comment rule that matters most
(lines must be inside the diff) and can inject failures. It does not verify JWT signatures.
State lives in memory and is lost on restart.
"""

import base64
import html
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from reviewer.analysis.diff import parse_patch
from reviewer.github.local_repo import Snapshot, blob_sha, compare_snapshots

DEMO_FIXTURES = Path(__file__).parent.parent / "fixtures" / "demo"


@dataclass
class Fault:
    """Fail matching requests `times` times. With after=True the work is done first,
    which reproduces "GitHub accepted it but we never heard back"."""

    operation: str
    status: int
    times: int = 1
    number: int | None = None
    after: bool = False
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class FakePull:
    number: int
    title: str
    body: str
    author: str
    versions: list[Snapshot]
    current: int = 0
    state: str = "open"

    @property
    def head(self) -> Snapshot:
        return self.versions[self.current]


@dataclass
class FakeRepo:
    id: int
    installation_id: int
    owner: str
    owner_id: int
    name: str
    private: bool
    base: Snapshot
    pulls: dict[int, FakePull] = field(default_factory=dict)

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    def snapshots(self) -> dict[str, Snapshot]:
        known = [self.base, *(v for p in self.pulls.values() for v in p.versions)]
        return {s.sha: s for s in known}


class FakeGitHub:
    def __init__(self, app_slug: str, web_url: str = "http://fake") -> None:
        self.app_slug = app_slug
        self.web_url = web_url  # as seen by a browser, unlike the URL workers use
        self.repos: dict[str, FakeRepo] = {}
        self.reviews: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.faults: list[Fault] = []
        self.requests: list[str] = []
        self.token_requests: list[dict[str, Any]] = []
        self._next_id = 9000

    def new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def add_fixtures(self, root: Path = DEMO_FIXTURES) -> None:
        for spec_file in sorted(root.glob("*/*/repo.json")):
            spec = json.loads(spec_file.read_text("utf-8"))
            directory = spec_file.parent
            repo = FakeRepo(
                id=spec["id"], installation_id=spec["installation_id"],
                owner=directory.parent.name, owner_id=spec["owner_id"], name=directory.name,
                private=spec["private"], base=Snapshot.load(directory / "base"),
            )  # fmt: skip
            for pull in spec["pulls"]:
                number = pull["number"]
                versions = [
                    repo.base.overlay(v, pull.get("removed"))
                    for v in sorted((directory / f"pr-{number}").iterdir())
                ]
                repo.pulls[number] = FakePull(
                    number, pull["title"], pull["body"], pull["author"], versions,
                    current=len(versions) - 1,
                )  # fmt: skip
                self.faults += [Fault(number=number, **f) for f in pull.get("faults", [])]
            self.repos[repo.full_name] = repo

    def take_fault(self, operation: str, number: int | None, *, after: bool) -> Response | None:
        for fault in self.faults:
            if (
                fault.operation == operation
                and fault.after == after
                and fault.times > 0
                and fault.number in (None, number)
            ):
                fault.times -= 1
                return JSONResponse(
                    {"message": "Injected failure"}, fault.status, headers=fault.headers
                )
        return None


def create_app(github: FakeGitHub) -> FastAPI:
    app = FastAPI(title="Fake GitHub (development only)")

    @app.post("/app/installations/{installation_id}/access_tokens", status_code=201)
    async def access_token(installation_id: int, request: Request) -> Any:
        if not request.headers.get("authorization", "").startswith("Bearer eyJ"):
            raise HTTPException(401, "A JWT is required")
        if failure := github.take_fault("token", None, after=False):
            return failure
        body = await request.json()
        github.token_requests.append({"installation_id": installation_id, **body})
        return {
            "token": f"ghs_fixture{installation_id}",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "permissions": body.get("permissions", {}),
        }

    def find_repo(owner: str, name: str, request: Request) -> FakeRepo:
        github.requests.append(f"{request.method} {request.url.path}")
        repo = github.repos.get(f"{owner}/{name}")
        token = request.headers.get("authorization", "").rpartition(" ")[2]
        # Like GitHub, do not reveal whether a repository exists to the wrong installation.
        if repo is None or token != f"ghs_fixture{repo.installation_id}":
            raise HTTPException(404, "Not Found")
        return repo

    def find_pull(number: int, repo: FakeRepo = Depends(find_repo)) -> FakePull:
        if number not in repo.pulls:
            raise HTTPException(404, "Not Found")
        return repo.pulls[number]

    api = APIRouter(prefix="/repos/{owner}/{name}")

    @api.get("/pulls/{number}")
    def get_pull(repo: FakeRepo = Depends(find_repo), pull: FakePull = Depends(find_pull)) -> Any:
        if failure := github.take_fault("pull", pull.number, after=False):
            return failure
        return {
            "number": pull.number, "state": pull.state, "title": pull.title, "body": pull.body,
            "head": {"sha": pull.head.sha}, "base": {"sha": repo.base.sha},
        }  # fmt: skip

    @api.get("/compare/{spec}")
    def compare(spec: str, repo: FakeRepo = Depends(find_repo)) -> Any:
        base_sha, _, head_sha = spec.partition("...")
        known = repo.snapshots()
        if base_sha not in known or head_sha not in known:
            raise HTTPException(404, "Not Found")
        number = next(
            (p.number for p in repo.pulls.values() if head_sha in {v.sha for v in p.versions}),
            None,
        )
        if failure := github.take_fault("compare", number, after=False):
            return failure
        files = compare_snapshots(known[base_sha], known[head_sha]).files
        return {
            "files": [
                {
                    "filename": f.path, "status": f.status, "sha": f.blob_sha,
                    "additions": f.additions, "deletions": f.deletions,
                    **({"patch": f.patch} if f.patch is not None else {}),
                }
                for f in files
            ]
        }  # fmt: skip

    @api.get("/git/trees/{sha}")
    def tree(sha: str, repo: FakeRepo = Depends(find_repo)) -> Any:
        snapshot = repo.snapshots().get(sha)
        if snapshot is None:
            raise HTTPException(404, "Not Found")
        if failure := github.take_fault("tree", None, after=False):
            return failure
        return {
            "truncated": False,
            "tree": [
                {"path": p, "type": "blob", "mode": "100644", "sha": blob_sha(c), "size": len(c)}
                for p, c in snapshot.files.items()
            ],
        }

    @api.get("/git/blobs/{sha}")
    def blob(sha: str, repo: FakeRepo = Depends(find_repo)) -> Any:
        if failure := github.take_fault("blob", None, after=False):
            return failure
        for snapshot in repo.snapshots().values():
            for content in snapshot.files.values():
                if blob_sha(content) == sha:
                    encoded = base64.encodebytes(content).decode()
                    return {"size": len(content), "encoding": "base64", "content": encoded}
        raise HTTPException(404, "Not Found")

    def paged(items: list[Any], page: int, per_page: int) -> list[Any]:
        per_page = min(per_page, 100)
        return items[(page - 1) * per_page : page * per_page]

    @api.get("/pulls/{number}/reviews")
    def list_reviews(
        repo: FakeRepo = Depends(find_repo), pull: FakePull = Depends(find_pull),
        page: int = 1, per_page: int = 30,
    ) -> Any:  # fmt: skip
        if failure := github.take_fault("list_reviews", pull.number, after=False):
            return failure
        reviews = github.reviews.get((repo.full_name, pull.number), [])
        return paged(reviews, page, per_page)

    @api.get("/pulls/{number}/reviews/{review_id}/comments")
    def list_comments(
        review_id: int, pull: FakePull = Depends(find_pull), page: int = 1, per_page: int = 30
    ) -> Any:
        if failure := github.take_fault("list_comments", pull.number, after=False):
            return failure
        return paged(github.comments.get(review_id, []), page, per_page)

    @api.post("/pulls/{number}/reviews")
    async def create_review(
        request: Request, repo: FakeRepo = Depends(find_repo), pull: FakePull = Depends(find_pull)
    ) -> Any:
        if failure := github.take_fault("create_review", pull.number, after=False):
            return failure
        body = await request.json()
        head = repo.snapshots().get(body["commit_id"])
        if head is None:
            raise HTTPException(422, "Unknown commit")
        patches = {f.path: f.patch for f in compare_snapshots(repo.base, head).files}
        for c in body.get("comments", []):
            hunks = parse_patch(patches.get(c["path"]) or "")
            wanted = {c["line"], c.get("start_line", c["line"])}
            if not any(wanted <= h.lines for h in hunks):
                raise HTTPException(422, "Line must be part of the diff")
        review_id = github.new_id()
        review = {
            "id": review_id,
            "user": {"login": f"{github.app_slug}[bot]", "type": "Bot"},
            "body": body["body"],
            "commit_id": body["commit_id"],
            "html_url": f"{github.web_url}/{repo.full_name}/pull/{pull.number}"
            f"#pullrequestreview-{review_id}",
        }
        github.reviews.setdefault((repo.full_name, pull.number), []).append(review)
        github.comments[review_id] = [
            {**c, "id": github.new_id()} for c in body.get("comments", [])
        ]
        if failure := github.take_fault("create_review", pull.number, after=True):
            return failure
        return review

    app.include_router(api)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/{owner}/{name}/pull/{number}", response_class=HTMLResponse)
    def pull_page(owner: str, name: str, number: int) -> str:
        """What was posted, so the demo has something to look at."""
        repo = github.repos.get(f"{owner}/{name}")
        if repo is None or number not in repo.pulls:
            raise HTTPException(404, "Not Found")
        pull = repo.pulls[number]
        parts = [
            "<!doctype html><meta charset=utf-8><title>Fake GitHub</title><style>"
            "body{font:15px/1.5 system-ui;max-width:820px;margin:2rem auto;padding:0 1rem}"
            "pre{white-space:pre-wrap;border:1px solid #ccc;padding:1rem;border-radius:6px}"
            "</style><p><b>Fake GitHub page.</b> Local fixture data, raw Markdown.</p>"
            f"<h1>{html.escape(pull.title)} #{number}</h1><p>{html.escape(pull.body)}</p>"
        ]
        reviews = github.reviews.get((repo.full_name, number), [])
        if not reviews:
            parts.append("<p>No reviews posted.</p>")
        for r in reviews:
            parts.append(f"<h2 id=pullrequestreview-{r['id']}>Review by {r['user']['login']}</h2>")
            parts.append(f"<pre>{html.escape(r['body'])}</pre>")
            for c in github.comments[r["id"]]:
                where = html.escape(f"{c['path']}:{c['line']}")
                parts.append(f"<h3 id=discussion_r{c['id']}>{where}</h3>")
                parts.append(f"<pre>{html.escape(c['body'])}</pre>")
        return "".join(parts)

    return app


def create_demo_app() -> FastAPI:
    from reviewer.config import get_settings

    settings = get_settings()
    if not settings.is_fixture:
        raise RuntimeError("The fake GitHub server only runs with GITHUB_MODE=fixture")
    github = FakeGitHub(settings.github_app_slug, settings.github_web_url)
    github.add_fixtures()
    return create_app(github)
