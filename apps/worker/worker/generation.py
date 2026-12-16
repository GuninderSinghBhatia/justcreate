"""Model choices for user-requested desktop Markdown jobs."""

from functools import lru_cache
from pathlib import Path
from time import monotonic

from . import chatgpt_plan, llm
from .config import Settings


@lru_cache(maxsize=1)
def _claude_models(api_key: str, period: int) -> tuple[tuple[str, str], ...]:
    import anthropic

    try:
        with anthropic.Anthropic(api_key=api_key, max_retries=0, timeout=3.0) as client:
            page = client.models.list(limit=50)
            return tuple((model.id, model.display_name) for model in page.data)
    except anthropic.APIError:
        return ()


def catalog(settings: Settings, home: Path) -> tuple[dict, list[dict[str, str]]]:
    account = chatgpt_plan.profile(home)
    choices = [
        {"id": f"chatgpt:{m['id']}", "label": f"ChatGPT plan · {m['label']}"}
        for m in account["models"] if account["connected"]
    ]
    if settings.anthropic_api_key:
        choices.extend({"id": f"anthropic:{model}", "label": f"{label} · Claude API"}
                       for model, label in _claude_models(settings.anthropic_api_key, int(monotonic() // 60)))
    return account, choices


def params(settings: Settings, home: Path, choice: object) -> dict:
    if choice is None or choice == "":
        return {}
    account, choices = catalog(settings, home)
    if not isinstance(choice, str) or not any(m["id"] == choice for m in choices):
        raise chatgpt_plan.PlanError("Choose an available model or check your AI connections in Settings.")
    provider, model = choice.split(":", 1)
    return {"spec_provider": provider, "spec_model": model,
            **({"spec_account": account["account"]} if provider == "chatgpt" else {})}


def selected_route(settings: Settings, params: dict) -> llm.Route | None:
    provider = params.get("spec_provider") if settings.local_store else None
    if not provider:
        return None
    if provider == "chatgpt":
        return llm.Route(provider, params["spec_model"], params["spec_account"])
    if provider == "anthropic" and settings.anthropic_api_key:
        return llm.Route(provider, params["spec_model"])
    raise chatgpt_plan.PlanError("Reconnect the selected provider in Settings and queue generation again.")
