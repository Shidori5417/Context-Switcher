"""Process Manager Agent birim testleri — psutil mock'lu."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from src.agents.process_manager import (
    ProcessManagerAgent,
    _split_cmd,
    _split_cmd_windows,
)
from src.core.event_bus import SwitchEvent


def _make_proc(pid: int, name: str, status: str = "running", mem_mb: float = 100.0) -> MagicMock:
    """Sahte psutil.Process nesnesi üretir."""
    proc = MagicMock()
    proc.pid = pid
    proc.name.return_value = name
    proc.exe.return_value = f"/usr/bin/{name}"
    proc.status.return_value = status
    proc.cpu_percent.return_value = 5.0

    mem_info = MagicMock()
    mem_info.rss = int(mem_mb * 1024 * 1024)
    proc.memory_info.return_value = mem_info

    # oneshot context manager
    proc.oneshot.return_value.__enter__ = MagicMock(return_value=None)
    proc.oneshot.return_value.__exit__ = MagicMock(return_value=False)

    proc.info = {"name": name, "exe": f"/usr/bin/{name}", "status": status}
    return proc


class TestFindProcesses:
    def test_finds_by_name(self):
        agent = ProcessManagerAgent()
        mock_proc = _make_proc(1234, "discord")
        mock_proc.info = {"name": "discord", "exe": "/usr/bin/discord", "status": "running"}

        with patch("psutil.process_iter", return_value=[mock_proc]):
            results = agent.find_processes("discord")

        assert len(results) == 1
        assert results[0].pid == 1234

    def test_case_insensitive(self):
        agent = ProcessManagerAgent()
        mock_proc = _make_proc(1234, "Discord")
        mock_proc.info = {"name": "Discord", "exe": "/usr/bin/Discord", "status": "running"}

        with patch("psutil.process_iter", return_value=[mock_proc]):
            results = agent.find_processes("discord")

        assert len(results) == 1

    def test_not_found(self):
        agent = ProcessManagerAgent()
        with patch("psutil.process_iter", return_value=[]):
            results = agent.find_processes("nonexistent")
        assert results == []


class TestSuspendProcesses:
    def test_suspend_normal_process(self):
        agent = ProcessManagerAgent()
        mock_discord = _make_proc(5000, "discord")

        with patch.object(agent, "find_processes", return_value=[mock_discord]):
            pids, report = agent.suspend_processes(["discord"], dry_run=False)

        mock_discord.suspend.assert_called_once()
        assert 5000 in pids
        assert len(report.suspended) == 1
        assert report.saved_memory_mb > 0

    def test_dry_run_does_not_suspend(self):
        agent = ProcessManagerAgent()
        mock_discord = _make_proc(5000, "discord")

        with patch.object(agent, "find_processes", return_value=[mock_discord]):
            pids, report = agent.suspend_processes(["discord"], dry_run=True)

        mock_discord.suspend.assert_not_called()
        assert 5000 in pids

    def test_protected_process_skipped(self):
        agent = ProcessManagerAgent()
        mock_sys = _make_proc(1, "systemd")

        with patch.object(agent, "find_processes", return_value=[mock_sys]):
            pids, report = agent.suspend_processes(["systemd"])

        mock_sys.suspend.assert_not_called()
        assert pids == []
        assert len(report.skipped) == 1

    def test_extra_protected_skipped(self):
        agent = ProcessManagerAgent(extra_protected=["myapp"])
        mock_app = _make_proc(9999, "myapp")

        with patch.object(agent, "find_processes", return_value=[mock_app]):
            pids, report = agent.suspend_processes(["myapp"])

        mock_app.suspend.assert_not_called()

    def test_process_not_found_is_skipped(self):
        agent = ProcessManagerAgent()
        with patch.object(agent, "find_processes", return_value=[]):
            pids, report = agent.suspend_processes(["ghost_app"])
        assert pids == []
        assert len(report.skipped) == 1

    def test_resource_report_memory(self):
        agent = ProcessManagerAgent()
        mock_proc = _make_proc(2000, "steam", mem_mb=512.0)
        with patch.object(agent, "find_processes", return_value=[mock_proc]):
            _, report = agent.suspend_processes(["steam"])
        assert report.saved_memory_mb == pytest.approx(512.0, abs=1.0)

    def test_duplicate_names_matching_same_process_suspended_once(self):
        """["chrome", "chrome.exe"] aynı PID'e eşleşir; süreç yalnızca bir kez dondurulmalı."""
        agent = ProcessManagerAgent()
        chrome = _make_proc(7000, "chrome")

        with patch.object(agent, "find_processes", return_value=[chrome]):
            pids, report = agent.suspend_processes(["chrome", "chrome.exe"], dry_run=False)

        chrome.suspend.assert_called_once()
        assert pids == [7000]
        assert len(report.suspended) == 1
        assert [e["pid"] for e in agent._last_suspended_procs] == [7000]


class TestResumeProcesses:
    def test_resume_suspended(self):
        agent = ProcessManagerAgent()
        mock_proc = MagicMock()
        mock_proc.name.return_value = "discord"

        with patch("psutil.Process", return_value=mock_proc):
            report = agent.resume_processes([5000])

        mock_proc.resume.assert_called_once()
        assert len(report.resumed) == 1

    def test_resume_dry_run(self):
        agent = ProcessManagerAgent()
        mock_proc = MagicMock()
        mock_proc.name.return_value = "discord"

        with patch("psutil.Process", return_value=mock_proc):
            report = agent.resume_processes([5000], dry_run=True)

        mock_proc.resume.assert_not_called()
        assert len(report.resumed) == 1


class TestStartProcesses:
    def test_start_success(self):
        agent = ProcessManagerAgent()
        with patch("subprocess.Popen") as mock_popen:
            report = agent.start_processes(["vscode"])
        mock_popen.assert_called_once()
        assert len(report.started) == 1

    def test_start_dry_run(self):
        agent = ProcessManagerAgent()
        with patch("subprocess.Popen") as mock_popen:
            report = agent.start_processes(["vscode"], dry_run=True)
        mock_popen.assert_not_called()
        assert len(report.started) == 1

    def test_start_not_found(self):
        agent = ProcessManagerAgent()
        with patch("subprocess.Popen", side_effect=FileNotFoundError):
            report = agent.start_processes(["nonexistent_app"])
        assert len(report.errors) == 1

    def test_windows_missing_spaced_path_is_error_not_started(self):
        """Boşluklu ve var olmayan yol, shell fallback'i ile sahte "started" dönmemeli."""
        agent = ProcessManagerAgent()
        cmd = '"C:\\Program Files\\Yok Boyle Bir\\app.exe" --arg'
        with (
            patch("src.agents.process_manager._is_windows", return_value=True),
            patch("subprocess.Popen", side_effect=FileNotFoundError) as mock_popen,
        ):
            report = agent.start_processes([cmd])
        assert len(report.started) == 0
        assert len(report.errors) == 1
        mock_popen.assert_called_once()  # shell=True ile yeniden denenmemeli
        assert mock_popen.call_args.args[0] == [
            "C:\\Program Files\\Yok Boyle Bir\\app.exe",
            "--arg",
        ]

    def test_windows_unknown_command_does_not_fall_back_to_shell(self):
        agent = ProcessManagerAgent()
        with (
            patch("src.agents.process_manager._is_windows", return_value=True),
            patch("src.agents.process_manager.shutil.which", return_value=None),
            patch("subprocess.Popen", side_effect=FileNotFoundError) as mock_popen,
        ):
            report = agent.start_processes(["olmayan_komut"])
        assert len(report.errors) == 1
        mock_popen.assert_called_once()

    def test_windows_cmd_wrapper_still_falls_back_to_shell(self):
        """'code' gibi PATH'te .cmd olarak çözülen komutlar için shell fallback korunur."""
        agent = ProcessManagerAgent()
        popen = MagicMock(side_effect=[FileNotFoundError, MagicMock()])
        with (
            patch("src.agents.process_manager._is_windows", return_value=True),
            patch("src.agents.process_manager.shutil.which", return_value="C:\\bin\\code.cmd"),
            patch("subprocess.Popen", popen),
        ):
            report = agent.start_processes(["code --wait"])
        assert len(report.started) == 1
        assert popen.call_count == 2
        assert popen.call_args.kwargs.get("shell") is True


class TestSplitCmd:
    @pytest.mark.skipif(os.name == "nt", reason="POSIX shlex kuralları")
    def test_quoted_path_with_spaces_stays_one_argument(self):
        cmd = '"/Applications/Visual Studio Code.app/Contents/MacOS/Electron" --new-window'
        assert _split_cmd(cmd) == [
            "/Applications/Visual Studio Code.app/Contents/MacOS/Electron",
            "--new-window",
        ]

    @pytest.mark.skipif(os.name == "nt", reason="POSIX shlex kuralları")
    def test_plain_command(self):
        assert _split_cmd("code --wait") == ["code", "--wait"]

    # Saf Windows ayrıştırıcısı her platformda test edilebilir
    def test_windows_quoted_path_with_spaces_stays_one_argument(self):
        cmd = '"C:\\Program Files\\Microsoft VS Code\\Code.exe" --new-window'
        assert _split_cmd_windows(cmd) == [
            "C:\\Program Files\\Microsoft VS Code\\Code.exe",
            "--new-window",
        ]

    def test_windows_backslashes_are_preserved(self):
        assert _split_cmd_windows(r"C:\tools\app.exe -x") == [r"C:\tools\app.exe", "-x"]

    def test_windows_plain_command(self):
        assert _split_cmd_windows("code --wait") == ["code", "--wait"]


class TestExecute:
    def test_execute_full_event(self):
        agent = ProcessManagerAgent()
        config = {
            "name": "Dev",
            "processes": {"suspend": ["discord"], "start": ["vscode"]},
        }
        event = SwitchEvent(mode_name="dev", config=config)

        with (
            patch.object(agent, "suspend_processes") as mock_suspend,
            patch.object(agent, "start_processes") as mock_start,
        ):
            from src.agents.process_manager import ResourceReport

            mock_suspend.return_value = ([5000], ResourceReport())
            mock_start.return_value = ResourceReport()

            report = agent.execute(event)

        mock_suspend.assert_called_once_with(["discord"], dry_run=False)
        mock_start.assert_called_once_with(["vscode"], dry_run=False)
        assert report.success

    def test_execute_dry_run(self):
        agent = ProcessManagerAgent()
        config = {"name": "Dev", "processes": {"suspend": ["discord"]}}
        event = SwitchEvent(mode_name="dev", config=config, dry_run=True)

        with patch.object(agent, "suspend_processes") as mock_suspend:
            from src.agents.process_manager import ResourceReport

            mock_suspend.return_value = ([], ResourceReport())
            agent.execute(event)

        _, kwargs = mock_suspend.call_args
        assert kwargs.get("dry_run") is True
