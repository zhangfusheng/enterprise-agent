"""Parser selection for the seed evaluation command."""

from collections.abc import Iterator
from contextlib import contextmanager

from enterprise_agent.orchestration.routing.parser import GoalParser
from enterprise_agent.orchestration.routing.results import ResultRequestParser


@contextmanager
def open_parser(mode: str = "rules") -> Iterator[ResultRequestParser]:
    if mode == "rules":
        yield GoalParser()
        return
    if mode != "llm":
        raise ValueError(f"unknown parser mode: {mode}")

    from dotenv import load_dotenv

    from enterprise_agent.bootstrap.container import _default_config_root, _load_policy
    from enterprise_agent.models.catalog import ModelCatalog
    from enterprise_agent.models.loader import load_model_config
    from enterprise_agent.models.registry import ModelRegistry
    from enterprise_agent.models.validation import validate_profile_cards
    from enterprise_agent.orchestration.routing.llm_parser import LLMGoalParser, StructuredGoalModel

    root = _default_config_root()
    load_dotenv(root.parent / ".env", override=False)
    config = load_model_config(root / "models.yaml")
    catalog = ModelCatalog(root / "model")
    validate_profile_cards(config, catalog)
    models = ModelRegistry(config, catalog)
    profile = models.profile_for_role("router")
    if any(p.name == profile.provider and p.protocol == "fake" for p in config.providers):
        raise RuntimeError("router 绑定了离线模型，请在 configs/models.yaml 配置在线模型。")

    policy, _ = _load_policy(root / "agents.yaml")
    capabilities = {
        name for role in policy.roles() for name in policy.get_role_policy(role).capabilities
    }
    yield LLMGoalParser(
        StructuredGoalModel(models.chat_model_for_role("router"), prices=profile.parameters),
        capabilities,
        model_version=profile.model_name,
    )
