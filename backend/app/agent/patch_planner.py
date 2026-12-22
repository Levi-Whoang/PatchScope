"""结构化 Search-Replace 补丁规划与错误驱动自修复模块。

负责根据定位假设、目标模块上下文及上一轮静态守卫/测试回归失败反馈，
生成严格精确的 Search-Replace 锚定块列表，避免大模型手写 Unified Diff 导致行号错位。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.agent.context_expander import ExpandedContext
from app.agent.llm_client import LLMClientProtocol
from app.verification.ast_guard import SearchReplaceEdit

PATCH_PLANNER_SYSTEM_PROMPT = """你是严谨的 Python/FastAPI 单模块缺陷修复工程师。
请仅针对给定的单模块边界生成最小化、精确的修复补丁。
严格红线：
1. 只能修改允许目标模块内的业务代码，严禁修改任何测试文件（tests/）或模块外文件。
2. 禁止破坏被外部模块引用的公共函数/方法必填参数签名（如需加参数请给默认值）。
3. 使用精确 Search-Replace 锚定块：`search_block` 必须逐字符原样摘自上下文源码（不含左侧行号前缀），且在目标文件中唯一出现。
4. 严格输出合法 JSON 对象，格式如下：
{
  "rationale": "简明说明修复根因与改动逻辑",
  "edits": [
    {
      "file_path": "相对仓库路径.py",
      "target_symbol": "被修改的函数或类限定名",
      "search_block": "原代码精确片段（不含行号）",
      "replace_block": "修复后的新代码片段（保持原缩进）"
    }
  ]
}"""


@dataclass
class PatchPlanResult:
    """单轮补丁规划的结构化结果。"""

    rationale: str
    edits: list[SearchReplaceEdit]
    prompt_tokens: int
    completion_tokens: int


class PatchPlanner:
    """Search-Replace 补丁规划器（支持多轮错误反馈自修复）。"""

    def __init__(self, llm_client: LLMClientProtocol) -> None:
        """初始化补丁规划器。

        参数:
            llm_client: 大模型客户端协议实例
        返回值:
            None
        """
        self.llm_client = llm_client

    def plan_patch(
        self,
        issue_title: str,
        issue_body: str,
        target_module: str,
        expanded_context: ExpandedContext,
        hypotheses: list[dict[str, Any]],
        previous_feedback: list[str] | None = None,
        round_no: int = 1,
    ) -> PatchPlanResult:
        """生成本轮修复补丁方案。

        参数:
            issue_title: Issue 标题
            issue_body: Issue 描述与报错栈
            target_module: 允许修改的单个目标模块边界
            expanded_context: 预算裁剪后的上下文包
            hypotheses: Top-3 故障假设列表
            previous_feedback: 前序轮次的 AST 守卫错误或 pytest 失败断言反馈列表
            round_no: 当前修复尝试轮次（1..3）
        返回值:
            PatchPlanResult: 修复理由、锚定修改块列表与 Token 消耗
        """
        hypo_lines = [
            f"{idx}. `{h.get('file_path', '')}::{h.get('symbol', '')}` "
            f"(conf={h.get('confidence', 0):.2f}) — {h.get('root_cause_hypothesis', '')}"
            for idx, h in enumerate(hypotheses, start=1)
        ]
        feedback_section = ""
        if previous_feedback:
            joined = "\n\n".join(previous_feedback[-2:])
            feedback_section = (
                f"\n\n## 前序轮次失败反馈（当前第 {round_no} 轮，请针对性修正，切勿重复相同错误）\n"
                f"{joined}\n"
            )

        user_prompt = (
            f"## 允许修改的目标单模块边界（严禁越界）\n`{target_module}`\n\n"
            f"## Issue\n标题：{issue_title}\n详情：\n{issue_body}\n\n"
            f"## Top-3 故障点定位假设\n" + ("\n".join(hypo_lines) or "无") + "\n\n"
            f"## 源码与调用链上下文\n{expanded_context.rendered_context}"
            f"{feedback_section}"
        )

        resp = self.llm_client.complete_json(
            system_prompt=PATCH_PLANNER_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.0,
        )
        data = resp.parsed_json or {}
        rationale = str(data.get("rationale", "")).strip()
        raw_edits = data.get("edits")
        edits: list[SearchReplaceEdit] = []

        if isinstance(raw_edits, list):
            for item in raw_edits:
                if not isinstance(item, dict):
                    continue
                edits.append(
                    SearchReplaceEdit(
                        file_path=str(item.get("file_path", "")).strip().replace("\\", "/"),
                        target_symbol=str(item.get("target_symbol", "")).strip(),
                        search_block=str(item.get("search_block", "")),
                        replace_block=str(item.get("replace_block", "")),
                    )
                )

        return PatchPlanResult(
            rationale=rationale,
            edits=edits,
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
        )
