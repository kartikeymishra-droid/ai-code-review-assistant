# 4. Fake the GitHub server, not the GitHub client

**Problem.** A demo with a second, in-memory client would leave the real client untested.

**Decision.** There is one adapter. In demo and tests it talks to a small HTTP server that imitates the
endpoints we use, including token exchange, paging, "line must be in the diff", and injected failures.

**Consequences.** The demo runs the production path. The fake is only as right as our reading of
GitHub's documentation, so a run against real GitHub is still needed.
