"""Pydantic models shared by the kernel, the API, the MCP proxy and workers.

Every model here is part of a contract with something outside the process (the event log on
disk, a CLI, a model). Change them only together with docs/architecture.md section 4.
"""
