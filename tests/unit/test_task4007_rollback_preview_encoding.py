"""事务#4007：回滚diff预览对非UTF-8字节（GBK文件名/内容）的健壮性

根因：tool_backup.py 全部 subprocess 调用 text=True 且无 errors 参数（strict utf-8），
工作区含 GBK 编码文件名（如 "\\xbf\\xcb\\xd2\\xd4"）时 git diff --name-status 输出
含非UTF-8字节 → UnicodeDecodeError → 整个 preview_rollback_diff 被 except 吞掉 →
回滚窗口"预览异常"，工作目录文件变更列表永远缺失。

修复：所有 subprocess 文本解码统一 errors="replace"（与 nest/cli.py _SUBPROC_RUN_KW 规范一致）。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from peng.service.tool_backup import ToolBackupManager  # noqa: E402


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo_with_gbk_filename(tmp_path):
    """git仓库：工作区含 GBK 编码文件名的未跟踪文件（0xbf 开头，非UTF-8）"""
    repo = tmp_path / "proj"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git("config", "user.email", "t@t", cwd=repo)
    _git("config", "user.name", "t", cwd=repo)
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "init", cwd=repo)
    backup_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
    ).stdout.strip()
    # GBK 文件名（0xbf 开头，非UTF-8）：必须经 os.fsdecode(surrogateescape) 落盘为原始字节
    gbk_name = b"\xbf\xcb\xd2\xd4"
    (repo / os.fsdecode(gbk_name)).write_bytes(b"")
    return repo, backup_commit


def test_preview_survives_gbk_filename(repo_with_gbk_filename):
    repo, backup_commit = repo_with_gbk_filename
    meta = {
        "type": "git",
        "commit_hash": backup_commit,
        "workdir": str(repo),
        "nest_name": "local",
        "task_id": 4007,
        "tool_name": "iteration_start",
    }
    r = ToolBackupManager.preview_rollback_diff(dict(meta))
    assert r["success"] is True, r
    assert r["message"] == "ok"
    # 变更文件被检出（文件名含 U+FFFD 替换符，但不再是整体"预览异常"）
    assert len(r["changed_files"]) == 1
    assert "\ufffd" in r["changed_files"][0]
    assert "deleted file" in r["diff"] or "new file" in r["diff"]


def test_run_git_replaces_invalid_utf8(repo_with_gbk_filename):
    """_run_git 本地分支：非UTF-8 stdout 不再抛 UnicodeDecodeError"""
    repo, _ = repo_with_gbk_filename
    from peng.service.tool_backup import _run_git

    r = _run_git(
        ["-c", "core.quotepath=false", "status", "--porcelain"], cwd=repo, timeout=15
    )
    assert r.returncode == 0
    assert "\ufffd" in r.stdout  # 0xbf 等字节被替换而非崩溃


def test_remote_script_has_errors_replace():
    """远程包装脚本（f-string 拼接的 python 代码）同样携带 errors='replace'"""
    import inspect

    import peng.service.tool_backup as tb

    src = inspect.getsource(tb._run_git_remote)
    assert "errors='replace'" in src
