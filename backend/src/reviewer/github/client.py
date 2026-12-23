"""The only code that talks to GitHub. Works against api.github.com or the local fake server."""

import base64
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from typing import Any

import httpx2
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from githubkit import AppInstallationAuthStrategy, GitHub
from githubkit.exception import (
    RateLimitExceeded,
    RequestError,
    RequestFailed,
    RequestTimeout,
)

from reviewer.analysis.source import BlobTooLarge, ChangedFile, Comparison, Tree, TreeEntry
from reviewer.config import Settings
from reviewer.errors import PermanentError, RejectedByGitHub, TransientError

PER_PAGE = 100
MAX_PAGES = 30
COMPARE_FILE_LIMIT = 300  # documented GitHub maximum
_HEADERS = {"X-GitHub-Api-Version": "2022-11-28"}


@dataclass(frozen=True)
class PullRequest:
    number: int
    state: str
    title: str
    body: str
    head_sha: str
    base_sha: str


@dataclass(frozen=True)
class RemoteReview:
    id: int
    body: str
    author: str
    author_type: str
    html_url: str | None


@dataclass(frozen=True)
class RemoteComment:
    id: int
    body: str


@dataclass(frozen=True)
class InlineComment:
    path: str
    line: int
    start_line: int | None
    body: str


@dataclass(frozen=True)
class AccessibleRepository:
    github_repository_id: int
    can_write: bool


@lru_cache
def _ephemeral_key() -> str:
    """The fake server does not check JWT signatures, but the App auth flow needs a key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _translate(operation: str, exc: Exception) -> Exception:
    # Failures while fetching an installation token arrive wrapped in a generic RequestError.
    if type(exc) is RequestError and isinstance(exc.exc, RequestError):
        exc = exc.exc
    if isinstance(exc, RateLimitExceeded):
        wait = max(1.0, exc.retry_after / timedelta(seconds=1))
        return TransientError("github_rate_limited", f"GitHub rate limit during {operation}", wait)
    if isinstance(exc, RequestTimeout):
        return TransientError("github_timeout", f"GitHub timed out during {operation}")
    if isinstance(exc, RequestFailed):
        status = exc.response.status_code
        message = f"GitHub returned HTTP {status} during {operation}"
        if status >= 500 or status in (408, 429):
            return TransientError("github_unavailable", message)
        if status == 422:
            return RejectedByGitHub("github_rejected", message)
        codes = {401: "github_auth", 403: "github_forbidden", 404: "github_not_found"}
        return PermanentError(codes.get(status, "github_error"), message)
    cause = exc.exc if isinstance(exc, RequestError) else exc
    if isinstance(cause, httpx2.TransportError):
        return TransientError("github_unreachable", f"Could not reach GitHub during {operation}")
    # githubkit also wraps things that are not network trouble, such as an unreadable private
    # key or our own time limit. Hand those on as they are.
    return cause


def _call(github: GitHub[Any], operation: str, method: str, url: str, **kwargs: Any) -> Any:
    try:
        response = github.request(method, url, headers=_HEADERS, **kwargs)
    except RequestError as exc:
        raise _translate(operation, exc) from exc
    return response.raw_response.json()


def _paginate(
    github: GitHub[Any], operation: str, url: str, key: str | None = None
) -> Iterator[dict[str, Any]]:
    for page in range(1, MAX_PAGES + 1):
        data = _call(github, operation, "GET", url, params={"per_page": PER_PAGE, "page": page})
        items = data[key] if key else data
        yield from items
        if len(items) < PER_PAGE:
            return
    # Acting on a partial list could, for example, post a second review.
    raise PermanentError("github_too_many_pages", f"Too many pages during {operation}")


def _client(settings: Settings, auth: Any) -> GitHub[Any]:
    return GitHub(
        auth,
        base_url=settings.github_api_url,
        user_agent="ai-code-review-assistant",
        timeout=settings.github_timeout_seconds,
        http_cache=False,
        auto_retry=False,  # retries are durable and live in the job layer
    )


class RepositoryClient:
    """Access to one repository with a token limited to that repository."""

    def __init__(
        self, settings: Settings, installation_id: int, repository_id: int, full_name: str
    ) -> None:
        private_key = settings.github_private_key.get_secret_value().replace("\\n", "\n")
        if settings.is_fixture and not private_key:
            private_key = _ephemeral_key()
        self._github = _client(
            settings,
            AppInstallationAuthStrategy(
                settings.github_app_id or "1",
                private_key,
                installation_id,
                repository_ids=[repository_id],
                permissions={"contents": "read", "pull_requests": "write", "metadata": "read"},
            ),
        )
        self._root = f"/repos/{full_name}"

    def get_pull(self, number: int) -> PullRequest:
        d = _call(self._github, "get pull request", "GET", f"{self._root}/pulls/{number}")
        return PullRequest(
            number=d["number"], state=d["state"], title=d["title"] or "", body=d["body"] or "",
            head_sha=d["head"]["sha"], base_sha=d["base"]["sha"],
        )  # fmt: skip

    def compare(self, base_sha: str, head_sha: str) -> Comparison:
        # Three-dot comparison by SHA. Unlike /pulls/N/files it cannot shift under us.
        # Pages here paginate commits; files only ever appear on page 1.
        d = _call(
            self._github, "compare commits", "GET",
            f"{self._root}/compare/{base_sha}...{head_sha}",
            params={"per_page": 1, "page": 1},
        )  # fmt: skip
        files = [
            ChangedFile(
                path=f["filename"], status=f["status"], blob_sha=f.get("sha"),
                patch=f.get("patch"), additions=f["additions"], deletions=f["deletions"],
            )
            for f in d.get("files") or []
        ]  # fmt: skip
        return Comparison(files, truncated=len(files) >= COMPARE_FILE_LIMIT)

    def tree(self, sha: str) -> Tree:
        d = _call(
            self._github, "list files", "GET", f"{self._root}/git/trees/{sha}",
            params={"recursive": "1"},
        )  # fmt: skip
        entries = {
            e["path"]: TreeEntry(e["path"], e["sha"], e.get("size", 0))
            for e in d["tree"]
            if e["type"] == "blob" and e.get("mode") != "120000"  # not symlinks
        }
        return Tree(entries, truncated=bool(d.get("truncated")))

    def blob(self, sha: str, max_bytes: int) -> bytes:
        d = _call(self._github, "read file", "GET", f"{self._root}/git/blobs/{sha}")
        if d["size"] > max_bytes:
            raise BlobTooLarge
        return base64.b64decode(d["content"])

    def list_reviews(self, number: int) -> Iterator[RemoteReview]:
        for r in _paginate(self._github, "list reviews", f"{self._root}/pulls/{number}/reviews"):
            user = r.get("user") or {}
            yield RemoteReview(
                r["id"], r.get("body") or "", user.get("login", ""), user.get("type", ""),
                r.get("html_url"),
            )  # fmt: skip

    def list_review_comments(self, number: int, review_id: int) -> list[RemoteComment]:
        url = f"{self._root}/pulls/{number}/reviews/{review_id}/comments"
        return [
            RemoteComment(c["id"], c.get("body") or "")
            for c in _paginate(self._github, "list review comments", url)
        ]

    def create_review(
        self, number: int, head_sha: str, body: str, comments: list[InlineComment]
    ) -> RemoteReview:
        payload: dict[str, Any] = {
            "commit_id": head_sha,
            "event": "COMMENT",  # never approves or blocks
            "body": body,
            "comments": [
                {
                    "path": c.path, "line": c.line, "side": "RIGHT", "body": c.body,
                    **({"start_line": c.start_line, "start_side": "RIGHT"} if c.start_line else {}),
                }
                for c in comments
            ],
        }  # fmt: skip
        r = _call(
            self._github, "create review", "POST", f"{self._root}/pulls/{number}/reviews",
            json=payload,
        )  # fmt: skip
        user = r.get("user") or {}
        return RemoteReview(
            r["id"],
            r.get("body") or "",
            user.get("login", ""),
            user.get("type", ""),
            r.get("html_url"),
        )


class PinnedRevision:
    """RevisionSource for one repository at fixed commits."""

    def __init__(self, client: RepositoryClient, base_sha: str, head_sha: str) -> None:
        self._client, self._base, self._head = client, base_sha, head_sha

    def compare(self) -> Comparison:
        return self._client.compare(self._base, self._head)

    def head_tree(self) -> Tree:
        return self._client.tree(self._head)

    def read_blob(self, blob_sha: str, max_bytes: int) -> bytes:
        return self._client.blob(blob_sha, max_bytes)


def user_access(settings: Settings, user_token: str) -> dict[int, list[AccessibleRepository]]:
    """Installation ID -> repositories this user can see through it, according to GitHub."""
    github = _client(settings, user_token)
    access: dict[int, list[AccessibleRepository]] = {}
    for inst in _paginate(github, "list installations", "/user/installations", "installations"):
        url = f"/user/installations/{inst['id']}/repositories"
        access[inst["id"]] = [
            AccessibleRepository(r["id"], bool((r.get("permissions") or {}).get("push")))
            for r in _paginate(github, "list repositories", url, "repositories")
        ]
    return access
