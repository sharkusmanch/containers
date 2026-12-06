"""Regression tests run against the patched, pinned daemon in the image build."""
import json

import pytest

from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.openai_bridge import OpenAIBridgeResult
from test_gateway_codex import pool_env


def test_scheduler_keeps_subagents_on_chatgpt_and_refuses_quota(pool_env, monkeypatch):
    api = Profile(id="a", name="Console", kind="api", priority=1, automatic=True,
                  forced_for_subagents=True)
    plan = Profile(id="c", name="Plan", kind="codex", auth_mode="siwc", priority=2, automatic=True)
    key = Profile(id="key", name="Platform", kind="codex", auth_mode="api_key", automatic=True)
    save_pool(Pool(profiles=[api, plan, key]))
    attempts = []

    def refuse(profile, credential, body, **kwargs):
        attempts.append(profile.id)
        return OpenAIBridgeResult(status=429, headers={}, body_chunks=iter([b'{"type":"error"}']))

    monkeypatch.setattr("claude_unlimited.openai_bridge.run", refuse)
    gateway = Gateway(transport=lambda request: pytest.fail("Unexpected Anthropic call"))
    gateway._current_profile_id = api.id
    for headers in ({}, {"x-claude-code-agent-id": "subagent"}):
        result = gateway.handle("POST", "/v1/messages", headers, b'{"stream":true}', chatgpt_only=True)
        assert (result.status, result.profile_id) == (429, plan.id)
        assert json.loads(b"".join(result.body_chunks))["type"] == "error"
    assert attempts == [plan.id, plan.id]
    assert gateway._current_profile_id == api.id


@pytest.mark.parametrize("enabled", [[], [False], [True, True]])
def test_scheduler_requires_one_enabled_plan(pool_env, enabled):
    profiles = [Profile(id="a", name="Console", kind="api", automatic=True)]
    profiles += [Profile(id=f"plan-{i}", name="Plan", kind="codex", auth_mode="siwc", enabled=value)
                 for i, value in enumerate(enabled)]
    save_pool(Pool(profiles=profiles))
    gateway = Gateway(transport=lambda request: pytest.fail("Unexpected Anthropic call"))
    result = gateway.handle("POST", "/v1/messages/count_tokens", {}, b"{}", chatgpt_only=True)
    assert (result.status, result.error) == (503, "chatgpt_plan_unavailable")
