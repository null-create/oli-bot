# Prompt

We are getting the following test errors:

```
================================================================ short test summary info =================================================================
ERROR tests/integration/test_egress_wire.py::test_dispatch_egress_filters_tools_and_sanitizes_results - NameError: name '_MCPShutdownErrors' is not defined
ERROR tests/integration/test_mcp_end_to_end.py::test_stdio_tool_discovery - NameError: name '_MCPShutdownErrors' is not defined
ERROR tests/integration/test_mcp_end_to_end.py::test_stdio_tool_invocation - NameError: name '_MCPShutdownErrors' is not defined
ERROR tests/integration/test_mcp_end_to_end.py::test_stdio_structured_content_surfaces - NameError: name '_MCPShutdownErrors' is not defined
ERROR tests/integration/test_mcp_end_to_end.py::test_stdio_tool_error_surfaces_as_error - NameError: name '_MCPShutdownErrors' is not defined
ERROR tests/integration/test_mcp_end_to_end.py::test_agent_calls_real_mcp_tool_over_wire - NameError: name '_MCPShutdownErrors' is not defined
ERROR tests/integration/test_mcp_end_to_end.py::test_http_mcp_server_end_to_end - NameError: name '_MCPShutdownErrors' is not defined
ERROR tests/integration/test_mcp_end_to_end.py::test_http_mcp_blocked_by_offline_mode - RuntimeError: MCP HTTP server never came up
======================================================== 879 passed, 8 errors in 92.02s (0:01:32) ========================================================
make: *** [Makefile:26: test-all] Error 1
```

Please resolve
