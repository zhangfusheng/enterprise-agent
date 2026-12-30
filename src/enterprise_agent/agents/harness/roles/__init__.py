"""Registered worker roles for the Deep Agents harness."""

from enterprise_agent.agents.harness.roles.analysis import ANALYSIS, AnalysisHarnessChatModel
from enterprise_agent.agents.harness.roles.answer import ANSWER, AnswerHarnessChatModel
from enterprise_agent.agents.harness.roles.data_query import DATA_QUERY, DataQueryHarnessChatModel
from enterprise_agent.agents.harness.roles.research import RESEARCH, ResearchHarnessChatModel

__all__ = [
    "ANALYSIS",
    "ANSWER",
    "DATA_QUERY",
    "RESEARCH",
    "AnalysisHarnessChatModel",
    "AnswerHarnessChatModel",
    "DataQueryHarnessChatModel",
    "ResearchHarnessChatModel",
]
