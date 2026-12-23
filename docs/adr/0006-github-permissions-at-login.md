# 6. Copy repository permissions from GitHub at sign-in

**Problem.** Belonging to an organization does not mean a person may read all of its private code.

**Decision.** Sign-in uses the App's OAuth flow through Authlib, with state and PKCE. We then ask GitHub
which repositories the user can reach and store them as grants. Every query needs a workspace membership
and a grant. The user's token is dropped after that.

**Consequences.** No passwords or user tokens are stored, and queries need no GitHub call. Access removed
on GitHub stays visible until the session ends, at most 8 hours.
