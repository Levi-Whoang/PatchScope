/**
 * PatchScope 前端 API 客户端与 TypeScript 类型定义模块。
 * 统一封装全部 `/api/v1` REST 请求，自动解包标准响应体并透传业务错误信息。
 */

export interface RepoItem {
  repo_id: string
  name: string
  local_path: string
  head_commit: string
  index_status: string
  symbol_count: number
  edge_count: number
  updated_at?: string
}

export interface SearchHitItem {
  symbol_id: string
  file_path: string
  qualname: string
  kind: string
  start_line: number
  end_line: number
  signature: string
  bm25_score: number
  vector_score: number
  rrf_score: number
}

export interface GraphNode {
  id: string
  label: string
  file_path: string
  kind: string
  start_line: number
  is_center: boolean
}

export interface GraphEdge {
  source: string
  target: string
  edge_type: string
  call_line: number
  edge_source: string
}

export interface SubgraphData {
  nodes: GraphNode[]
  edges: GraphEdge[]
}

export interface TaskSummary {
  task_id: string
  repo_id: string
  target_module: string
  issue_title: string
  mode: string
  status: string
  total_prompt_tokens: number
  total_completion_tokens: number
  duration_ms: number
  created_at: string
  finished_at?: string | null
}

export interface PatchAttemptItem {
  round_no: number
  rationale: string
  unified_diff: string
  ast_valid: boolean
  scope_valid: boolean
  contract_valid: boolean
  test_passed: boolean
  test_summary: Record<string, unknown>
  failure_reason: string
}

export interface TaskDetail extends TaskSummary {
  base_commit: string
  target_tests: string[]
  issue_body: string
  hypotheses: Array<{
    file_path: string
    symbol: string
    confidence: number
    evidence: string
    root_cause_hypothesis: string
  }>
  impact_report: {
    target_module?: string
    modified_symbols?: Array<{
      symbol_id: string
      file_path: string
      qualname: string
      kind: string
      lines_added: number
      lines_deleted: number
    }>
    direct_callers_1hop?: Array<{
      symbol_id: string
      qualname: string
      file_path: string
      call_line: number
      edge_type: string
      verified_by_lsp: boolean
    }>
    upstream_entries_2hop?: string[]
    dynamic_risk_notes?: string[]
    tests_executed?: {
      command: string
      passed: boolean
      passed_count: number
      failed_count: number
      duration_sec: number
    }
    scope_rejection?: {
      reason: string
      violated_files: string[]
      split_suggestions: string[]
    }
  }
  rollback_plan: {
    forward_patch_file?: string
    reverse_patch_file?: string
    git_apply_rollback_cmd?: string
    git_apply_reverse_cmd?: string
    git_revert_cmd?: string
    post_rollback_verify_cmd?: string
  }
  attempts: PatchAttemptItem[]
}

export interface TraceSpanItem {
  span_id: string
  stage_name: string
  tool_name: string
  input_summary: string
  output_summary: string
  prompt_tokens: number
  completion_tokens: number
  duration_ms: number
  status: string
  created_at: string
}

export interface EvalRunItem {
  run_id: string
  repo_id: string
  eval_type: string
  mode: string
  benchmark_hash: string
  model_name: string
  metrics: Record<string, number | string>
  created_at: string
}

/** 统一底层 fetch 封装：解析 PatchScope 标准信封并在失败时抛出清晰错误 */
async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  })
  const payload = await resp.json()
  if (!resp.ok || payload.code !== 'OK') {
    throw new Error(payload.message || `请求失败 (${resp.status})`)
  }
  return payload.data as T
}

export const api = {
  /** 获取全部已注册仓库 */
  listRepos: () => requestJson<RepoItem[]>('/api/v1/repos'),

  /** 注册本地目标 Git 仓库 */
  registerRepo: (body: { name: string; local_path: string; python_executable?: string }) =>
    requestJson<RepoItem>('/api/v1/repos', { method: 'POST', body: JSON.stringify(body) }),

  /** 触发仓库 AST/调用图构建 */
  indexRepo: (repoId: string, fullRebuild = false) =>
    requestJson<Record<string, unknown>>(`/api/v1/repos/${repoId}/index`, {
      method: 'POST',
      body: JSON.stringify({ full_rebuild: fullRebuild }),
    }),

  /** 符号级混合检索 */
  searchSymbols: (repoId: string, q: string, modulePrefix?: string) => {
    const params = new URLSearchParams({ q, top_k: '10' })
    if (modulePrefix) params.set('module_prefix', modulePrefix)
    return requestJson<SearchHitItem[]>(`/api/v1/repos/${repoId}/symbols/search?${params}`)
  },

  /** 获取依赖与调用子图（默认 Top 60 核心节点，支持调整上限与按模块路径筛选） */
  getGraph: (repoId: string, centerSymbolId?: string, modulePrefix?: string, maxNodes = 60) => {
    const params = new URLSearchParams({ max_nodes: String(maxNodes) })
    if (centerSymbolId) params.set('center_symbol_id', centerSymbolId)
    if (modulePrefix) params.set('module_prefix', modulePrefix)
    return requestJson<SubgraphData>(`/api/v1/repos/${repoId}/graph?${params}`)
  },

  /** 提交单模块修复任务 */
  createTask: (body: {
    repo_id: string
    target_module: string
    issue_title: string
    issue_description: string
    traceback_text: string
    mode: 'agentic_graph' | 'naive_rag'
    max_repair_rounds: number
  }) => requestJson<Record<string, unknown>>('/api/v1/tasks', { method: 'POST', body: JSON.stringify(body) }),

  /** 查询历史任务列表 */
  listTasks: () => requestJson<TaskSummary[]>('/api/v1/tasks?limit=40'),

  /** 查询单任务详情（含影响面、回滚与各轮补丁） */
  getTask: (taskId: string) => requestJson<TaskDetail>(`/api/v1/tasks/${taskId}`),

  /** 查询任务全链路 Trace Span */
  getTraces: (taskId: string) => requestJson<TraceSpanItem[]>(`/api/v1/tasks/${taskId}/traces`),

  /** 导出标准 Pull Request Markdown */
  exportPr: (taskId: string) =>
    requestJson<{ pr_markdown_path: string; content: string }>(`/api/v1/tasks/${taskId}/export-pr`, {
      method: 'POST',
    }),

  /** 获取历史评测与消融记录 */
  listEvals: () => requestJson<EvalRunItem[]>('/api/v1/evals'),
}
