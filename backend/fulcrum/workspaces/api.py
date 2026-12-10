from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints

from .store import AccessStore, LoginBusy, MembershipRole, Role, SESSION_AGE, Workspace


COOKIE = "fulcrum_session"
api = APIRouter(prefix="/auth", tags=["authentication"])
members_api = APIRouter(prefix="/members", tags=["workspace members"])


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class WorkspaceName(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class MemberUpdate(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    role: MembershipRole | None


def _access(request: Request) -> AccessStore:
    return request.app.state.access_store


def _check_csrf(request: Request) -> None:
    if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("X-Fulcrum-Request") != "1":
        raise HTTPException(403, "Missing request verification header.")


def _user(request: Request) -> str:
    token = request.cookies.get(COOKIE)
    user_id = _access(request).session_user(token) if token and len(token) == 43 else None
    if user_id is None:
        raise HTTPException(401, "Sign in to Fulcrum.")
    return user_id


def workspace_access(request: Request, workspace_id: UUID) -> None:
    _check_csrf(request)
    user_id = _user(request)
    workspace = str(workspace_id)
    role = _access(request).role(user_id, workspace)
    if role is None:
        raise HTTPException(404, "Workspace was not found.")
    request.state.role = role
    request.state.user_id = user_id
    request.state.workspace_id = workspace


async def bind_stores(request: Request, response: Response, _: Annotated[None, Depends(workspace_access)]) -> None:
    response.headers["Cache-Control"] = "no-store"
    request.state.workspace = request.app.state.workspace_services(request.state.workspace_id)
    request.state.session_token = request.cookies[COOKIE]


def _require_role(request: Request, *roles: Role) -> None:
    if request.state.role not in roles:
        raise HTTPException(403, "Your workspace role does not allow this action.")


def require_member(request: Request, _: Annotated[None, Depends(workspace_access)]) -> None:
    _require_role(request, Role.OWNER, Role.ADMIN, Role.MEMBER)


def require_admin(request: Request, _: Annotated[None, Depends(workspace_access)]) -> None:
    _require_role(request, Role.OWNER, Role.ADMIN)


def require_owner(request: Request, _: Annotated[None, Depends(workspace_access)]) -> None:
    _require_role(request, Role.OWNER)


@api.post("/login", status_code=204)
def login(body: Credentials, request: Request, response: Response) -> None:
    _check_csrf(request)
    store = _access(request)
    try:
        token = store.start_session(body.username, body.password)
    except LoginBusy as error:
        raise HTTPException(503, "Sign-in is busy. Try again shortly.", headers={"Retry-After": "1"}) from error
    if token is None:
        raise HTTPException(401, "Invalid username or password.")
    previous = request.cookies.get(COOKIE)
    if previous:
        store.end_session(previous)
    response.set_cookie(
        COOKIE, token, httponly=True, secure=request.app.state.session_secure_cookie, samesite="strict",
        max_age=int(SESSION_AGE.total_seconds()),
    )
    response.headers["Cache-Control"] = "no-store"


@api.post("/logout", status_code=204)
def logout(request: Request, response: Response) -> None:
    _check_csrf(request)
    token = request.cookies.get(COOKIE)
    if token:
        _access(request).end_session(token)
    response.delete_cookie(COOKIE, secure=request.app.state.session_secure_cookie, httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"


@api.get("/workspaces")
def list_workspaces(request: Request, response: Response) -> list[Workspace]:
    response.headers["Cache-Control"] = "no-store"
    return _access(request).list_workspaces(_user(request))


@api.post("/workspaces", status_code=201)
def create_workspace(body: WorkspaceName, request: Request) -> Workspace:
    _check_csrf(request)
    return _access(request).create_workspace(body.name, _user(request))


@members_api.get("", dependencies=[Depends(require_owner)])
def list_members(request: Request) -> list[dict]:
    return _access(request).list_members(request.state.workspace_id)


@members_api.put("", status_code=204, dependencies=[Depends(require_owner)])
def set_member(body: MemberUpdate, request: Request) -> None:
    if not _access(request).set_member(request.state.workspace_id, request.state.user_id, body.username, body.role):
        raise HTTPException(404, "Eligible workspace member was not found.")
