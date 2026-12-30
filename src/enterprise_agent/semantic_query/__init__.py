"""Semantic query contract: catalog, candidate schema, and unimplemented execution."""

from enterprise_agent.semantic_query.catalog import CATALOG_VERSION, METRICS
from enterprise_agent.semantic_query.engine import run_query
from enterprise_agent.semantic_query.schemas import QueryIntentCandidate, QueryResult, TrustedQuery

__all__ = [
    "CATALOG_VERSION",
    "METRICS",
    "QueryIntentCandidate",
    "QueryResult",
    "TrustedQuery",
    "run_query",
]
