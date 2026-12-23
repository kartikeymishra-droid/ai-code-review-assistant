"""Breaks real containers and checks that no review is lost or posted twice.

python scripts/failure_drills.py        takes about a minute

Runs in its own Compose project, so a running demo is not touched. Build the images first by
starting the demo once.
"""

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent
FILES = ("docker-compose.yml", "docker-compose.demo.yml", "scripts/drill.compose.yml")
COMPOSE = ["docker", "compose", "--project-directory", str(ROOT)]
for name in FILES:
    COMPOSE += ["-f", str(ROOT / name)]


def compose(*args: str) -> str:
    result = subprocess.run([*COMPOSE, *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode:
        sys.exit(f"docker compose {' '.join(args)} failed:\n{result.stderr}")
    return result.stdout.strip()


def sql(query: str) -> str:
    return compose("exec", "-T", "postgres", "psql", "-U", "reviewer", "-Atc", query)


def wait_sql(query: str, wanted: str, seconds: int = 60) -> None:
    value = ""
    deadline = time.time() + seconds
    while time.time() < deadline:
        value = sql(query)
        if value == wanted:
            return
        time.sleep(0.5)
    sys.exit(f"FAIL  waited {seconds}s for {wanted!r}, still {value!r}: {query}")


def check(name: str, actual: str, wanted: str) -> None:
    if actual != wanted:
        sys.exit(f"FAIL  {name}: expected {wanted!r}, got {actual!r}")
    print(f"ok    {name}")


ACTIVE = "SELECT count(*) FROM review_runs WHERE status IN ('pending','running')"
STATES = (
    "SELECT string_agg(status || '=' || n, ' ' ORDER BY status) FROM "
    "(SELECT status, count(*) n FROM review_runs GROUP BY 1) s"
)
REVIEWS_ON_GITHUB = (
    "import urllib.request as u\n"
    "total = 0\n"
    "for path in ['acme-demo/payments-api/pull/%d' % n for n in (12, 15, 18, 21, 23)]"
    " + ['globex-demo/inventory-service/pull/4']:\n"
    "    page = u.urlopen('http://127.0.0.1:8090/' + path).read().decode()\n"
    "    total += page.count('<h2 id=pullrequestreview-')\n"
    "print(total)"
)
FINAL = "failed=1 succeeded=5 superseded=1"  # #23 fails by design until someone retries it


def reviews_on_github() -> str:
    return compose("exec", "-T", "fake-github", "python", "-c", REVIEWS_ON_GITHUB)


def fresh_start() -> None:
    compose("down", "-v", "--timeout", "1")
    compose("up", "-d", "--wait", "api", "dispatcher", "worker", "fake-github")


def redis_outage() -> None:
    print("\nRedis is down while webhooks arrive")
    fresh_start()
    compose("stop", "--timeout", "1", "redis")
    seeded = compose("run", "--rm", "--no-deps", "demo-seed")
    check("every pull request webhook accepted", str(seeded.count("queued")), "7")
    check("work is stored", sql("SELECT count(*) FROM review_runs"), "7")
    compose("start", "redis")
    wait_sql(ACTIVE, "0")
    check("every review finished after Redis returned", sql(STATES), FINAL)
    check("no review posted twice", reviews_on_github(), "4")


def worker_killed() -> None:
    print("\nWorker is killed during a review")
    fresh_start()
    compose("pause", "fake-github")  # reviews now hang in the middle of a request
    compose("run", "--rm", "--no-deps", "demo-seed")
    wait_sql("SELECT count(*) > 0 FROM review_runs WHERE status = 'running'", "t")
    compose("kill", "worker")
    check("a review is left behind as running",
          sql("SELECT count(*) > 0 FROM review_runs WHERE status = 'running'"), "t")  # fmt: skip
    compose("unpause", "fake-github")
    compose("up", "-d", "--no-deps", "worker")
    wait_sql(ACTIVE, "0")
    check("every review finished", sql(STATES), FINAL)
    check("the abandoned review was tried again",
          sql("SELECT count(*) > 0 FROM review_runs WHERE attempt > 1 AND pr_number <> 18"), "t")  # fmt: skip
    check("no review posted twice", reviews_on_github(), "4")


if __name__ == "__main__":
    try:
        redis_outage()
        worker_killed()
        print("\nBoth drills passed.")
    finally:
        subprocess.run([*COMPOSE, "down", "-v", "--timeout", "1"], capture_output=True)
