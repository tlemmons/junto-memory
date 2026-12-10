"""Every MCP tool arg that defaults to None must accept an explicit null.

backlog_4f8123e53937 (grok-compat run 1): `version: str = None` advertised
{"type": "string", "default": null}, and pydantic rejected a client that sent
version=null. Typing such args Optional[...] puts null in the schema.
"""

from shared_memory.app import create_app


def test_none_default_args_accept_null():
    tools = create_app()._tool_manager.list_tools()
    bad = []
    for tool in tools:
        for name, prop in tool.parameters.get("properties", {}).items():
            if "default" not in prop or prop["default"] is not None:
                continue
            types = [prop.get("type")] + [b.get("type") for b in prop.get("anyOf", [])]
            if "type" not in prop and "anyOf" not in prop:
                continue  # untyped (object/Any): accepts null already
            if "null" not in types:
                bad.append(f"{tool.name}.{name}")
    assert not bad, f"None-default args whose schema rejects null: {bad}"


def test_explicit_null_validates():
    tool = create_app()._tool_manager.get_tool("memory_get_spec")
    args = tool.fn_metadata.arg_model.model_validate(
        {"session_id": "s", "name": "n", "project": None, "version": None})
    assert args.version is None and args.project is None
