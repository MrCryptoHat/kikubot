"""Tests for main() CLI dispatch — unknown args must never start the bot.

Before this routing existed, `kikubot --help` on a configured machine started
a SECOND polling instance that fought the running bot over getUpdates
(Telegram 409s). Anything that is not `hook`, help or version must exit
without touching config/bot imports.
"""

import logging
import shutil
import sys

import pytest

from kikubot import __version__
from kikubot.main import main


class TestCliDispatch:
    def test_help_prints_usage(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["kikubot", "--help"])
        main()
        out = capsys.readouterr().out
        assert "Usage:" in out
        assert "kikubot hook" in out

    def test_short_help(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["kikubot", "-h"])
        main()
        assert "Usage:" in capsys.readouterr().out

    def test_version(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["kikubot", "--version"])
        main()
        assert capsys.readouterr().out.strip() == f"kikubot {__version__}"

    def test_unknown_command_exits_2_without_starting_bot(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["kikubot", "start"])
        with pytest.raises(SystemExit) as excinfo:
            main()
        assert excinfo.value.code == 2
        err = capsys.readouterr().err
        assert "Unknown command: start" in err
        assert "Usage:" in err


def test_a_start_without_a_network_keeps_trying(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """One failed connection at startup ended the process, and nothing
    starts it again (launchd runs it once, at login)."""
    from unittest.mock import MagicMock

    from kikubot import bot, hook, utils
    from kikubot.tmux_manager import tmux_manager

    application = MagicMock()
    monkeypatch.setattr(sys, "argv", ["kikubot"])
    monkeypatch.setattr(utils, "kikubot_dir", lambda: tmp_path)
    monkeypatch.setattr(hook, "hook_installed_in_settings", lambda: True)
    monkeypatch.setattr(tmux_manager, "ensure_session", lambda: "$0")
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(bot, "create_bot", lambda: application)
    root = logging.getLogger()
    handlers = list(root.handlers)
    try:
        main()
    finally:
        for handler in set(root.handlers) - set(handlers):
            root.removeHandler(handler)
            handler.close()
    assert application.run_polling.call_args.kwargs["bootstrap_retries"] == -1
