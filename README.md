# PatchScope — 模块级代码理解与缺陷修复 Coding Agent

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg)](https://fastapi.tiangolo.com/)
[![React](https://img.shields.io/badge/React-18%20%2B%20TS-61dafb.svg)](https://react.dev/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**PatchScope** 是一款面向真实 Python / FastAPI 中等规模仓库的**单模块 / 单文件级代码理解与受控缺陷修复 Coding Agent**。系统不盲目追求高风险的全仓库跨文件重构，而是通过静态语法树、语言服务协议、调用图分析、AST 三重守卫与原生 `git worktree` 隔离回归，确保每一次缺陷修复**定位有证据、改动不越界、测试可复现、影响面清晰、可一键回滚**。

---

## 核心特性

1. **L1 仓库地图与双层符号定位**：
   * `tree-sitter` 毫秒级增量解析（按 SHA-256 跳过未变更文件），内置 **FastAPI 路由装饰器与 `Depends(...)` 依赖注入**静态语义规则；
   * 集成标准 JSON-RPC LSP 客户端（默认纯 Python 的 `jedi-language-server`，支持缓存隔离与超时降级）查跨文件精确定义与引用；
   * `NetworkX` 四类边有向调用图 + SQLite WAL 持久化 + 符号级 BM25/向量 RRF 混合检索。
2. **L2 推理定位与双模式消融**：
   * Python Traceback 栈帧精确提取 + 预算感知 1–2 跳调用图上下文展开（支持 `agentic_graph` 正式模式与 `naive_rag` 消融基线）；
   * 前置单模块范围预检（主动拦截全仓/跨模块重构需求并给出拆分建议）+ Top-3 故障假设证据排序。
3. **L3 Search-Replace 补丁与三重 AST 守卫**：
   * 采用 Search-Replace 锚定块替代手写 Unified Diff，消除大模型行号漂移；
   * 落盘前执行 **Tree-sitter 语法校验 + 单模块路径与禁改测试文件守卫 + 公共签名契约检查**。
4. **原生 `git worktree` 隔离回归与 100% 影响面/回滚交付**：
   * 零 Docker 强依赖，独立工作树执行局部 `pytest` 与最多 3 轮错误驱动自修复，保证主仓库零污染；
   * 确定性生成 1-hop/2-hop 调用链影响面说明、正反向 `.patch` 文件、一键 `git apply -R` 回滚命令与标准 PR Markdown。
5. **L4 全链路可观测与双端交互**：
   * SQLite 全链路 Span 追踪与 Token 成本记录；
   * 提供 Typer CLI 命令行、14 个 FastAPI REST/SSE 接口及 React + TypeScript 交互控制台（含 SVG 调用子图与 Diff 高亮）。

---

## 快速开始

### 1. 安装后端依赖并运行离线测试

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env

# 运行全部离线单测、静态检查与类型检查
.\.venv\Scripts\python.exe -m pytest tests/ -v
.\.venv\Scripts\python.exe -m ruff check app tests
.\.venv\Scripts\python.exe -m mypy app
```

### 2. 启动后端服务与 CLI

```powershell
# 启动 FastAPI 后端（http://127.0.0.1:8000/docs）
.\.venv\Scripts\python.exe -m app.cli serve --host 127.0.0.1 --port 8000

# 命令行直接索引与查询调用影响面
.\.venv\Scripts\python.exe -m app.cli index --repo <本地Git仓库路径>
.\.venv\Scripts\python.exe -m app.cli search --repo <本地Git仓库路径> -q "generate_jwt"
.\.venv\Scripts\python.exe -m app.cli impact --repo <本地Git仓库路径> --symbol "fastapi_users/jwt.py::generate_jwt"
```

### 3. 启动 React 可视化控制台

```powershell
cd frontend
npm install
npm run dev
# 访问 http://127.0.0.1:5173
```

---

## 项目目录

```text
02-程序源代码/
├── backend/
│   ├── app/
│   │   ├── api/            # FastAPI 14 个 REST/SSE 路由、Schema 与统一异常
│   │   ├── understanding/  # L1: tree-sitter、LSP、NetworkX 调用图、混合检索
│   │   ├── agent/          # L2: Traceback、图展开、定位排序、补丁规划、状态机
│   │   ├── verification/   # L3: AST 三重守卫、git worktree 回归、影响面与 PR 导出
│   │   ├── observability/  # L4: 全链路 Span 与 Token 成本追踪
│   │   └── storage/        # SQLite WAL 8 张表模型与原子仓储
│   └── tests/              # L1-L3 集成测试、API/CLI 测试与 AST 分层守卫测试
├── frontend/               # React 18 + TypeScript + Vite 可视化控制台
└── LICENSE                 # MIT License
```
