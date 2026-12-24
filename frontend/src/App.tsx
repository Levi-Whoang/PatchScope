/**
 * PatchScope 可视化控制台主应用组件。
 * 提供 4 大核心工程视图：
 * 1. 仓库地图与混合检索（注册仓库、构建 AST/调用图、符号检索与 SVG 交互子图）；
 * 2. 单模块缺陷修复工作台（提交 Issue、查看范围拦截/故障假设/补丁 Diff/影响面与一键回滚）；
 * 3. Trace 与历史任务（全链路 Span 耗时与 Token 统计回放）；
 * 4. 评测与消融对比看板（展示符号定位与单模块 Bug 修复基准指标）。
 */
import React, { useEffect, useState } from 'react'
import {
  api,
  EvalRunItem,
  RepoItem,
  SearchHitItem,
  SubgraphData,
  TaskDetail,
  TaskSummary,
  TraceSpanItem,
} from './api'
import { CallGraphView } from './components/CallGraphView'
import { DiffViewer } from './components/DiffViewer'

type TabKey = 'map' | 'repair' | 'traces' | 'evals'

export default function App() {
  const [activeTab, setActiveTab] = useState<TabKey>('map')
  const [repos, setRepos] = useState<RepoItem[]>([])
  const [selectedRepoId, setSelectedRepoId] = useState<string>('')
  const [notice, setNotice] = useState<string>('')
  const [errorMsg, setErrorMsg] = useState<string>('')
  const [loading, setLoading] = useState<boolean>(false)

  // 注册本地代码目录表单状态
  const [repoName, setRepoName] = useState('')
  const [repoPath, setRepoPath] = useState('')

  // 检索与调用图状态
  const [searchQuery, setSearchQuery] = useState('generate_jwt decode_jwt')
  const [searchHits, setSearchHits] = useState<SearchHitItem[]>([])
  const [graphData, setGraphData] = useState<SubgraphData | null>(null)
  const [graphMaxNodes, setGraphMaxNodes] = useState<number>(60)
  const [graphModuleFilter, setGraphModuleFilter] = useState<string>('')
  const [focusedSymbolId, setFocusedSymbolId] = useState<string | undefined>(undefined)

  // 单模块修复表单与结果状态
  const [targetModule, setTargetModule] = useState('fastapi_users/jwt.py')
  const [issueTitle, setIssueTitle] = useState('')
  const [issueDesc, setIssueDesc] = useState('')
  const [tracebackText, setTracebackText] = useState('')
  const [repairMode, setRepairMode] = useState<'agentic_graph' | 'naive_rag'>('agentic_graph')
  const [tasks, setTasks] = useState<TaskSummary[]>([])
  const [activeTask, setActiveTask] = useState<TaskDetail | null>(null)
  const [activeTraces, setActiveTraces] = useState<TraceSpanItem[]>([])
  const [prPreview, setPrPreview] = useState<string>('')

  // 评测看板状态
  const [evalRuns, setEvalRuns] = useState<EvalRunItem[]>([])

  /** 刷新已注册仓库、历史任务与评测列表 */
  const refreshAll = async () => {
    try {
      const [repoList, taskList, evalList] = await Promise.all([
        api.listRepos(),
        api.listTasks(),
        api.listEvals(),
      ])
      setRepos(repoList)
      setTasks(taskList)
      setEvalRuns(evalList)
      if (!selectedRepoId && repoList.length > 0) {
        const first = repoList[0]
        setSelectedRepoId(first.repo_id)
        if (first.index_status === 'ready') {
          const g = await api.getGraph(first.repo_id, undefined, undefined, graphMaxNodes)
          setGraphData(g)
        }
      }
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : '加载基础数据失败')
    }
  }

  useEffect(() => {
    void refreshAll()
  }, [])

  /** 包装异步操作，统一维护加载态与顶部提示条 */
  const runAction = async (fn: () => Promise<void>) => {
    setErrorMsg('')
    setNotice('')
    setLoading(true)
    try {
      await fn()
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : '操作执行失败')
    } finally {
      setLoading(false)
    }
  }

  /** 切换仓库时自动加载该仓库的调用地图总览 */
  const handleSelectRepoChange = (nextRepoId: string) => {
    setSelectedRepoId(nextRepoId)
    setFocusedSymbolId(undefined)
    setGraphModuleFilter('')
    setSearchHits([])
    const target = repos.find((r) => r.repo_id === nextRepoId)
    if (nextRepoId && target?.index_status === 'ready') {
      void runAction(async () => {
        const g = await api.getGraph(nextRepoId, undefined, undefined, graphMaxNodes)
        setGraphData(g)
      })
    } else {
      setGraphData(null)
    }
  }

  /** 注册本地代码目录（支持任意普通目录或 Git 仓库）并自动建图预览 */
  const handleRegisterRepo = () =>
    runAction(async () => {
      const cleanedPath = repoPath.trim().replace(/^["']|["']$/g, '')
      const inferredName = cleanedPath.replace(/\\/g, '/').replace(/\/+$/, '').split('/').pop() || 'local-repo'
      const created = await api.registerRepo({
        name: repoName.trim() || inferredName,
        local_path: cleanedPath,
      })
      setSelectedRepoId(created.repo_id)
      setFocusedSymbolId(undefined)
      setGraphModuleFilter('')
      const res = await api.indexRepo(created.repo_id, false)
      const g = await api.getGraph(created.repo_id, undefined, undefined, graphMaxNodes)
      setGraphData(g)
      setNotice(
        `目录 ${created.name} 已注册并建图完成（${String(res.total_files)} 文件 / ${String(res.symbol_count)} 符号 / ${String(res.edge_count)} 边）`,
      )
      await refreshAll()
    })

  /** 触发 AST + 调用图构建并拉取子图 */
  const handleIndexRepo = (fullRebuild: boolean) =>
    runAction(async () => {
      if (!selectedRepoId) throw new Error('请先选择目标仓库')
      const res = await api.indexRepo(selectedRepoId, fullRebuild)
      setNotice(
        `索引完成：扫描 ${String(res.total_files)} 文件，提取 ${String(res.symbol_count)} 符号，${String(res.edge_count)} 条边`,
      )
      const g = await api.getGraph(selectedRepoId, focusedSymbolId, graphModuleFilter || undefined, graphMaxNodes)
      setGraphData(g)
      await refreshAll()
    })

  /** 执行符号级混合检索 */
  const handleSearch = () =>
    runAction(async () => {
      if (!selectedRepoId) throw new Error('请先选择目标仓库')
      const hits = await api.searchSymbols(selectedRepoId, searchQuery.trim())
      setSearchHits(hits)
      if (hits.length > 0) {
        setFocusedSymbolId(hits[0].symbol_id)
        const g = await api.getGraph(selectedRepoId, hits[0].symbol_id, undefined, graphMaxNodes)
        setGraphData(g)
      }
    })

  /** 切换调用子图中心节点 */
  const handleFocusSymbol = (symbolId: string) =>
    runAction(async () => {
      if (!selectedRepoId) return
      setFocusedSymbolId(symbolId)
      const g = await api.getGraph(selectedRepoId, symbolId, undefined, graphMaxNodes)
      setGraphData(g)
    })

  /** 切换调用图最大节点数（默认 60） */
  const handleChangeMaxNodes = (nextLimit: number) => {
    setGraphMaxNodes(nextLimit)
    if (!selectedRepoId) return
    void runAction(async () => {
      const g = await api.getGraph(selectedRepoId, focusedSymbolId, graphModuleFilter || undefined, nextLimit)
      setGraphData(g)
    })
  }

  /** 按模块路径前缀过滤调用地图 */
  const handleApplyModuleFilter = (prefix: string) => {
    setGraphModuleFilter(prefix)
    setFocusedSymbolId(undefined)
    if (!selectedRepoId) return
    void runAction(async () => {
      const g = await api.getGraph(selectedRepoId, undefined, prefix || undefined, graphMaxNodes)
      setGraphData(g)
    })
  }

  /** 从单符号焦点视图返回全仓总览 */
  const handleResetOverview = () => {
    setFocusedSymbolId(undefined)
    if (!selectedRepoId) return
    void runAction(async () => {
      const g = await api.getGraph(selectedRepoId, undefined, graphModuleFilter || undefined, graphMaxNodes)
      setGraphData(g)
    })
  }

  /** 提交单模块修复任务并加载详情与 Trace */
  const handleRunRepair = () =>
    runAction(async () => {
      if (!selectedRepoId) throw new Error('请先选择目标仓库')
      const res = await api.createTask({
        repo_id: selectedRepoId,
        target_module: targetModule.trim(),
        issue_title: issueTitle.trim(),
        issue_description: issueDesc.trim(),
        traceback_text: tracebackText.trim(),
        mode: repairMode,
        max_repair_rounds: 3,
      })
      const tid = String(res.task_id)
      await handleInspectTask(tid)
      await refreshAll()
      setNotice(`任务 ${tid} 执行结束，状态：${String(res.status)}`)
    })

  /** 读取单任务完整详情与全链路 Trace */
  const handleInspectTask = async (taskId: string) => {
    const [detail, traces] = await Promise.all([api.getTask(taskId), api.getTraces(taskId)])
    setActiveTask(detail)
    setActiveTraces(traces)
    setPrPreview('')
  }

  /** 导出标准 Pull Request Markdown */
  const handleExportPr = () =>
    runAction(async () => {
      if (!activeTask) return
      const res = await api.exportPr(activeTask.task_id)
      setPrPreview(res.content)
      setNotice(`已导出标准 PR 审查说明至：${res.pr_markdown_path}`)
    })

  return (
    <div className="layout">
      <header className="topbar">
        <div>
          <h1>PatchScope</h1>
          <span className="subtitle">真实仓库模块级代码理解与受控缺陷修复 Coding Agent</span>
        </div>
        <nav className="tabs">
          <button className={activeTab === 'map' ? 'active' : ''} onClick={() => setActiveTab('map')}>
            仓库地图与检索
          </button>
          <button className={activeTab === 'repair' ? 'active' : ''} onClick={() => setActiveTab('repair')}>
            单模块修复工作台
          </button>
          <button className={activeTab === 'traces' ? 'active' : ''} onClick={() => setActiveTab('traces')}>
            历史任务与 Trace
          </button>
          <button className={activeTab === 'evals' ? 'active' : ''} onClick={() => setActiveTab('evals')}>
            基准评测看板
          </button>
        </nav>
      </header>

      {/* 全局仓库选择与状态反馈栏 */}
      <section className="toolbar">
        <label>
          当前目标仓库：
          <select value={selectedRepoId} onChange={(e) => handleSelectRepoChange(e.target.value)}>
            <option value="">-- 请先注册或选择仓库 --</option>
            {repos.map((r) => (
              <option key={r.repo_id} value={r.repo_id}>
                {r.name} ({r.index_status} · {r.symbol_count} 符号 / {r.edge_count} 边)
              </option>
            ))}
          </select>
        </label>
        <button disabled={loading || !selectedRepoId} onClick={() => handleIndexRepo(false)}>
          增量更新地图
        </button>
        <button disabled={loading || !selectedRepoId} onClick={() => handleIndexRepo(true)}>
          全量重建地图
        </button>
        {loading && <span className="badge info">执行中...</span>}
        {notice && <span className="badge ok">{notice}</span>}
        {errorMsg && <span className="badge err">{errorMsg}</span>}
      </section>

      <main className="content">
        {activeTab === 'map' && (
          <div className="map-grid">
            <div className="panel map-sidebar">
              <h2>1. 注册本地代码目录（支持任意目录 / Git 仓库）</h2>
              <div className="form-stack">
                <input
                  placeholder="项目名称（可选，留空自动取目录名）"
                  value={repoName}
                  onChange={(e) => setRepoName(e.target.value)}
                />
                <input
                  placeholder="本地目录路径（如 D:\...\targets\starlette 或 /targets/starlette）"
                  value={repoPath}
                  onChange={(e) => setRepoPath(e.target.value)}
                />
                <button className="primary" disabled={loading || !repoPath.trim()} onClick={handleRegisterRepo}>
                  注册目录并自动建图
                </button>
              </div>

              <h2 style={{ marginTop: 18 }}>2. 符号级 BM25 + 向量混合检索</h2>
              <div className="form-row">
                <input
                  placeholder="输入函数名、异常信息或业务关键词..."
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                />
                <button style={{ whiteSpace: 'nowrap' }} disabled={loading || !selectedRepoId} onClick={handleSearch}>混合检索</button>
              </div>

              <div className="hit-list map-hit-list">
                {searchHits.map((hit) => (
                  <div key={hit.symbol_id} className="hit-card" onClick={() => handleFocusSymbol(hit.symbol_id)}>
                    <div className="hit-title">
                      <strong>{hit.qualname}</strong>
                      <span className="pill">{hit.kind}</span>
                      <span className="score">RRF {hit.rrf_score.toFixed(4)}</span>
                    </div>
                    <div className="muted">{hit.file_path}:{hit.start_line}-{hit.end_line}</div>
                    <code className="sig">{hit.signature}</code>
                  </div>
                ))}
                {searchHits.length === 0 && <div className="empty-box">输入关键词点击“混合检索”，点击命中项查看调用子图。</div>}
              </div>
            </div>

            <div className="panel map-graph-panel">
              <h2>3. 依赖与调用链子图（NetworkX + LSP）</h2>
              <CallGraphView
                data={graphData}
                totalRepoSymbols={repos.find((r) => r.repo_id === selectedRepoId)?.symbol_count}
                maxNodes={graphMaxNodes}
                onChangeMaxNodes={handleChangeMaxNodes}
                moduleFilter={graphModuleFilter}
                onApplyModuleFilter={handleApplyModuleFilter}
                onResetOverview={handleResetOverview}
                onSelectSymbol={handleFocusSymbol}
              />
            </div>
          </div>
        )}

        {activeTab === 'repair' && (
          <div className="grid-2">
            <div className="panel">
              <h2>提交单模块 Bug 修复任务</h2>
              <div className="form-stack">
                <label>
                  允许修改的单模块边界（硬约束）
                  <input value={targetModule} onChange={(e) => setTargetModule(e.target.value)} />
                </label>
                <label>
                  Issue 标题
                  <input placeholder="例如：generate_jwt 过期时间计算错误" value={issueTitle} onChange={(e) => setIssueTitle(e.target.value)} />
                </label>
                <label>
                  Issue 详细描述
                  <textarea rows={4} placeholder="描述缺陷现象（故意给跨模块需求可演示范围守卫拦截）" value={issueDesc} onChange={(e) => setIssueDesc(e.target.value)} />
                </label>
                <label>
                  Python Traceback 报错栈（可选）
                  <textarea rows={4} placeholder='File "fastapi_users/jwt.py", line ...' value={tracebackText} onChange={(e) => setTracebackText(e.target.value)} />
                </label>
                <label>
                  检索与上下文模式
                  <select value={repairMode} onChange={(e) => setRepairMode(e.target.value as 'agentic_graph' | 'naive_rag')}>
                    <option value="agentic_graph">agentic_graph（AST + LSP + 调用图正式版）</option>
                    <option value="naive_rag">naive_rag（固定分块消融基线）</option>
                  </select>
                </label>
                <button className="primary" disabled={loading || !selectedRepoId || !issueTitle.trim()} onClick={handleRunRepair}>
                  启动单模块定位与受控修复
                </button>
              </div>
            </div>

            <div className="panel">
              <h2>修复交付与影响面审查</h2>
              {!activeTask ? (
                <div className="empty-box">提交任务或在“历史任务与 Trace”中选中一条记录即可预览 Diff、影响面与回滚方案。</div>
              ) : (
                <div className="result-stack">
                  <div className="status-row">
                    <span className={`badge ${activeTask.status === 'succeeded' ? 'ok' : activeTask.status === 'scope_rejected' ? 'warn' : 'err'}`}>
                      {activeTask.status}
                    </span>
                    <span>耗时 {(activeTask.duration_ms / 1000).toFixed(2)}s</span>
                    <span>Token: {activeTask.total_prompt_tokens} in / {activeTask.total_completion_tokens} out</span>
                    {activeTask.status === 'succeeded' && (
                      <button onClick={handleExportPr}>生成 PR Markdown</button>
                    )}
                  </div>

                  {activeTask.impact_report.scope_rejection && (
                    <div className="alert-box">
                      <strong>单模块范围守卫已拦截：</strong>
                      <p>{activeTask.impact_report.scope_rejection.reason}</p>
                      <ul>
                        {activeTask.impact_report.scope_rejection.split_suggestions.map((s, i) => (
                          <li key={i}>{s}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {activeTask.attempts.length > 0 && (
                    <>
                      <h3>最新补丁差异（第 {activeTask.attempts[activeTask.attempts.length - 1].round_no} 轮）</h3>
                      <DiffViewer diffText={activeTask.attempts[activeTask.attempts.length - 1].unified_diff} />
                    </>
                  )}

                  {activeTask.impact_report.direct_callers_1hop && (
                    <div className="card-sub">
                      <h3>影响面说明（100% 确定性调用链生成）</h3>
                      <ul>
                        {activeTask.impact_report.direct_callers_1hop.map((c, i) => (
                          <li key={i}>
                            <code>{c.file_path}:{c.call_line}</code> → <strong>{c.qualname}</strong> ({c.edge_type}
                            {c.verified_by_lsp ? ' · LSP核验' : ''})
                          </li>
                        ))}
                      </ul>
                      {activeTask.impact_report.tests_executed && (
                        <p className="muted">
                          局部测试：{activeTask.impact_report.tests_executed.command} →{' '}
                          <strong>{activeTask.impact_report.tests_executed.passed ? 'PASSED' : 'FAILED'}</strong>（
                          {activeTask.impact_report.tests_executed.passed_count} passed）
                        </p>
                      )}
                    </div>
                  )}

                  {activeTask.rollback_plan.git_apply_reverse_cmd && (
                    <div className="card-sub">
                      <h3>一键回滚方案</h3>
                      <code>{activeTask.rollback_plan.git_apply_reverse_cmd}</code>
                      <div className="muted" style={{ marginTop: 6 }}>
                        回滚后验证：<code>{activeTask.rollback_plan.post_rollback_verify_cmd}</code>
                      </div>
                    </div>
                  )}

                  {prPreview && (
                    <div className="card-sub">
                      <h3>Pull Request 审查正文预览</h3>
                      <pre className="pr-box">{prPreview}</pre>
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
        )}

        {activeTab === 'traces' && (
          <div className="grid-2">
            <div className="panel">
              <h2>历史修复任务列表</h2>
              <table className="data-table">
                <thead>
                  <tr>
                    <th>任务 ID</th>
                    <th>目标模块</th>
                    <th>模式</th>
                    <th>状态</th>
                    <th>耗时</th>
                  </tr>
                </thead>
                <tbody>
                  {tasks.map((t) => (
                    <tr
                      key={t.task_id}
                      className={activeTask?.task_id === t.task_id ? 'selected' : ''}
                      onClick={() => void handleInspectTask(t.task_id)}
                    >
                      <td><code>{t.task_id}</code></td>
                      <td>{t.target_module}</td>
                      <td>{t.mode}</td>
                      <td>{t.status}</td>
                      <td>{(t.duration_ms / 1000).toFixed(2)}s</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="panel">
              <h2>全链路 Trace Span 明细</h2>
              <table className="data-table">
                <thead>
                  <tr>
                    <th>阶段</th>
                    <th>工具 / 组件</th>
                    <th>状态</th>
                    <th>Token (in/out)</th>
                    <th>耗时(ms)</th>
                    <th>输出摘要</th>
                  </tr>
                </thead>
                <tbody>
                  {activeTraces.map((sp) => (
                    <tr key={sp.span_id}>
                      <td><strong>{sp.stage_name}</strong></td>
                      <td>{sp.tool_name}</td>
                      <td>{sp.status}</td>
                      <td>{sp.prompt_tokens}/{sp.completion_tokens}</td>
                      <td>{sp.duration_ms}</td>
                      <td className="ellipsis">{sp.output_summary}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {activeTraces.length === 0 && <div className="empty-box">点击左侧历史任务查看全链路上下文与工具调用 Span。</div>}
            </div>
          </div>
        )}

        {activeTab === 'evals' && (
          <div className="panel">
            <h2>离线基准评测与消融对比报告</h2>
            {evalRuns.length === 0 ? (
              <div className="empty-box">尚未运行离线评测脚本，请在终端执行 `evaluation/run_symbol_eval.py` 与 `run_repair_eval.py` 后刷新。</div>
            ) : (
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Run ID</th>
                    <th>评测类型</th>
                    <th>模式</th>
                    <th>模型</th>
                    <th>核心指标</th>
                    <th>时间</th>
                  </tr>
                </thead>
                <tbody>
                  {evalRuns.map((ev) => (
                    <tr key={ev.run_id}>
                      <td><code>{ev.run_id}</code></td>
                      <td>{ev.eval_type}</td>
                      <td>{ev.mode}</td>
                      <td>{ev.model_name}</td>
                      <td><code>{JSON.stringify(ev.metrics)}</code></td>
                      <td>{ev.created_at}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}
      </main>
    </div>
  )
}
