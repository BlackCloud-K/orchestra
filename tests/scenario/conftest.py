"""Scenario fixtures: re-export the kernel harness so every scenario can request it."""

from scenario_support import harness

__all__ = ["harness"]
