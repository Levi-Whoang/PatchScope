"""PatchScope L0/L4 HTTP API 接口层包。

仅负责 HTTP 协议适配、请求参数校验、SSE 实时进度推送与统一异常响应，
核心代码理解与修复逻辑严格下沉在 understanding/agent/verification 层。
"""
