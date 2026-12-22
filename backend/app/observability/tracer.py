"""全链路 Span 追踪与 Token 成本计量模块。

在单模块修复任务执行期间记录每个阶段（索引、范围预检、定位、上下文展开、
补丁生成、AST 守卫、Worktree 回归、影响面生成）的耗时、输入输出摘要与 Token 消耗，
并持久化至 SQLite `trace_spans` 表（写入异常时仅降级忽略，绝不阻断主修复链路）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from app.storage.repository import PatchScopeRepository

logger = logging.getLogger(__name__)


@dataclass
class SpanRecorder:
    """单个活跃 Span 的可变指标收集槽，供业务代码块回填输出摘要与 Token 数。"""

    output_summary: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    status: str = "ok"


class TaskTracer:
    """绑定单个修复任务的全链路 Trace 追踪器。

    属性:
        task_id: 当前修复任务 ID
        repository: SQLite 仓储实例
        total_prompt_tokens: 累计输入 Token 总数
        total_completion_tokens: 累计输出 Token 总数
        events: 内存事件列表（可供 SSE 实时推送或测试断言）
    """

    def __init__(
        self,
        task_id: str,
        repository: PatchScopeRepository,
        event_callback: Any = None,
    ) -> None:
        """初始化任务追踪器。

        参数:
            task_id: 关联任务 ID
            repository: 数据持久化仓储
            event_callback: 可选实时事件回调函数 `(event_type, payload)`，用于 SSE 推送
        返回值:
            None
        """
        self.task_id = task_id
        self.repository = repository
        self.event_callback = event_callback
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.events: list[dict[str, Any]] = []

    def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        """发射一条结构化进度事件供 SSE 订阅或测试回放。

        参数:
            event_type: 事件类型（如 `stage_started`、`patch_attempt`）
            payload: 事件负载字典
        返回值:
            None
        """
        record = {"event": event_type, "data": payload}
        self.events.append(record)
        if callable(self.event_callback):
            try:
                self.event_callback(event_type, payload)
            except Exception:
                logger.warning("SSE 事件回调执行失败: event=%s", event_type)

    @contextmanager
    def span(
        self,
        stage_name: str,
        tool_name: str = "",
        input_summary: str = "",
    ) -> Generator[SpanRecorder, None, None]:
        """创建并自动计时的全链路 Span 上下文管理器。

        参数:
            stage_name: 阶段名称（如 `scope_check`、`localize`、`worktree_test`）
            tool_name: 具体工具或模型调用名称
            input_summary: 输入摘要（自动截断脱敏）
        返回值:
            Generator[SpanRecorder, None, None]: 用于回填输出与 Token 的记录槽
        """
        rec = SpanRecorder()
        start_ts = time.perf_counter()
        self.emit("stage_started", {"stage": stage_name, "tool": tool_name})
        try:
            yield rec
        except Exception as exc:
            rec.status = "error"
            if not rec.output_summary:
                rec.output_summary = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            duration_ms = int((time.perf_counter() - start_ts) * 1000)
            self.total_prompt_tokens += rec.prompt_tokens
            self.total_completion_tokens += rec.completion_tokens
            try:
                self.repository.add_trace_span(
                    task_id=self.task_id,
                    stage_name=stage_name,
                    tool_name=tool_name,
                    input_summary=input_summary,
                    output_summary=rec.output_summary,
                    prompt_tokens=rec.prompt_tokens,
                    completion_tokens=rec.completion_tokens,
                    duration_ms=duration_ms,
                    status=rec.status,
                )
            except Exception:
                # 严格遵守《数据库说明书》原则：Trace 落盘异常不阻断主修复流程
                logger.warning("Trace Span 落盘失败: task_id=%s stage=%s", self.task_id, stage_name)
