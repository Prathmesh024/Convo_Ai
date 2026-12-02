from app.core.ids import new_id
from app.middleware.audit_middleware import describe


def test_audit_action_names() -> None:
    agent_id, tool_id = new_id(), new_id()
    assert describe("POST", "/agents") == ("agent.create", "agent", None)
    assert describe("PUT", f"/agents/{agent_id}") == ("agent.update", "agent", agent_id)
    assert describe("POST", f"/campaigns/{agent_id}/start") == ("campaign.start", "campaign", agent_id)
    assert describe("DELETE", f"/agents/{agent_id}/tools/{tool_id}") == ("agent.tools.delete", "agent", agent_id)
