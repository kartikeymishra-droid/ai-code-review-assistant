"""Seeds the local demo by sending signed webhooks to the running API, as GitHub would.

python -m reviewer.demo [--api URL]     Safe to run again: known revisions are not repeated.
"""

import argparse
import hashlib
import hmac
import json
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from reviewer.config import get_settings
from reviewer.github.fake_server import FakeGitHub, FakePull, FakeRepo


def repository_payload(repo: FakeRepo) -> dict[str, Any]:
    return {
        "id": repo.id,
        "full_name": repo.full_name,
        "private": repo.private,
        "owner": {"id": repo.owner_id, "login": repo.owner, "type": "Organization"},
    }


def pull_request_payload(
    repo: FakeRepo, pull: FakePull, action: str, version: int, updated_at: datetime
) -> dict[str, Any]:
    return {
        "action": action,
        "pull_request": {
            "number": pull.number,
            "title": pull.title,
            "user": {"id": 1, "login": pull.author},
            "updated_at": updated_at.isoformat(),
            "head": {"sha": pull.versions[version].sha},
            "base": {"sha": repo.base.sha},
        },
        "repository": repository_payload(repo),
        "installation": {"id": repo.installation_id},
    }


def installation_payload(repos: list[FakeRepo], action: str = "created") -> dict[str, Any]:
    first = repos[0]
    return {
        "action": action,
        "installation": {
            "id": first.installation_id,
            "account": {"id": first.owner_id, "login": first.owner, "type": "Organization"},
        },
        "repositories": [repository_payload(r) for r in repos],
    }


def signed_headers(secret: str, event: str, body: bytes, delivery: str) -> dict[str, str]:
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": f"sha256={signature}",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://localhost:8000")
    args = parser.parse_args()
    settings = get_settings()
    if not settings.is_fixture:
        raise SystemExit("Demo data is only for GITHUB_MODE=fixture")
    secret = settings.github_webhook_secret.get_secret_value()

    def send(event: str, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        request = urllib.request.Request(  # noqa: S310 - operator-supplied local URL
            f"{args.api}/api/webhooks/github", data=body,
            headers=signed_headers(secret, event, body, str(uuid.uuid4())),
        )  # fmt: skip
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            print(event, payload["action"], json.load(response)["status"])

    github = FakeGitHub(settings.github_app_slug)
    github.add_fixtures()
    by_installation: dict[int, list[FakeRepo]] = {}
    for repo in github.repos.values():
        by_installation.setdefault(repo.installation_id, []).append(repo)
    for repos in by_installation.values():
        send("installation", installation_payload(repos))
    now = datetime.now(UTC).replace(microsecond=0)
    for repo in github.repos.values():
        for pull in repo.pulls.values():
            for version in range(len(pull.versions)):
                action = "opened" if version == 0 else "synchronize"
                when = now + timedelta(seconds=version)
                send("pull_request", pull_request_payload(repo, pull, action, version, when))


if __name__ == "__main__":
    main()
