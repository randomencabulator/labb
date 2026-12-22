"""The OAuth routes (oauth.py) and the discovery documents MCP clients start from:

- `/.well-known/oauth-protected-resource[/mcp]` (RFC 9728): `/mcp` is signed in to here
- `/.well-known/oauth-authorization-server` (RFC 8414): the endpoints below
- `POST /oauth/register` (RFC 7591), `GET /oauth/authorize`, `POST /oauth/token` (form-encoded, as
  RFC 6749 says), `POST /oauth/revoke` (RFC 7009)
- `GET|POST /oauth/requests/{id}`: the sign-in waiting on labb's page (`/?connect=<id>`), answered
  only from a browser session, never a key
- `GET /oauth/grants`, `DELETE /oauth/grants/{id}`: the clients you approved, in Settings → API keys

The addresses are LABB_PUBLIC_URL's when it's set (behind a proxy the request's may not be the one
the world uses), else the request's."""

import os
from html import escape
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from labb.server import oauth
from labb.server.auth_routes import MCP_USER, base_url, bearer_key, current_user

router = APIRouter()


def issuer(request: Request) -> str:
    return os.getenv("LABB_PUBLIC_URL", "").strip().rstrip("/") or base_url(request)


def resource(request: Request) -> str:
    """The MCP server's address, which tokens are for"""
    return f"{issuer(request)}/mcp"


def resource_metadata_url(request: Request) -> str:
    return f"{issuer(request)}/.well-known/oauth-protected-resource/mcp"


def _no_store(body: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


def _error(e: oauth.OAuthError) -> JSONResponse:
    return _no_store(e.body(), e.status)


# --- Discovery -----------------------------------------------------------------------------------

@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource(request: Request):
    return {"resource": resource(request), "authorization_servers": [issuer(request)], "scopes_supported": [oauth.SCOPE],
            "bearer_methods_supported": ["header"], "resource_name": "labb"}


@router.get("/.well-known/oauth-authorization-server")
def authorization_server(request: Request):
    base = issuer(request)
    return {"issuer": base, "authorization_endpoint": f"{base}/oauth/authorize", "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register", "revocation_endpoint": f"{base}/oauth/revoke",
            "scopes_supported": [oauth.SCOPE], "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"], "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"], "revocation_endpoint_auth_methods_supported": ["none"]}


# --- Registering, signing in, tokens -------------------------------------------------------------

@router.post("/oauth/register", status_code=201)
async def register(request: Request):
    try:
        metadata = await request.json()
    except ValueError:
        return _error(oauth.OAuthError("invalid_client_metadata", "The registration should be JSON"))
    if not isinstance(metadata, dict):
        return _error(oauth.OAuthError("invalid_client_metadata", "The registration should be a JSON object"))
    try:
        return _no_store(oauth.register(metadata), 201)
    except oauth.OAuthError as e:
        return _error(e)


def _page_error(message: str) -> HTMLResponse:
    """A sign-in that can't go back to its client (unknown client or address): said on the page"""
    return HTMLResponse(f"<!DOCTYPE html><meta charset=utf-8><title>labb</title><p style='font:16px system-ui;"
                        f"margin:3em auto;max-width:32em'>This sign-in can't go on: {escape(message)}</p>", status_code=400)


@router.get("/oauth/authorize")
def authorize(request: Request, client_id: str = "", redirect_uri: str = "", response_type: str = "",
              code_challenge: str = "", code_challenge_method: str = "", state: str | None = None,
              scope: str = "", wanted_resource: str = Query("", alias="resource")):
    """Checks the client and where it sends you back, then sends you to labb's page to approve it"""
    found = oauth.client(client_id)
    if found is None:
        return _page_error("the app asking isn't registered here. Remove it in the app and add it again.")
    if not redirect_uri and len(found["redirect_uris"]) == 1:
        redirect_uri = found["redirect_uris"][0]
    if not oauth.redirect_matches(redirect_uri, found["redirect_uris"]):
        return _page_error("it would send you back to an address the app didn't register.")

    def back(error: str, description: str) -> RedirectResponse:
        params = {"error": error, "error_description": description, **({"state": state} if state is not None else {})}
        return RedirectResponse(oauth.with_params(redirect_uri, params), status_code=302)

    if response_type != "code":
        return back("unsupported_response_type", "Only response_type=code")
    if code_challenge_method != "S256" or not 43 <= len(code_challenge) <= 128:
        return back("invalid_request", "PKCE with S256 is needed")
    wanted = {word for word in scope.split() if word != "offline_access"}
    if wanted - {oauth.SCOPE}:
        return back("invalid_scope", f"The only scope is {oauth.SCOPE}")
    if wanted_resource and wanted_resource.rstrip("/") != resource(request):
        return back("invalid_target", f"This server signs in to {resource(request)}")
    request_id = oauth.start(found, redirect_uri, code_challenge, state, resource(request))
    return RedirectResponse(f"{issuer(request)}/?connect={request_id}", status_code=302)


@router.post("/oauth/token")
async def token(request: Request):
    form = dict(parse_qsl((await request.body()).decode("utf-8", "replace"), keep_blank_values=True))
    grant = form.get("grant_type", "")
    client_id = form.get("client_id", "")
    try:
        if oauth.client(client_id) is None:
            raise oauth.OAuthError("invalid_client", "No such client: register again", 401)
        if grant == "authorization_code":
            tokens = oauth.trade_code(form.get("code", ""), client_id, form.get("redirect_uri", ""),
                                      form.get("code_verifier", ""), form.get("resource") or None)
        elif grant == "refresh_token":
            tokens = oauth.refresh(form.get("refresh_token", ""), client_id)
        else:
            raise oauth.OAuthError("unsupported_grant_type", "authorization_code or refresh_token")
    except oauth.OAuthError as e:
        return _error(e)
    return _no_store(tokens)


@router.post("/oauth/revoke")
async def revoke(request: Request):
    form = dict(parse_qsl((await request.body()).decode("utf-8", "replace")))
    if form.get("token"):
        oauth.revoke_token(form["token"])
    return Response(status_code=200)


# --- labb's page: the sign-in waiting for you ----------------------------------------------------

class Answer(BaseModel):
    approve: bool


def in_browser(request: Request, user: dict = Depends(current_user)) -> dict:
    """Approving takes someone logged in to the page: a key can't approve sign-ins"""
    if bearer_key(request) or request.scope.get(MCP_USER):
        raise HTTPException(403, "This takes logging in to labb's page")
    return user


@router.get("/oauth/requests/{request_id}")
def waiting(request_id: str, user: dict = Depends(in_browser)):
    found = oauth.waiting(request_id)
    if found is None:
        raise HTTPException(404, "That sign-in isn't waiting any more: start it again from the app")
    return {**found, "username": user["username"], "role": user["role"]}


@router.post("/oauth/requests/{request_id}")
def answer(request_id: str, body: Answer, user: dict = Depends(in_browser)):
    """Where the page sends the browser next: back to the app, with a code or a no"""
    try:
        return {"redirect": oauth.answer(request_id, user, body.approve)}
    except oauth.OAuthError as e:
        raise HTTPException(e.status, e.description)


@router.get("/oauth/grants")
def grants(user: dict = Depends(in_browser)):
    return oauth.grants(user["id"])


@router.delete("/oauth/grants/{grant_id}", status_code=204)
def revoke_grant(grant_id: str, user: dict = Depends(in_browser)):
    if not oauth.revoke_grant(grant_id, user["id"]):
        raise HTTPException(404, "No such app")
    return Response(status_code=204)
