"""Egress-aware dispatch across real wire + real MCP boundaries.

The model endpoints are real uvicorn servers (scripted OpenAI/Ollama wire)
and the MCP tools come from real stdio / streamable-HTTP subprocess servers.
This exercises the full ingress filter and return boundary together:
sensitive agents must not receive network tools, and their results must be
redacted/withheld before the root sees them.
"""

from __future__ import annotations

import sys

import pytest
import yaml

from .conftest import cc, ollama_part

SECRET = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
EMAIL = "jane.doe@example.com"
PATH = "/home/alice/.ssh/id_rsa"


def _tool_names(body: dict) -> set[str]:
    return {
        entry.get("function", {}).get("name", "")
        for entry in body.get("tools", [])
        if isinstance(entry, dict)
    }


@pytest.mark.integration
async def test_dispatch_egress_filters_tools_and_sanitizes_results(
    tmp_path,
    mock_openai,
    mock_ollama,
    mcp_manager_factory,
    mcp_stdio_script,
    mcp_http_script,
    auto_allow,
):
    from oli_bot.agent import AgentPool, run_agent_dispatch
    from oli_bot.config import AppConfig
    from oli_bot.models import SubAgentRun
    from oli_bot.sessions import Session
    from oli_bot.tools.manager import BuiltinToolManager

    agents_yaml = tmp_path / "agents.yaml"
    config = AppConfig(_env_file=None, agents_yaml=str(agents_yaml))
    agents_yaml.write_text(
        yaml.safe_dump(
            {
                "agent-pools": [
                    {
                        "name": "default",
                        "agents": [
                            {
                                "name": "public",
                                "model": "public-model",
                                "backend": {
                                    "type": "openai",
                                    "base_url": f"{mock_openai.base_url}/v1",
                                    "api_key": "test-key",
                                },
                            },
                            {
                                "name": "redacted",
                                "model": "redacted-model",
                                "data_sensitivity": "confidential",
                                "backend": {
                                    "type": "ollama",
                                    "base_url": mock_ollama.base_url,
                                },
                            },
                            {
                                "name": "vault",
                                "model": "vault-model",
                                "data_sensitivity": "restricted",
                                "egress": "local-only",
                                "backend": {
                                    "type": "ollama",
                                    "base_url": mock_ollama.base_url,
                                },
                            },
                        ],
                    }
                ]
            }
        )
    )

    m = mcp_manager_factory(offline_mode=False)
    m._builtin_tools = BuiltinToolManager(
        session=Session(workspace=tmp_path), config=config
    )
    m.add_server("local", command=sys.executable, args=[str(mcp_stdio_script)])
    m.add_server("httpsrv", transport="http", url=mcp_http_script["url"])

    tools = await m.get_available_tools()
    names = {t["name"] for t in tools}
    assert {"builtin__websearch", "builtin__read_file"} <= names
    assert "local__add" in names
    assert "httpsrv__ping" in names

    pool = AgentPool(m, config=config)
    assert pool.list_agents("default") == ["public", "redacted", "vault"]
    assert pool.select_agent("default", "public").egress.is_unrestricted
    assert (
        pool.select_agent("default", "redacted").egress.policy.value
        == "redact-on-return"
    )
    assert pool.select_agent("default", "vault").egress.policy.value == "local-only"

    mock_openai.script(
        (
            "stream",
            [
                cc(content=f"public {SECRET} {EMAIL} {PATH}"),
                cc(finish="stop", usage={"prompt_tokens": 4, "completion_tokens": 4}),
            ],
        )
    )
    mock_ollama.handler = lambda _body: (
        "ollama",
        [
            ollama_part(
                content=f"local {SECRET} {EMAIL} {PATH}",
                done=True,
                counts={"prompt_eval_count": 4, "eval_count": 4},
            )
        ],
    )

    runs = [
        SubAgentRun(task_id=f"run-{i + 1}", agent_name=name, task="inspect")
        for i, name in enumerate(("public", "redacted", "vault"))
    ]
    aggregated = await run_agent_dispatch(
        pool=pool,
        runs=runs,
        tools=tools,
        confirm_callback=auto_allow,
    )

    public_block, redacted_block, vault_block = aggregated.split("\n\n")
    assert "## public" in public_block
    assert SECRET in public_block and EMAIL in public_block and PATH in public_block

    assert "## redacted" in redacted_block
    assert SECRET not in redacted_block
    assert EMAIL not in redacted_block
    assert PATH not in redacted_block
    assert "[egress:redact-on-return" in redacted_block

    assert "## vault" in vault_block
    assert SECRET not in vault_block
    assert EMAIL not in vault_block
    assert PATH not in vault_block
    assert "egress:local-only" in vault_block
    assert "withheld=true" in vault_block

    # Ingress boundary: the sensitive agents' real wire requests must not
    # carry network built-ins or remote HTTP MCP tools, while the local stdio
    # MCP tool remains available.
    assert mock_openai.calls, "public agent never reached the wire"
    public_tools = _tool_names(mock_openai.calls[0])
    assert {"builtin__websearch", "builtin__fetch"} <= public_tools
    assert "httpsrv__ping" in public_tools
    assert "local__add" in public_tools

    assert len(mock_ollama.calls) == 2
    for body in mock_ollama.calls:
        sensitive_tools = _tool_names(body)
        assert "builtin__websearch" not in sensitive_tools
        assert "builtin__fetch" not in sensitive_tools
        assert "httpsrv__ping" not in sensitive_tools
        assert "builtin__read_file" in sensitive_tools
        assert "local__add" in sensitive_tools

    # No raw sensitive content is ever handed back to the dispatching root.
    assert runs[0].full_text and SECRET in runs[0].full_text
    assert SECRET not in runs[1].full_text
    assert SECRET not in runs[2].full_text
