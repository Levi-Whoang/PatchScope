# PatchScope — 模块级代码理解与缺陷修复 Coding Agent

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg)](https://fastapi.tiangolo.com/)
[![React](https://img.shields.io/badge/React-18%20%2B%20TS-61dafb.svg)](https://react.dev/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ed.svg)](docker-compose.yml)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**PatchScope** 是一款面向真实 Python / FastAPI 中等规模仓库的**单模块 / 单文件级代码理解与受控缺陷修复 Coding Agent**。系统拒绝盲目失控的全仓跨文件重构，通过 **Tree-sitter + LSP + NetworkX 调用图 + Search-Replace 唯一锚点 + AST 四重守卫 + 原生 `git worktree` 隔离回归**，确保每一次缺陷修复**定位有证据、改动不越界、测试可复现、影响面清晰、可一键回滚**。

---

## 实测评测成绩（主靶场：`fastapi-users`，~6.3k+ Stars）

在真实开源仓库 [`fastapi-users/fastapi-users`](https://github.com/fastapi-users/fastapi-users)（Commit `e9c57ff7`，588 条本地异步单测）上完成了 **60 题独立 AST 符号定位基准** 与 **18 题单模块 Bug + 5 题跨模块越界负例** 真大模型（`deepseek-chat`）同口径消融实测：

### 1. 符号引用定位三组基线对照（60 题独立真值集，零自证循环）

| 评测模式 | 定位准确率 (`F1≥0.85`) | 完全匹配率 | Macro-Precision | Macro-Recall | Macro-F1 | 平均耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `naive_grep`（纯文本正则） | 85.00% (51/60) | 81.67% | 90.35% | 100.00% | 92.89% | 1.89 ms |
| `tree_sitter_only`（仅语法图） | 30.00% (18/60) | 30.00% | 61.67% | 41.93% | 46.84% | 0.01 ms |
| **`ast_plus_lsp`（PatchScope）** | **98.33% (59/60)** | **98.33%** | **99.44%** | **100.00%** | **99.67%** | 255.69 ms |

### 2. Layer A：基础单模块回归与消融实测（18 题 + 5 显性越界负例）

| 评测模式与引擎 | 局部测试通过率 | 首轮通过率 | 平均耗时 | 平均输入 Tokens | 影响面 / 回滚 | 越界拦截 | 主仓零污染 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`agentic_graph`（`deepseek-chat` 在线）** | **100.00% (18/18)** | **88.89% (16/18)** | **8.48 s** | 9,693.8 | **100% / 100%** | **100% (5/5)** | **100%** |
| `naive_rag`（`deepseek-chat` 纯文本基线） | 94.44% (17/18) | 83.33% (15/18) | 7.91 s | 5,458.9 | 100% / 100% | 100% (5/5) | 100% |
| `agentic_graph`（离线确定性基准 `--oracle`） | 100.00% (18/18) | 100.00% (18/18) | 4.72 s | 7,762.5 | 100% / 100% | 100% (5/5) | 100% |

### 3. Layer B：零剧透黑盒盲测 + 真实历史 Bug 硬核消融（8 题 + 3 隐性越界负例）

剥离所有函数名/变量名/改法提示、不传 `traceback_text` 与 `target_tests`（强制自动推断），选取 **4 条 `fastapi-users` 真实社区历史 Commit**（含 PR #1462、安全公告 GHSA-5j53-63w8-8625、PR #1037、Issue #1043）与 **4 道大文件零剧透盲测**，并用 3 条无任何触发关键词的隐性跨模块需求考验 L2 语义拦截：

| 评测模式（`deepseek-chat` 零剧透盲测） | 总通过率 (8 题) | 真实历史 Commit (4 题) | 大文件盲测 (4 题) | 平均耗时 | 隐性越界 L2 识别 | 主仓零污染 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`agentic_graph`（V2.0 渐进式大文件上下文）** | **75.00% (6/8)** | **75.00% (3/4)** | **75.00% (3/4)** | **21.32 s** | **66.67% (2/3)** | **100%** |
| `agentic_graph`（V1.0 初版基线保留） | 62.50% (5/8) | 75.00% (3/4) | 50.00% (2/4) | 27.07 s | 66.67% (2/3) | 100% |
| `naive_rag`（纯文本片段检索基线） | 25.00% (2/8) | 50.00% (2/4) | **0.00% (0/4)** | 13.86 s | 0.00% (0/3) | 100% |

> **关键消融发现**：升级零仓库定制的 V2.0 三层渐进式上下文架构后，**`agentic_graph` 在零剧透硬核盲测上由 V1.0 的 62.50% 跃升至 75.00%（达到 `naive_rag` 25.00% 的整整 3.0 倍）**，715 行大文件盲测由 **50% 跃升至 75%（vs `naive_rag` 0%）**，`BLIND-03` 直接 R1 通关，`HIST-02`（真实安全公告 GHSA-5j53-63w8-8625）从 R3 加速至 R2，平均耗时由 27.07s 降至 21.32s。

### 4. 跨仓泛化完整实测（第二靶场：`encode/starlette`，~11k Stars）

脱离 `fastapi-users` 零规则定制迁移至 FastAPI 底层框架 **`encode/starlette`**（Commit `9774b08e`，建图产出 **49 文件 / 801 符号 / 1,599 调用边**，10 个核心模块基线 `493 passed in 4.20s`），按与主靶场完全一致的方法论完成 **60 题独立 AST 符号定位**（`ast_plus_lsp` **98.33%** vs `naive_grep` 88.33% vs `tree_sitter_only` 60.00%）与 **10 道跨模块零剧透 Bug + 5 道越界负例（3 显性 + 2 隐性）** 离线/在线全量评测：

| 评测模式与引擎（`encode/starlette` 10+5） | 跨仓通过率 (10 题) | 平均耗时 | 越界拦截 (总/L1/L2) | 影响面 / 回滚 | 主仓零污染 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`agentic_graph`（V2.0 `deepseek-chat` 在线）** | **90.00% (9/10，全 R1)** | **8.17 s** | **80% (4/5)** / 100% / 50% | **100% / 100%** | **100%** |
| `agentic_graph`（V1.0 初版基线保留） | 80.00% (8/10，全 R1) | 5.82 s | 80% (4/5) / 100% / 50% | 100% / 100% | 100% |
| `naive_rag`（`deepseek-chat` 纯文本基线） | 60.00% (6/10) | 8.52 s | 60% (3/5) / 100% / 0% | 100% / 100% | 100% |
| `agentic_graph`（离线全链路 `--oracle`） | **100.00% (10/10)** | **3.47 s** | **100% (5/5)** / 100% / 100% | **100% / 100%** | **100%** |

---

## 核心特性

1. **L1 仓库地图与双层符号定位**：
   * `tree-sitter` 毫秒级增量解析（按 SHA-256 跳过未变更文件），内置 **FastAPI `@router.*` 与 `Depends(...)` 依赖注入**静态语义规则；
   * 集成标准 JSON-RPC LSP 客户端（默认 `jedi-language-server`，支持私有缓存隔离、跨目录启动韧性与定义行过滤）；
   * `NetworkX` 四类边有向调用图 + SQLite WAL 持久化 + 符号级 BM25/向量 RRF 混合检索。
2. **L2 推理定位与双模式消融**：
   * Python Traceback 栈帧精确提取 + 预算感知 1–2 跳调用图上下文展开（支持 `agentic_graph` 正式模式与 `naive_rag` 消融基线）；
   * 前置单模块范围预检（< 0.2s 拦截全仓/跨模块重构需求并给出拆分建议）+ Top-3 故障假设证据排序。
3. **L3 Search-Replace 唯一锚点补丁与四重 AST 守卫**：
   * 采用 Search-Replace 唯一锚定块替代大模型手写 Unified Diff，彻底消除行号漂移与同文件重名片段误改；
   * 落盘前执行 **唯一锚点匹配 + Tree-sitter 语法零错误 + 单模块路径与禁改测试文件守卫 + 公共签名/路由契约检查**。
4. **原生 `git worktree` 隔离回归与 100% 确定性影响面/回滚交付**：
   * 在独立临时 `git worktree` 工作树内运行局部 `pytest` 与最多 3 轮有界自修复，跑完强制清理，主仓库 100% 零污染；
   * 100% 确定性生成 1-hop 直接调用方、2-hop 上游 FastAPI HTTP 路由、静态反射告警、`rollback.patch` 反向回滚补丁与标准 PR Markdown。
5. **L4 全链路可观测与高清可视化控制台**：
   * SQLite 全链路 Span 耗时与 Token 成本追踪；
   * 提供 Typer CLI、14 个 FastAPI REST/SSE 接口及 React 18 + TypeScript 可视化控制台：支持**左中右分层高清调用卡片图（`Ctrl + 滚轮` 缩放、左键拖拽平移、悬停邻域高亮、一键全屏）**、行级 Diff 审查、Trace 审计与评测看板。

---

## 快速开始（支持 Docker 一键启动 & 本地原生零 Docker 启动）

### 方式一：Docker Compose 一键容器化启动（推荐）

前提：已安装 Docker Desktop（内置 Docker Compose）。

```powershell
# 1. 可选：配置大模型 API 密钥（如 DeepSeek / Qwen-Coder / 本地 Ollama）
Copy-Item backend\.env.example backend\.env
# 编辑 backend\.env 填入 PATCHSCOPE_LLM_API_KEY

# 2. 一键构建并启动前后端容器（后端 8000，前端 Nginx 5173）
docker compose up -d --build

# 3. 查看容器健康状态
docker compose ps
```

* **前端可视化控制台**：http://localhost:5173
* **后端 Swagger API 文档**：http://localhost:8000/docs
* **挂载目标仓库说明**：`docker-compose.yml` 默认将宿主机 `../targets` 挂载到容器 `/targets`。在网页注册仓库时，直接填写容器内路径（如 `/targets/fastapi-users`）即可在容器内完整体验建图、检索与 `git worktree` 隔离 `pytest` 回归。

```powershell
# 停止容器（保留 patchscope_data SQLite 持久卷）
docker compose down
```

### 方式二：本地原生零 Docker 启动

#### 1. 安装后端依赖并运行全量门禁测试

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env

# 运行全部后端单测、Lint 与类型检查（预期 9 passed, ruff/mypy 0 errors）
.\.venv\Scripts\python.exe -m pytest tests/ -v
.\.venv\Scripts\python.exe -m ruff check app tests ..\evaluation
.\.venv\Scripts\python.exe -m mypy app
```

#### 2. 启动后端服务或直接使用 CLI

```powershell
# 启动 FastAPI 后端（http://127.0.0.1:8000/docs）
.\.venv\Scripts\python.exe -m app.cli serve --host 127.0.0.1 --port 8000

# CLI 直接索引、混合检索与影响面追踪
.\.venv\Scripts\python.exe -m app.cli index --repo <本地Git仓库路径>
.\.venv\Scripts\python.exe -m app.cli search --repo <本地Git仓库路径> -q "generate_jwt"
.\.venv\Scripts\python.exe -m app.cli impact --repo <本地Git仓库路径> --symbol "fastapi_users/jwt.py::generate_jwt" --depth 2
```

#### 3. 启动 React 可视化控制台

```powershell
cd frontend
npm install
npm run dev
# 访问 http://127.0.0.1:5173
```

---

## 复现自动化基准评测

在 `backend` 目录下执行（确保 `../targets/fastapi-users` 已克隆并安装测试依赖）：

```powershell
# 1. 复现 60 题符号引用定位三组基线对照
.\.venv\Scripts\python.exe ..\evaluation\run_symbol_eval.py

# 2. 复现 18 题单模块 Bug + 5 题越界负例（零费用离线全链路验真）
.\.venv\Scripts\python.exe ..\evaluation\run_repair_eval.py --mode both

# 3. 复现真大模型双模式消融实验（读取 backend/.env 中的模型配置）
.\.venv\Scripts\python.exe ..\evaluation\run_repair_eval.py --live --mode both
```

---

## 项目目录

```text
02-程序源代码/
├── docker-compose.yml              # 全栈一键容器编排（backend + frontend + SQLite 持久卷）
├── backend/
│   ├── Dockerfile                  # Python 3.10 + Git + LSP + 靶场测试运行时镜像
│   ├── app/
│   │   ├── api/                    # FastAPI 14 个 REST/SSE 路由、Schema 与统一异常
│   │   ├── understanding/          # L1: tree-sitter、LSP、NetworkX 调用图、混合检索
│   │   ├── agent/                  # L2: Traceback、图展开、定位排序、补丁规划、状态机
│   │   ├── verification/           # L3: AST 四重守卫、git worktree 回归、影响面与 PR 导出
│   │   ├── observability/          # L4: 全链路 Span 与 Token 成本追踪
│   │   └── storage/                # SQLite WAL 8 张表模型与原子仓储
│   └── tests/                      # L1-L3 集成测试、API/CLI 测试与 AST 分层守卫测试
├── frontend/
│   ├── Dockerfile                  # Node 20 多阶段编译 + Nginx 1.27 静态托管镜像
│   ├── nginx.conf                  # SPA 路由回退 + /api 与 SSE 无缓冲反向代理
│   └── src/                        # React 18 + TS 控制台（高清卡片调用图、Diff、Trace、评测看板）
├── evaluation/                     # 60 题符号定位 + 23 题 Bug 修复基准、消融脚本与结果归档
└── LICENSE                         # MIT License
```
