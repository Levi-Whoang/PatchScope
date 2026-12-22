"""标准化 Pull Request 描述渲染与本地修复分支导出模块。

将 Issue 根因、Unified Diff、局部测试结果、调用链影响面清单与一键回滚方案
拼装为规范的 PR Markdown 文档，供代码审查者零门槛评审。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def render_pull_request_markdown(
    task_id: str,
    issue_title: str,
    rationale: str,
    unified_diff: str,
    impact_report: dict[str, Any],
    rollback_plan: dict[str, Any],
) -> str:
    """渲染标准 Pull Request Markdown 审查说明文档。

    参数:
        task_id: 任务 ID
        issue_title: Issue 标题
        rationale: 修复根因与补丁思路说明
        unified_diff: 标准正向 Unified Diff
        impact_report: 确定性影响面分析字典
        rollback_plan: 一键回滚方案字典
    返回值:
        str: 可直接粘贴至 GitHub/GitLab Pull Request 的 Markdown 正文
    """
    mod_lines = [
        f"- `{s['file_path']}::{s['qualname']}`（{s['kind']}，+{s['lines_added']} / -{s['lines_deleted']}）"
        for s in impact_report.get("modified_symbols", [])
    ]
    caller_lines = [
        f"- `{c['file_path']}:{c['call_line']}` → `{c['qualname']}`"
        f"（{c['edge_type']}{' · LSP已核验' if c.get('verified_by_lsp') else ''}）"
        for c in impact_report.get("direct_callers_1hop", [])
    ]
    upstream_lines = [
        f"- `{item}`" for item in impact_report.get("upstream_entries_2hop", [])
    ]
    risk_lines = [f"- {note}" for note in impact_report.get("dynamic_risk_notes", [])]
    tests = impact_report.get("tests_executed", {})

    sections = [
        f"# [PatchScope Fix] {issue_title}",
        "",
        f"> 任务 ID：`{task_id}` | 允许模块边界：`{impact_report.get('target_module', '')}`",
        "",
        "## 1. 根因与修复说明",
        rationale or "已完成单模块定位与受控修复。",
        "",
        "## 2. 改动符号清单",
        *(mod_lines or ["- 无"]),
        "",
        "## 3. 调用链影响面说明（100% 确定性生成）",
        "### 3.1 直接调用方（1-hop Callers）",
        *(caller_lines or ["- 未检测到模块外直接调用方"]),
        "",
        "### 3.2 间接上游入口（2-hop Upstream）",
        *(upstream_lines or ["- 无额外 2-hop 上游入口"]),
        "",
        "### 3.3 静态分析边界提示",
        *(risk_lines or ["- 无"]),
        "",
        "## 4. 局部隔离测试回归证据（`git worktree`）",
        f"- 执行命令：`{tests.get('command', '')}`",
        f"- 回归结果：**{'PASSED' if tests.get('passed') else 'FAILED'}**"
        f"（通过 `{tests.get('passed_count', 0)}` / 失败 `{tests.get('failed_count', 0)}`，"
        f"耗时 `{tests.get('duration_sec', 0)}s`）",
        "",
        "## 5. 补丁差异预览（Unified Diff）",
        "```diff",
        unified_diff.strip(),
        "```",
        "",
        "## 6. 一键回滚方案",
        f"- 反向回滚补丁文件：`{rollback_plan.get('reverse_patch_file', '')}`",
        f"- 应用前直接回滚：`{rollback_plan.get('git_apply_reverse_cmd', '')}`",
        f"- 合并后一键回滚：`{rollback_plan.get('git_revert_cmd', '')}`",
        f"- 回滚后验证命令：`{rollback_plan.get('post_rollback_verify_cmd', '')}`",
        "",
    ]
    return "\n".join(sections)


def export_pr_markdown_file(
    artifacts_dir: Path,
    task_id: str,
    issue_title: str,
    rationale: str,
    unified_diff: str,
    impact_report: dict[str, Any],
    rollback_plan: dict[str, Any],
) -> Path:
    """将标准 PR Markdown 落盘至任务产物目录并返回文件路径。

    参数:
        artifacts_dir: 产物根目录
        task_id: 任务 ID
        issue_title: Issue 标题
        rationale: 修复说明
        unified_diff: 正向补丁
        impact_report: 影响面字典
        rollback_plan: 回滚方案字典
    返回值:
        Path: 生成的 `pull_request.md` 绝对路径
    """
    content = render_pull_request_markdown(
        task_id=task_id,
        issue_title=issue_title,
        rationale=rationale,
        unified_diff=unified_diff,
        impact_report=impact_report,
        rollback_plan=rollback_plan,
    )
    out_dir = artifacts_dir.resolve() / task_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "pull_request.md"
    out_file.write_text(content, encoding="utf-8")
    return out_file
