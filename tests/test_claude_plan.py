"""The anthropic provider on a Claude plan (Pro/Max): its token stands in for an API key, renewed
from Claude Code's sign-in when it runs out, and sent the way Anthropic takes an OAuth token"""

import json
import time

import httpx
import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from labb import llm


def sign_in(path, expires_in=3600.0, refresh="refresh-1"):
    """Claude Code's credentials file, with a token that lasts `expires_in` seconds"""
    path.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "access-1", "refreshToken": refresh,
        "expiresAt": int((time.time() + expires_in) * 1000), "refreshTokenExpiresAt": 0,
        "scopes": ["user:inference"], "subscriptionType": "pro"}}))
    return path


@pytest.fixture
def renewal(monkeypatch):
    """Anthropic's token endpoint, answering with a new token; returns the requests it got"""
    seen = []

    def post(url, json=None, headers=None, timeout=None):
        seen.append({"url": url, "body": json, "headers": headers or {}})
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={
            "access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 28800})

    monkeypatch.setattr(llm.httpx, "post", post)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    return seen


def test_the_token_claude_setup_token_prints_is_used_as_it_is(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-ant-oat01-abc")
    monkeypatch.setattr(llm, "CLAUDE_CREDENTIALS", str(tmp_path / "none.json"))
    assert llm.claude_token() == "sk-ant-oat01-abc"


def test_the_sign_ins_token_is_used_while_it_lasts(monkeypatch, renewal, tmp_path):
    path = sign_in(tmp_path / ".credentials.json")
    monkeypatch.setattr(llm, "CLAUDE_CREDENTIALS", str(path))
    assert llm.claude_token() == "access-1"
    assert renewal == []


def test_a_token_about_to_run_out_is_renewed_and_saved(monkeypatch, renewal, tmp_path):
    path = sign_in(tmp_path / ".credentials.json", expires_in=30)
    monkeypatch.setattr(llm, "CLAUDE_CREDENTIALS", str(path))
    assert llm.claude_token() == "access-2"
    assert renewal[0]["url"] == llm.CLAUDE_TOKEN_URLS[0]
    assert renewal[0]["body"]["grant_type"] == "refresh_token"
    assert renewal[0]["body"]["client_id"] == llm.CLAUDE_CLIENT
    assert renewal[0]["body"]["refresh_token"] == "refresh-1"
    saved = json.loads(path.read_text())["claudeAiOauth"]
    assert saved["accessToken"] == "access-2" and saved["refreshToken"] == "refresh-2"
    # What else Claude Code keeps about the plan stays
    assert saved["subscriptionType"] == "pro" and saved["scopes"] == ["user:inference"]
    # The file is still for its owner only
    assert path.stat().st_mode & 0o077 == 0
    # And the new one is used from then on, without asking again
    assert llm.claude_token() == "access-2" and len(renewal) == 1


def test_the_other_token_endpoint_is_tried_too(monkeypatch, tmp_path):
    path = sign_in(tmp_path / ".credentials.json", expires_in=0)
    monkeypatch.setattr(llm, "CLAUDE_CREDENTIALS", str(path))
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    seen = []

    def post(url, json=None, headers=None, timeout=None):
        seen.append(url)
        request = httpx.Request("POST", url)
        if url == llm.CLAUDE_TOKEN_URLS[0]:
            return httpx.Response(429, request=request)
        return httpx.Response(200, request=request, json={"access_token": "access-2", "expires_in": 60})

    monkeypatch.setattr(llm.httpx, "post", post)
    assert llm.claude_token() == "access-2"
    assert seen == list(llm.CLAUDE_TOKEN_URLS)


def test_a_refused_renewal_says_to_sign_in_again(monkeypatch, tmp_path):
    path = sign_in(tmp_path / ".credentials.json", expires_in=0)
    monkeypatch.setattr(llm, "CLAUDE_CREDENTIALS", str(path))
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)

    def post(url, json=None, headers=None, timeout=None):
        request = httpx.Request("POST", url)
        return httpx.Response(400, request=request, json={"error": "invalid_grant"})

    monkeypatch.setattr(llm.httpx, "post", post)
    with pytest.raises(ValueError, match="claude auth login"):
        llm.claude_token()


def test_no_sign_in_says_what_to_run(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(llm, "CLAUDE_CREDENTIALS", str(tmp_path / ".credentials.json"))
    with pytest.raises(ValueError, match="claude setup-token"):
        llm.claude_token()


def test_the_plan_is_the_anthropic_providers(monkeypatch):
    anthropic = llm.Provider("anthropic", "anthropic", "")
    monkeypatch.setattr(llm, "CLAUDE_AUTH", True)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert llm.uses_claude_plan(anthropic)
    assert not llm.uses_claude_plan(llm.Provider("openai", "openai", ""))
    monkeypatch.setattr(llm, "CLAUDE_AUTH", False)
    assert not llm.uses_claude_plan(anthropic)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-ant-oat01-abc")
    assert llm.uses_claude_plan(anthropic)


def test_every_request_starts_by_saying_it_is_claude_code():
    assert llm.claude_code_messages([HumanMessage("hi")])[0].text == llm.CLAUDE_PROMPT
    mine = SystemMessage("labb's own prompt")
    assert llm.claude_code_messages([mine])[0].text == f"{llm.CLAUDE_PROMPT}\n\nlabb's own prompt"
    # Said once, whatever the request went through
    once = llm.claude_code_messages([mine])
    assert llm.claude_code_messages(once) == once
    blocks = SystemMessage([{"type": "text", "text": "labb's own prompt", "cache_control": {"type": "ephemeral"}}])
    assert llm.claude_code_messages([blocks])[0].content[0] == {"type": "text", "text": llm.CLAUDE_PROMPT}


def test_the_model_takes_the_token_where_a_key_would_go(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(llm, "CLAUDE_CREDENTIALS", str(sign_in(tmp_path / ".credentials.json")))
    model = llm.ClaudePlanChat(model="claude-sonnet-5-5", default_headers=llm.CLAUDE_HEADERS)
    params = model._client_params
    assert params["auth_token"] == "access-1" and "api_key" not in params
    # The betas go in the header: in the body the API refuses them ("Extra inputs are not permitted")
    assert model._client.default_headers["anthropic-beta"] == "oauth-2025-04-20,claude-code-20250219"
    payload = model._get_request_payload(llm.claude_code_messages([HumanMessage("hi")]))
    assert "betas" not in payload and payload["system"].startswith(llm.CLAUDE_PROMPT)
    # The token is read again at each call: the model outlives the one it was made with
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-ant-oat01-new")
    model._renew()
    assert model._client.auth_token == "sk-ant-oat01-new"


def test_a_plan_loads_the_anthropic_provider(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(llm, "CLAUDE_CREDENTIALS", str(sign_in(tmp_path / ".credentials.json")))
    monkeypatch.setattr(llm, "CLAUDE_AUTH", True)
    monkeypatch.setattr(llm, "providers", {**llm.env_providers()})
    monkeypatch.setattr(llm.load, "cache_clear", lambda: None)
    models = llm.load.__wrapped__("anthropic:claude-sonnet-5-5")
    assert isinstance(models.model, llm.ClaudePlanChat) and models.kind == "anthropic"
