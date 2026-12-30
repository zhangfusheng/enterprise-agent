"""Data-query worker harness role."""

from enterprise_agent.agents.harness.chat import RoleHarnessChatModel
from enterprise_agent.agents.harness.spec import application_tools_role

_PROMPT = (
    "你是 data_query Worker。按玩家 ID 或昵称查询档案时调用 lookup_player。"
    "semantic_query 查询目录指标。explore_facts 查询支付、退款、登录、玩家的允许聚合。"
    "diagnose 对比指标和上一等长窗口并按维度拆解。候选里不能写 SQL、指标公式、租户、时区或货币。"
    "数字只来自工具返回的结果。工具没有返回数字时，不要自己写出任何指标值。"
    "最后用简短文字结束。"
)


class DataQueryHarnessChatModel(RoleHarnessChatModel):
    """LangChain model whose provider key selects the data_query harness profile."""

    model_name: str = "data_query"


DATA_QUERY = application_tools_role("data_query", _PROMPT, DataQueryHarnessChatModel)
