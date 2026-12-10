from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, StringConstraints

from fulcrum.execution.limits import RateLimitExceeded, RateLimiterUnavailable
from fulcrum.rate_limits import DemoOperation

from .demo import DEMO_AGE
from .keys import IssuedKey, KeyConflict, KeyScope, KeyStore, KeySummary
from .store import AccessStore, LoginBusy, MembershipRole, Role, SESSION_AGE, Workspace


COOKIE = "fulcrum_session"
api = APIRouter(prefix="/auth", tags=["authentication"])
members_api = APIRouter(prefix="/members", tags=["workspace members"])
keys_api = APIRouter(prefix="/api-keys", tags=["workspace API keys"])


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
    workspace = str(workspace_id)
    request.state.workspace_id = workspace
    request.state.api_key = None
    authorization = request.headers.get("Authorization")
    if authorization is not None:
        scheme, _, secret = authorization.partition(" ")
        demo_expired = request.app.state.demo_store.expired(workspace) if scheme.lower() == "bearer" else None
        key = _keys(request).authenticate(secret) if scheme.lower() == "bearer" and not demo_expired else None
        if key is None:
            raise HTTPException(401, "Invalid workspace API key.", headers={"WWW-Authenticate": "Bearer"})
        request.state.demo = demo_expired is not None
        request.state.api_key = key
        request.state.role = None
        request.state.caller = f"key:{key.id}"
        return

    _check_csrf(request)
    user_id = _user(request)
    role = _access(request).role(user_id, workspace)
    if role is None:
        raise HTTPException(404, "Workspace was not found.")
    demo_expired = request.app.state.demo_store.expired(workspace)
    if demo_expired:
        raise HTTPException(401, "This demo workspace has expired.")
    request.state.demo = demo_expired is not None
    request.state.role = role
    request.state.user_id = user_id
    request.state.caller = f"user:{user_id}"


async def bind_stores(request: Request, response: Response, _: Annotated[None, Depends(workspace_access)]) -> None:
    response.headers["Cache-Control"] = "no-store"
    request.state.workspace = request.app.state.workspace_services(request.state.workspace_id)
    request.state.session_token = request.cookies.get(COOKIE)
    limiter = request.app.state.rate_limiter
    request.state.quota = limiter.for_caller(request.state.workspace_id, request.state.caller) if limiter else None


async def _charge_request(request: Request, *, dashboard: bool) -> None:
    if request.state.quota is None:
        return
    try:
        await request.state.quota.request(dashboard=dashboard)
    except RateLimitExceeded as error:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after is not None else None
        operation = "dashboard" if dashboard else "generation"
        raise HTTPException(429, f"Workspace or caller {operation} request rate limit exceeded.", headers=headers) from error
    except RateLimiterUnavailable as error:
        raise HTTPException(503, "Rate limiting is temporarily unavailable.") from error


async def _charge_demo(request: Request, operation: DemoOperation) -> None:
    limiter = request.app.state.rate_limiter
    if limiter is None:
        raise HTTPException(503, "The live demo is temporarily unavailable.")
    try:
        await limiter.admit_demo(operation)
    except RateLimitExceeded as error:
        raise HTTPException(429, f"The live demo {operation} limit was reached. Try again later.",
                            headers={"Retry-After": str(error.retry_after or 1)}) from error
    except RateLimiterUnavailable as error:
        raise HTTPException(503, "The live demo is temporarily unavailable.") from error


async def charge_generation_request(request: Request) -> None:
    await _charge_request(request, dashboard=False)
    if getattr(request.state, "demo", False):
        await _charge_demo(request, "generation")


async def charge_dashboard_request(request: Request) -> None:
    await _charge_request(request, dashboard=True)


async def charge_demo_management(request: Request) -> None:
    if getattr(request.state, "demo", False):
        await charge_dashboard_request(request)


async def charge_demo_benchmark(request: Request) -> None:
    if getattr(request.state, "demo", False):
        await _charge_demo(request, "benchmark upload")


def require_session(request: Request, _: Annotated[None, Depends(workspace_access)]) -> None:
    if request.state.api_key is not None:
        raise HTTPException(403, "This endpoint requires a user session.")


def _require_scope(request: Request, scope: KeyScope) -> None:
    key = request.state.api_key
    if key is not None and scope not in key.scopes:
        raise HTTPException(403, "This API key lacks the required scope.")


def require_generation(request: Request, _: Annotated[None, Depends(workspace_access)]) -> None:
    if request.state.api_key is None:
        _require_role(request, Role.OWNER, Role.ADMIN, Role.MEMBER)
    else:
        _require_scope(request, KeyScope.GENERATE)


def require_models_read(request: Request, _: Annotated[None, Depends(workspace_access)]) -> None:
    _require_scope(request, KeyScope.MODELS_READ)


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
async def login(body: Credentials, request: Request, response: Response) -> None:
    _check_csrf(request)
    limiter = request.app.state.rate_limiter
    if limiter is not None:
        try:
            await limiter.admit_login(body.username)
        except RateLimitExceeded as error:
            raise HTTPException(429, "Too many sign-in attempts. Try again shortly.",
                                headers={"Retry-After": str(error.retry_after or 1)}) from error
        except RateLimiterUnavailable as error:
            raise HTTPException(503, "Sign-in is temporarily unavailable.") from error
    store = _access(request)
    try:
        token = await run_in_threadpool(store.start_session, body.username, body.password)
    except LoginBusy as error:
        raise HTTPException(503, "Sign-in is busy. Try again shortly.", headers={"Retry-After": "1"}) from error
    if token is None:
        raise HTTPException(401, "Invalid username or password.")
    previous = request.cookies.get(COOKIE)
    if previous:
        await run_in_threadpool(store.end_session, previous)
    _set_session_cookie(request, response, token, int(SESSION_AGE.total_seconds()))


def _set_session_cookie(request: Request, response: Response, token: str, max_age: int) -> None:
    response.set_cookie(
        COOKIE, token, httponly=True, secure=request.app.state.session_secure_cookie, samesite="strict",
        max_age=max_age,
    )
    response.headers["Cache-Control"] = "no-store"


@api.get("/demo")
def demo_availability(request: Request, response: Response) -> dict[str, bool]:
    response.headers["Cache-Control"] = "no-store"
    return {"enabled": request.app.state.demo_enabled}


@api.post("/demo", status_code=201)
async def start_demo(request: Request, response: Response) -> Workspace:
    _check_csrf(request)
    if not request.app.state.demo_enabled:
        raise HTTPException(404, "The live demo is disabled.")
    previous = request.cookies.get(COOKIE)
    if previous and len(previous) == 43 and await run_in_threadpool(_access(request).session_user, previous):
        raise HTTPException(409, "Sign out before starting a live demo.")
    await _charge_demo(request, "sign-in")
    workspace, token = await run_in_threadpool(request.app.state.demo_store.start)
    _set_session_cookie(request, response, token, int(DEMO_AGE.total_seconds()))
    return workspace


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
    user_id = _user(request)
    if request.app.state.demo_store.owns_demo(user_id):
        raise HTTPException(403, "The live demo includes one workspace.")
    return _access(request).create_workspace(body.name, user_id)


@members_api.get("", dependencies=[Depends(require_owner), Depends(charge_demo_management)])
def list_members(request: Request) -> list[dict]:
    return _access(request).list_members(request.state.workspace_id)


@members_api.put("", status_code=204, dependencies=[Depends(require_owner), Depends(charge_demo_management)])
def set_member(body: MemberUpdate, request: Request) -> None:
    if not _access(request).set_member(request.state.workspace_id, request.state.user_id, body.username, body.role):
        raise HTTPException(404, "Eligible workspace member was not found.")


class KeyCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    scopes: frozenset[KeyScope] = Field(min_length=1)


class KeyRotation(BaseModel):
    version: int = Field(ge=1, strict=True)


def _keys(request: Request) -> KeyStore:
    return KeyStore(request.app.state.database_engine, request.state.workspace_id)


@keys_api.get("", dependencies=[Depends(require_admin), Depends(charge_demo_management)])
def list_keys(request: Request) -> list[KeySummary]:
    return _keys(request).list()


@keys_api.post("", status_code=201, dependencies=[Depends(require_admin), Depends(charge_demo_management)])
def create_key(body: KeyCreate, request: Request) -> IssuedKey:
    return _keys(request).create(body.name, body.scopes)


@keys_api.post("/{key_id}/rotate", dependencies=[Depends(require_admin), Depends(charge_demo_management)])
def rotate_key(key_id: UUID, body: KeyRotation, request: Request) -> IssuedKey:
    try:
        result = _keys(request).rotate(key_id, body.version)
    except KeyConflict as error:
        raise HTTPException(409, "The API key changed. Refresh the list before retrying.") from error
    if result is None:
        raise HTTPException(404, "API key was not found.")
    return result


@keys_api.delete("/{key_id}", status_code=204, dependencies=[Depends(require_admin)])
def revoke_key(key_id: UUID, request: Request) -> None:
    if not _keys(request).revoke(key_id):
        raise HTTPException(404, "API key was not found.")
