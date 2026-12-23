"""Checks a running demo end to end. Standard library only.

python scripts/smoke_demo.py

Expects the state right after the demo starts, and retries the one deliberately failed review.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

WEB = "http://localhost:3000"
EXPECTED = {
    ("acme-demo/payments-api", 12, "succeeded"),
    ("acme-demo/payments-api", 15, "succeeded"),
    ("acme-demo/payments-api", 15, "superseded"),
    ("acme-demo/payments-api", 18, "succeeded"),
    ("acme-demo/payments-api", 21, "succeeded"),
    ("acme-demo/payments-api", 23, "failed"),
}


class Browser:
    """Goes through the dashboard's origin, like a real browser would."""

    def __init__(self) -> None:
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def call(self, path: str, method: str = "GET", body: object = None) -> tuple[int, object]:
        request = urllib.request.Request(
            WEB + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Origin": WEB},
        )
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, None


def check(name: str, ok: bool) -> None:
    print(("ok    " if ok else "FAIL  ") + name)
    if not ok:
        sys.exit(1)


def wait_for(description: str, probe, seconds: int = 60):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if result := probe():
            return result
        time.sleep(1)
    check(f"{description} within {seconds}s", False)


def dashboard_is_up() -> bool:
    try:
        return Browser().call("/api/runs")[0] == 401
    except OSError:  # nothing listens yet
        return False


def main() -> None:
    wait_for("dashboard answers", dashboard_is_up)
    alice, bob = Browser(), Browser()
    check("anonymous access refused", alice.call("/api/runs")[0] == 401)
    check("alice signs in", alice.call("/api/auth/demo", "POST", {"login": "demo-alice"})[0] == 200)
    check("bob signs in", bob.call("/api/auth/demo", "POST", {"login": "demo-bob"})[0] == 200)

    def runs(who: Browser) -> list[dict]:
        return who.call("/api/runs")[1]["runs"]

    def settled() -> list[dict] | None:
        found = runs(alice)
        done = len(found) >= 6 and all(r["finished_at"] for r in found)
        return found if done else None

    found = wait_for("all reviews finish", settled, 90)
    state = {(r["repository"], r["pr_number"], r["status"]) for r in found}
    retried_before = ("acme-demo/payments-api", 23, "succeeded") in state
    if not retried_before:
        check("every review reached its expected state", state == EXPECTED)
        failed = next(r for r in found if r["status"] == "failed")
        check("retry accepted", alice.call(f"/api/runs/{failed['id']}/retry", "POST")[0] == 202)
        wait_for(
            "retried review succeeds",
            lambda: alice.call(f"/api/runs/{failed['id']}")[1]["status"] == "succeeded",
        )
        check("failed review succeeds after a manual retry", True)

    def detail(number: int) -> dict:
        run = next(r for r in runs(alice) if r["pr_number"] == number and r["status"] == "succeeded")
        return alice.call(f"/api/runs/{run['id']}")[1]

    refunds = detail(12)
    titles = [f["title"] for f in refunds["items"]]
    check("three findings on #12", len(titles) == 3)
    check("finding outside the change was dropped", refunds["rejected"] == {"outside_changed_code": 1})
    check("comments were posted", all(f["comment_url"] for f in refunds["items"]))
    check("transient failure on #18 was retried", detail(18)["attempt"] == 2)
    check("clean change #18 has no findings", detail(18)["items"] == [])
    injected = detail(21)
    check("defect found despite injected instructions on #21", len(injected["items"]) == 1)
    check("skipped files explained on #21", injected["coverage"]["counts"]["skipped"] == 3)

    finding = refunds["items"][0]["id"]
    path = f"/api/findings/{finding}/feedback"
    check("feedback saved", alice.call(path, "PUT", {"verdict": "useful"})[0] == 200)
    check("bob cannot give feedback on it", bob.call(path, "PUT", {"verdict": "useful"})[0] == 404)
    check("bob cannot open the review", bob.call(f"/api/runs/{refunds['id']}")[0] == 404)
    check("bob sees only globex", {r["repository"] for r in runs(bob)} == {"globex-demo/inventory-service"})
    print("\nDemo works end to end.")


if __name__ == "__main__":
    main()
