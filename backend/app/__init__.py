"""PatchScope 核心应用包入口。

本包实现面向真实仓库的模块级代码理解与缺陷修复 Coding Agent，
严格遵循分层依赖边界：api/cli -> agent -> understanding/verification -> storage/observability。
"""

# 系统当前语义化版本号，与任务书和设计文档保持一致
__version__ = "1.0.0"
