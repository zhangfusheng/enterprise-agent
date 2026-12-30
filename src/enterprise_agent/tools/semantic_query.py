"""Registered name for the semantic query tool.

The model-facing tool is bound inside the data_query worker, where tenant,
actor, and authorized games are already known. A direct call has no server
scope and must not run a query.
"""

from typing import Any


def semantic_query(**candidate: Any) -> dict[str, Any]:
    del candidate
    raise PermissionError("semantic_query requires the data_query worker")


def explore_facts(**candidate: Any) -> dict[str, Any]:
    del candidate
    raise PermissionError("explore_facts requires the data_query worker")


def diagnose(**candidate: Any) -> dict[str, Any]:
    del candidate
    raise PermissionError("diagnose requires the data_query worker")


def lookup_player(**candidate: Any) -> dict[str, Any]:
    del candidate
    raise PermissionError("lookup_player requires the data_query worker")
