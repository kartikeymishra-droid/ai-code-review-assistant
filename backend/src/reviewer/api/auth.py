"""Sign-in with GitHub, and who may see what.

Permissions are copied from GitHub at sign-in and expire with the session. Every query that
returns repository data goes through visible_repositories().
"""

import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx2
from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import Select, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from reviewer.config import Settings, get_settings
from reviewer.db import db_session, transaction
from reviewer.errors import ReviewError
from reviewer.github.client import AccessibleRepository, user_access
from reviewer.models import (
    AuditLog,
    Installation,
    InstallationStatus,
    Membership,
    Repository,
    RepositoryGrant,
    User,
    Workspace,
)
from reviewer.observability import get_logger

log = get_logger(__name__)
router = APIRouter(prefix="/api/auth")

# Login name -> workspace it may open. Exists only so isolation can be seen in the demo.
DEMO_USERS = {"demo-alice": "acme-demo", "demo-bob": "globex-demo"}


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    login: str
    is_demo: bool


def current_user(
    request: Request,
    session: Session = Depends(db_session),
    settings: Settings = Depends(get_settings),
) -> CurrentUser:
    raw = request.session.get("user_id")
    user = session.get(User, uuid.UUID(raw)) if raw else None
    # A demo cookie is worthless once demo login is off.
    if user is None or (user.is_demo and not settings.demo_login_enabled):
        raise HTTPException(401, "Sign in to continue")
    return CurrentUser(user.id, user.login, user.is_demo)


def require_same_origin(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """CSRF defence on top of SameSite=Lax: browsers always send Origin on these methods."""
    origin = request.headers.get("origin")
    expected = urlsplit(settings.public_url)
    if origin != f"{expected.scheme}://{expected.netloc}":
        raise HTTPException(403, "Cross-origin request refused")


def visible_repositories(user: CurrentUser) -> Select[uuid.UUID]:
    """IDs of repositories the user may read: workspace member AND granted by GitHub."""
    return (
        select(Repository.id)
        .join(
            Membership,
            (Membership.workspace_id == Repository.workspace_id) & (Membership.user_id == user.id),
        )
        .join(
            RepositoryGrant,
            (RepositoryGrant.repository_id == Repository.id) & (RepositoryGrant.user_id == user.id),
        )
    )


def replace_grants(
    session: Session, user_id: uuid.UUID, access: dict[int, list[AccessibleRepository]]
) -> None:
    """Make memberships and grants match exactly what GitHub just reported."""
    session.execute(delete(RepositoryGrant).where(RepositoryGrant.user_id == user_id))
    session.execute(delete(Membership).where(Membership.user_id == user_id))
    for github_installation_id, repositories in access.items():
        installation = session.scalar(
            select(Installation).where(
                Installation.github_installation_id == github_installation_id,
                Installation.status != InstallationStatus.DELETED,
            )
        )
        if installation is None:
            continue
        session.execute(
            insert(Membership)
            .values(user_id=user_id, workspace_id=installation.workspace_id)
            .on_conflict_do_nothing()
        )
        writable = {r.github_repository_id: r.can_write for r in repositories}
        known = session.execute(
            select(Repository.id, Repository.github_repository_id).where(
                Repository.installation_id == installation.id,
                Repository.github_repository_id.in_(writable),
            )
        ).all()
        for repository_id, github_id in known:
            session.add(
                RepositoryGrant(
                    user_id=user_id, repository_id=repository_id, can_write=writable[github_id]
                )
            )


def _start_session(request: Request, user_id: uuid.UUID) -> None:
    request.session.clear()
    request.session["user_id"] = str(user_id)


# --- GitHub sign-in --------------------------------------------------------


def _oauth_client(settings: Settings) -> Any:
    oauth = OAuth()
    oauth.register(
        "github",
        client_id=settings.github_client_id,
        client_secret=settings.github_client_secret.get_secret_value(),
        authorize_url=f"{settings.github_web_url}/login/oauth/authorize",
        access_token_url=f"{settings.github_web_url}/login/oauth/access_token",
        api_base_url=f"{settings.github_api_url}/",
        client_kwargs={"code_challenge_method": "S256"},
    )
    return oauth.create_client("github")


def _require_github(settings: Settings) -> None:
    if settings.is_fixture:
        raise HTTPException(404, "GitHub sign-in is not configured in demo mode")


@router.get("/github/login")
async def github_login(request: Request, settings: Settings = Depends(get_settings)) -> Any:
    _require_github(settings)
    callback = f"{settings.public_url}/api/auth/github/callback"
    return await _oauth_client(settings).authorize_redirect(request, callback)


@router.get("/github/callback")
async def github_callback(request: Request, settings: Settings = Depends(get_settings)) -> Any:
    _require_github(settings)
    client = _oauth_client(settings)
    try:
        token = await client.authorize_access_token(request)  # checks state and PKCE
        profile_response = await client.get("user", token=token)
        profile_response.raise_for_status()
        profile = profile_response.json()
        access = await run_in_threadpool(user_access, settings, token["access_token"])
    except (OAuthError, ReviewError, httpx2.HTTPError) as exc:
        log.warning("github_login_failed", error=type(exc).__name__)
        return RedirectResponse(f"{settings.public_url}/login?error=github", 303)
    # The token is used for this one sync and then dropped; it is never stored.
    user_id = await run_in_threadpool(_save_github_user, profile["id"], profile["login"], access)
    _start_session(request, user_id)
    return RedirectResponse(settings.public_url, 303)


def _save_github_user(
    github_user_id: int, login: str, access: dict[int, list[AccessibleRepository]]
) -> uuid.UUID:
    with transaction() as session:
        user_id: uuid.UUID | None = session.scalar(
            insert(User)
            .values(github_user_id=github_user_id, login=login)
            .on_conflict_do_update(index_elements=[User.github_user_id], set_={"login": login})
            .returning(User.id)
        )
        assert user_id is not None  # noqa: S101 - upsert always returns a row
        replace_grants(session, user_id, access)
        session.add(
            AuditLog(
                actor_user_id=user_id, actor=login, action="user.login",
                target_type="user", target_id=str(user_id), details={"method": "github"},
            )
        )  # fmt: skip
    return user_id


# --- Development-only demo sign-in -----------------------------------------


class DemoLogin(BaseModel):
    login: str


@router.post("/demo", dependencies=[Depends(require_same_origin)])
def demo_login(
    body: DemoLogin,
    request: Request,
    session: Session = Depends(db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    if not settings.demo_login_enabled:
        raise HTTPException(404, "Not found")
    workspace_login = DEMO_USERS.get(body.login)
    if workspace_login is None:
        raise HTTPException(400, "Unknown demo user")
    user = session.scalar(select(User).where(User.login == body.login, User.is_demo))
    if user is None:
        user = User(login=body.login, is_demo=True)
        session.add(user)
        session.flush()
    installations = session.scalars(
        select(Installation)
        .join(Workspace, Workspace.id == Installation.workspace_id)
        .where(Workspace.login == workspace_login, Workspace.is_demo)
    ).all()
    access = {
        i.github_installation_id: [
            AccessibleRepository(github_id, can_write=True)
            for github_id in session.scalars(
                select(Repository.github_repository_id).where(Repository.installation_id == i.id)
            )
        ]
        for i in installations
    }
    replace_grants(session, user.id, access)
    _start_session(request, user.id)
    return {"login": user.login}


@router.post("/logout", dependencies=[Depends(require_same_origin)])
def logout(request: Request) -> dict[str, str]:
    request.session.clear()
    return {"status": "signed_out"}


@router.get("/options")
def login_options(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return {
        "github": not settings.is_fixture,
        "demo_users": [{"login": u, "workspace": w} for u, w in DEMO_USERS.items()]
        if settings.demo_login_enabled
        else [],
    }
