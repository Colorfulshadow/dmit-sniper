"""Shutdown must allow profile writers to finish even if the browser parent has exited."""

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from backend.infra.browser import nodriver_engine


@pytest.mark.parametrize("helper_exits", [True, False])
async def test_profile_writer_gets_grace_before_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, helper_exits: bool
) -> None:
    engine = nodriver_engine.NodriverBrowserEngine(user_data_dir=tmp_path)
    browser = Mock(send=AsyncMock(), aclose=AsyncMock())
    browser._process.returncode = 0
    engine._browser = browser
    engine._browser_pid = 321
    helper = Mock(pid=322)
    parent = Mock()
    parent.children.return_value = [helper]
    monkeypatch.setattr(nodriver_engine.psutil, "pid_exists", lambda _: True)
    monkeypatch.setattr(nodriver_engine.psutil, "Process", lambda _: parent)

    observed_before_terminate = []

    def wait_procs(processes, timeout):
        assert timeout > 0
        if helper in processes and not helper.terminate.called:
            observed_before_terminate.append(helper)
            if not helper_exits:
                return [], [helper]
        return processes, []

    monkeypatch.setattr(nodriver_engine.psutil, "wait_procs", wait_procs)
    await engine.stop()
    assert observed_before_terminate == [helper]
    if helper_exits:
        helper.terminate.assert_not_called()
    else:
        helper.terminate.assert_called_once_with()
    helper.kill.assert_not_called()
