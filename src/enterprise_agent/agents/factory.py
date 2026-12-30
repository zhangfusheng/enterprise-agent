from enterprise_agent.agents.analysis.definition import AnalysisAgent
from enterprise_agent.agents.answer.definition import AnswerAgent
from enterprise_agent.agents.data_query.definition import DataQueryAgent
from enterprise_agent.agents.delegation.service import DelegationService
from enterprise_agent.agents.research.definition import ResearchAgent


class AgentFactory:
    def __init__(
        self,
        answer: AnswerAgent,
        research: ResearchAgent,
        analysis: AnalysisAgent,
        delegation: DelegationService,
        data_query: DataQueryAgent,
    ):
        self.answer = answer
        self.research = research
        self.analysis = analysis
        self.delegation = delegation
        self.data_query = data_query

    def get(self, role: str):
        if role == "answer":
            return self.answer
        if role == "research":
            return self.research
        if role == "analysis":
            return self.analysis
        if role == "data_query":
            return self.data_query
        raise KeyError(f"unknown worker role {role}")

