"""Agents are submit-only principals: their own key, a namespaced handle, a callback secret."""

import pytest

from backend.harness import FixMemory
from backend.harness.collab import Workspace


def test_agent_gets_a_namespaced_handle_token_and_callback_secret():
    ws = Workspace(FixMemory())
    agent, token = ws.create_agent("Bits", namespaces=["shop"])
    assert agent.handle == "agent:bits" and agent.kind == "agent" and agent.namespaces == ["shop"]
    assert ws.user_for_token(token).kind == "agent"
    assert len(ws.agent_secret("agent:bits")) >= 32


def test_people_stay_people():
    ws = Workspace(FixMemory())
    ws.add_user("alice")
    assert ws.user("alice").kind == "person"


def test_agent_names_are_unique_and_validated():
    ws = Workspace(FixMemory())
    ws.create_agent("bits")
    with pytest.raises(ValueError, match="already exists"):
        ws.create_agent("bits")
    with pytest.raises(ValueError):
        ws.create_agent("not a name!")
