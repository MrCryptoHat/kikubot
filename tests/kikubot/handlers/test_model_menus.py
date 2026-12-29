"""The status poll loop's ask for each agent CLI's model menu."""

from unittest.mock import AsyncMock

from kikubot import agent_status
from kikubot.handlers import status_polling
from kikubot.runtimes import RUNTIMES, ModelOption


async def test_one_failing_cli_does_not_cost_the_others(monkeypatch) -> None:
    menu = (ModelOption("opus", "Opus 5.6", "claude-opus-5-6"),)
    monkeypatch.setattr(agent_status, "_models", {})
    for rt in RUNTIMES.values():
        monkeypatch.setattr(rt, "list_models", AsyncMock(side_effect=RuntimeError))
    last = list(RUNTIMES.values())[-1]
    monkeypatch.setattr(last, "list_models", AsyncMock(return_value=menu))
    await status_polling._refresh_model_menus()
    assert agent_status._models == {last.name: menu}
