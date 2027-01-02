"""Regression tests for the workspace grep tool and both backends."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from xiaomei_brain.tools.builtin import _grep, file_ops
from xiaomei_brain.tools.execution_context import bind_tool_execution


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "测试 空间"
    root.mkdir()
    with bind_tool_execution(
        tool_call_id="grep-1", tool_name="grep", arguments={}, artifact_callback=None,
        workspace_root=str(root), working_directory=str(root), output_root=str(root),
    ):
        yield root


@pytest.fixture(params=["rg", "python"])
def backend(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(_grep, "_rg_executable", lambda: None)
    else:
        if not _grep._rg_executable():
            pytest.skip("ripgrep not installed")
        run = _grep._run

        def require_rg(args, *rest):
            assert args[0] != sys.executable, "unexpected fallback"
            return run(args, *rest)

        monkeypatch.setattr(_grep, "_run", require_rg)


def test_grep_modes(workspace, backend):
    sub = workspace / "笔记"
    sub.mkdir()
    (sub / "文件.py").write_bytes("前文\r\n目标A\r\n目标a\r\n后文".encode())
    (sub / "ignore.txt").write_bytes(b"test")
    (sub / "elsewhere.md").write_bytes("目标a".encode())
    args = dict(pattern="目标a", case_insensitive=True, glob="*.{py,txt}")
    result = file_ops.grep(**args, context=1)
    name = "笔记/文件.py"
    assert result["matches"] == [
        dict(path=name, line=2, content="目标A", before=["前文"], after=["目标a"]),
        dict(path=name, line=3, content="目标a", before=["目标A"], after=["后文"]),
    ]
    assert file_ops.grep(**args, output_mode="count")["counts"] == {name: 2}
    assert file_ops.grep(**args, output_mode="files_with_matches")["files"] == [name]
    assert file_ops.grep(**args, limit=1)["truncated"]
    assert file_ops.grep("无结果")["total_matches"] == 0
    assert file_ops.grep("目标a", path=name)["matches"][0]["line"] == 3


def test_excludes_nested_dependencies_unless_explicit(workspace, backend):
    for directory in (".venv", "job/.venv", "job/node_modules", ".git", ".cache", "__pycache__", "work"):
        folder = workspace / directory
        folder.mkdir(parents=True)
        (folder / "file.py").write_bytes(b"target")
    (workspace / "large.py").write_bytes(b"target" + b" " * _grep.MAX_FILE_BYTES)
    (workspace / "bin.py").write_bytes(b"target\x00")
    assert file_ops.grep("target", output_mode="files_with_matches")["files"] == ["work/file.py"]
    assert file_ops.grep("target", path=".venv")["matches"][0]["path"] == ".venv/file.py"
    nested = file_ops.grep("target", glob="job/.venv/**/*.py")
    assert nested["matches"][0]["path"] == "job/.venv/file.py"
    assert "error" in file_ops.grep("target", glob="../*")
    assert "error" in file_ops.grep("target", path="..")


def test_unsupported_rg_regex_keeps_python_semantics(workspace):
    (workspace / "test.txt").write_bytes(b"foobar\nbar")
    result = file_ops.grep(r"(?<=foo)bar")
    assert [match["line"] for match in result["matches"]] == [1]


def test_bundled_executable_is_preferred(workspace, monkeypatch):
    name = "rg.exe" if sys.platform == "win32" else "rg"
    bundled = workspace / "ripgrep" / name
    bundled.parent.mkdir()
    bundled.touch()
    monkeypatch.setattr(sys, "executable", str(workspace / "python" / "python.exe"))
    assert Path(_grep._rg_executable()) == bundled


@pytest.mark.parametrize("stop", ["cancelled", "timed out"])
def test_search_interrupts_running_process(workspace, monkeypatch, stop):
    (workspace / "one.txt").write_bytes(b"x")
    processes = []
    popen = subprocess.Popen

    def slow_matcher(*args, **kwargs):
        proc = popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(8)"], **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(_grep.subprocess, "Popen", slow_matcher)
    if stop == "timed out":
        monkeypatch.setattr(_grep, "TIMEOUT_SECONDS", 0.2)
    with bind_tool_execution(
        tool_call_id="stop", tool_name="grep", arguments={}, artifact_callback=None,
        workspace_root=str(workspace), working_directory=str(workspace),
        cancel_check=lambda: stop == "cancelled" and bool(processes),
    ):
        result = file_ops.grep("x")
    assert stop in result["error"]
    assert len(processes) == 1
    assert processes[0].poll() is not None
