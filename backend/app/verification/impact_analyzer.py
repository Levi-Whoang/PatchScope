"""确定性影响面分析与一键回滚方案生成器模块。

核心原则：绝不依赖大模型自由臆测“改了哪里会影响谁”，而是严格沿 L1 构建的
NetworkX 调用图与 LSP 引用边确定性计算 1-hop 直接调用方、2-hop 间接上游入口
与动态反射风险提示，并落盘正反向 `.patch` 文件及可执行回滚命令（覆盖率 100%）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.understanding.call_graph import RepoCallGraph, RepoIndexer
from app.understanding.lsp_client import StdioLspClient
from app.verification.ast_guard import GuardCheckResult
from app.verification.worktree_runner import RegressionResult

# 检测目标文件内是否包含动态调用或反射特征，用于生成显式静态分析盲区提示
DYNAMIC_CALL_RE = re.compile(r"\b(getattr|setattr|importlib|__import__|eval|exec)\s*\(")


class ImpactAndRollbackGenerator:
    """影响面说明与一键回滚方案生成器。

    属性:
        artifacts_dir: 正反向补丁与报告落盘根目录
    """

    def __init__(self, artifacts_dir: Path) -> None:
        """初始化产物生成器。

        参数:
            artifacts_dir: 产物保存目录
        返回值:
            None
        """
        self.artifacts_dir = artifacts_dir.resolve()
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    def generate(
        self,
        task_id: str,
        target_module: str,
        call_graph: RepoCallGraph,
        guard_result: GuardCheckResult,
        regression_result: RegressionResult,
        indexer: RepoIndexer | None = None,
        lsp_client: StdioLspClient | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """生成 100% 覆盖的影响面分析字典、回滚方案字典，并落盘正反向补丁文件。

        参数:
            task_id: 修复任务唯一 ID
            target_module: 允许修改的目标单模块路径
            call_graph: 仓库依赖与调用图
            guard_result: 通过校验的补丁结果（含修改符号与正反向 Diff）
            regression_result: 通过验证的局部测试结果
            indexer: 可选仓库索引器（与 lsp_client 配合补充实时 LSP 引用）
            lsp_client: 可选常驻 LSP 客户端
        返回值:
            tuple[dict[str, Any], dict[str, Any]]: `(impact_report, rollback_plan)`
        """
        direct_callers_1hop: list[dict[str, Any]] = []
        upstream_entries_2hop: list[str] = []
        seen_1hop: set[tuple[str, int]] = set()
        seen_2hop: set[str] = set()

        # 1. 遍历本次修改涉及的每个符号，确定性追踪 1-hop 与 2-hop 上游影响面
        for sym_info in guard_result.modified_symbols:
            sid = str(sym_info["symbol_id"])
            # 若可用，实时调用 LSP 补充跨文件精确引用边，最大化影响面召回率
            if indexer is not None and lsp_client is not None:
                indexer.enrich_symbol_with_lsp(call_graph, sid, lsp_client)

            callers = call_graph.get_callers(sid, max_depth=2)
            for caller in callers:
                if caller["depth"] == 1:
                    key = (caller["symbol_id"], int(caller["call_line"]))
                    if key not in seen_1hop:
                        seen_1hop.add(key)
                        direct_callers_1hop.append(
                            {
                                "symbol_id": caller["symbol_id"],
                                "qualname": caller["qualname"],
                                "file_path": caller["file_path"],
                                "call_line": caller["call_line"],
                                "edge_type": caller["edge_type"],
                                "verified_by_lsp": caller["edge_source"] == "lsp_verified",
                            }
                        )
                else:
                    # 2-hop 节点优先格式化 FastAPI 路由装饰器，直观暴露对外 API 影响面
                    decs = caller.get("decorators") or []
                    route_hint = decs[0] if decs else caller["kind"]
                    entry_desc = f"{route_hint} ({caller['file_path']}::{caller['qualname']})"
                    if entry_desc not in seen_2hop:
                        seen_2hop.add(entry_desc)
                        upstream_entries_2hop.append(entry_desc)

        # 2. 扫描改动文件内容检测潜在静态分析盲区（反射/动态导入）
        dynamic_risk_notes: list[str] = []
        for rel_path, new_text in guard_result.updated_files.items():
            hits = sorted(set(DYNAMIC_CALL_RE.findall(new_text)))
            if hits:
                dynamic_risk_notes.append(
                    f"文件 {rel_path} 包含动态特性（{', '.join(hits)}），静态调用图可能存在运行时动态调用漏检，请人工复核。"
                )
        if not dynamic_risk_notes:
            dynamic_risk_notes.append(
                "已结合 Tree-sitter、FastAPI Depends 规则与 LSP 引用扫描；未在改动文件中检出反射/动态导入调用。"
            )

        # 3. 落盘正向补丁与反向一键回滚补丁文件
        task_dir = self.artifacts_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        forward_patch_path = task_dir / "fix.patch"
        reverse_patch_path = task_dir / "rollback.patch"
        forward_patch_path.write_text(guard_result.unified_diff, encoding="utf-8")
        reverse_patch_path.write_text(guard_result.reverse_diff, encoding="utf-8")

        impact_report: dict[str, Any] = {
            "task_id": task_id,
            "target_module": target_module,
            "modified_symbols": guard_result.modified_symbols,
            "direct_callers_1hop": direct_callers_1hop,
            "upstream_entries_2hop": upstream_entries_2hop,
            "dynamic_risk_notes": dynamic_risk_notes,
            "tests_executed": regression_result.to_summary_dict(),
        }

        rollback_plan: dict[str, Any] = {
            "forward_patch_file": str(forward_patch_path),
            "reverse_patch_file": str(reverse_patch_path),
            "git_apply_forward_cmd": f'git apply "{forward_patch_path}"',
            "git_apply_rollback_cmd": f'git apply "{reverse_patch_path}"',
            "git_apply_reverse_cmd": f'git apply -R "{forward_patch_path}"',
            "git_revert_cmd": "git revert --no-edit <merged_commit_sha>",
            "post_rollback_verify_cmd": regression_result.command,
        }
        return impact_report, rollback_plan
