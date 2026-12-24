/**
 * 交互式 SVG 依赖与调用子图可视化组件（高清卡片版）。
 *
 * 设计亮点：
 * 1. 当存在焦点符号时，采用“上游调用方 → 焦点符号 → 下游依赖”分层卡片布局，卡片间距恒定零重叠；
 * 2. 当展示全仓总览时，按所属文件分组的宽间距网格卡片排布，配合悬停邻域高亮；
 * 3. 采用真实像素坐标系 + transform 平移缩放，默认保证文字 ≥ 13px 清晰可读，支持滚轮缩放、拖拽平移、适应全图与一键全屏。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { GraphNode, SubgraphData } from '../api'

interface CallGraphViewProps {
  /** 后端返回的依赖与调用子图数据 */
  data: SubgraphData | null
  /** 当前仓库全量已索引符号总数（用于显示“当前展示 X / 全仓 Y”） */
  totalRepoSymbols?: number
  /** 当前展示节点上限（默认 60） */
  maxNodes?: number
  /** 切换节点上限回调 */
  onChangeMaxNodes?: (maxNodes: number) => void
  /** 当前生效的模块路径前缀过滤 */
  moduleFilter?: string
  /** 提交模块路径过滤回调 */
  onApplyModuleFilter?: (prefix: string) => void
  /** 从焦点视图返回全仓总览回调 */
  onResetOverview?: () => void
  /** 点击任意节点时的回调，用于切换到该符号为中心继续探索 */
  onSelectSymbol?: (symbolId: string) => void
}

interface PositionedNode {
  node: GraphNode
  x: number
  y: number
  w: number
  h: number
}

interface ColumnHeader {
  x: number
  y: number
  title: string
  subtitle: string
  color: string
}

const CARD_W = 248
const CARD_H = 60
const CENTER_W = 276
const CENTER_H = 68
const GAP_X = 96
const GAP_Y = 20

/** 按符号类别返回高对比度色条配色 */
function kindColor(node: GraphNode): string {
  if (node.is_center) return '#ef4444'
  switch (node.kind) {
    case 'route':
      return '#f59e0b'
    case 'class':
      return '#a78bfa'
    case 'method':
      return '#38bdf8'
    default:
      return '#10b981'
  }
}

/** 将符号类别转为简短中文标签 */
function kindText(kind: string): string {
  switch (kind) {
    case 'route':
      return '路由'
    case 'class':
      return '类'
    case 'method':
      return '方法'
    case 'function':
      return '函数'
    default:
      return kind
  }
}

/** 截断过长路径，保留最有辨识度的末尾两段路径 */
function shortFilePath(filePath: string, maxLen = 30): string {
  if (filePath.length <= maxLen) return filePath
  const parts = filePath.split('/')
  if (parts.length >= 2) {
    const tail = `${parts[parts.length - 2]}/${parts[parts.length - 1]}`
    if (tail.length <= maxLen) return `…/${tail}`
  }
  return `…${filePath.slice(-(maxLen - 1))}`
}

/** 截断过长符号名 */
function truncateText(text: string, maxLen: number): string {
  return text.length > maxLen ? `${text.slice(0, maxLen - 1)}…` : text
}

export const CallGraphView: React.FC<CallGraphViewProps> = ({
  data,
  totalRepoSymbols,
  maxNodes = 60,
  onChangeMaxNodes,
  moduleFilter = '',
  onApplyModuleFilter,
  onResetOverview,
  onSelectSymbol,
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null)
  const [hoveredId, setHoveredId] = useState<string | null>(null)
  const [isFullscreen, setIsFullscreen] = useState<boolean>(false)
  const [filterInput, setFilterInput] = useState<string>(moduleFilter)

  useEffect(() => {
    setFilterInput(moduleFilter)
  }, [moduleFilter])

  // 画布平移与缩放状态（使用真实像素坐标系，彻底杜绝 SVG viewBox 自动压扁导致文字看不清）
  const [scale, setScale] = useState<number>(1)
  const [offset, setOffset] = useState<{ x: number; y: number }>({ x: 32, y: 28 })
  const dragStateRef = useRef<{
    dragging: boolean
    moved: boolean
    startX: number
    startY: number
    originX: number
    originY: number
  }>({ dragging: false, moved: false, startX: 0, startY: 0, originX: 0, originY: 0 })

  // 构建邻接表用于悬停高亮直接关联的节点与连线
  const adjacency = useMemo(() => {
    const map = new Map<string, Set<string>>()
    for (const e of data?.edges ?? []) {
      if (!map.has(e.source)) map.set(e.source, new Set())
      if (!map.has(e.target)) map.set(e.target, new Set())
      map.get(e.source)!.add(e.target)
      map.get(e.target)!.add(e.source)
    }
    return map
  }, [data])

  // 计算防重叠卡片布局：有中心节点走左-中-右调用流，无中心节点走按文件分组的宽间距网格
  const layout = useMemo(() => {
    const nodes = data?.nodes ?? []
    const edges = data?.edges ?? []
    const posMap = new Map<string, PositionedNode>()
    const headers: ColumnHeader[] = []

    if (nodes.length === 0) {
      return {
        items: [] as PositionedNode[],
        posMap,
        headers,
        contentWidth: 800,
        contentHeight: 500,
        focusPoint: { x: 400, y: 250 },
        mode: 'empty' as const,
      }
    }

    const centerNode = nodes.find((n) => n.is_center) ?? null

    if (centerNode) {
      // 按相对中心节点的方向划分上游调用方（谁调我）与下游依赖（我调谁）
      const incomingMap = new Map<string, string[]>()
      const outgoingMap = new Map<string, string[]>()
      for (const e of edges) {
        if (!incomingMap.has(e.target)) incomingMap.set(e.target, [])
        incomingMap.get(e.target)!.push(e.source)
        if (!outgoingMap.has(e.source)) outgoingMap.set(e.source, [])
        outgoingMap.get(e.source)!.push(e.target)
      }

      const upstreamSet = new Set<string>()
      const upQueue: Array<{ id: string; depth: number }> = [{ id: centerNode.id, depth: 0 }]
      while (upQueue.length > 0) {
        const cur = upQueue.shift()!
        if (cur.depth >= 2) continue
        for (const prev of incomingMap.get(cur.id) ?? []) {
          if (prev !== centerNode.id && !upstreamSet.has(prev)) {
            upstreamSet.add(prev)
            upQueue.push({ id: prev, depth: cur.depth + 1 })
          }
        }
      }

      const downstreamSet = new Set<string>()
      const downQueue: Array<{ id: string; depth: number }> = [{ id: centerNode.id, depth: 0 }]
      while (downQueue.length > 0) {
        const cur = downQueue.shift()!
        if (cur.depth >= 2) continue
        for (const nxt of outgoingMap.get(cur.id) ?? []) {
          if (nxt !== centerNode.id && !upstreamSet.has(nxt) && !downstreamSet.has(nxt)) {
            downstreamSet.add(nxt)
            downQueue.push({ id: nxt, depth: cur.depth + 1 })
          }
        }
      }

      const upstreamNodes = nodes.filter((n) => upstreamSet.has(n.id))
      const downstreamNodes = nodes.filter((n) => downstreamSet.has(n.id))
      const extraNodes = nodes.filter(
        (n) => n.id !== centerNode.id && !upstreamSet.has(n.id) && !downstreamSet.has(n.id),
      )

      const maxPerSubCol = 8
      const topPad = 68
      const leftPad = 36
      const stepY = CARD_H + GAP_Y

      const placeColumnGroup = (
        groupNodes: GraphNode[],
        startX: number,
        title: string,
        subtitle: string,
        color: string,
      ): { endX: number; maxY: number } => {
        if (groupNodes.length === 0) return { endX: startX, maxY: topPad + CENTER_H }
        const subCols = Math.ceil(groupNodes.length / maxPerSubCol)
        const rows = Math.ceil(groupNodes.length / subCols)
        const groupWidth = subCols * CARD_W + (subCols - 1) * 28
        headers.push({ x: startX + groupWidth / 2, y: 28, title, subtitle, color })

        let maxY = topPad
        groupNodes.forEach((n, idx) => {
          const c = Math.floor(idx / rows)
          const r = idx % rows
          const x = startX + c * (CARD_W + 28)
          const y = topPad + r * stepY
          posMap.set(n.id, { node: n, x, y, w: CARD_W, h: CARD_H })
          maxY = Math.max(maxY, y + CARD_H)
        })
        return { endX: startX + groupWidth, maxY }
      }

      let cursorX = leftPad
      let maxContentY = topPad + CENTER_H

      if (upstreamNodes.length > 0) {
        const res = placeColumnGroup(
          upstreamNodes,
          cursorX,
          `上游调用方 (${upstreamNodes.length})`,
          '修改中心符号将影响这些节点',
          '#f59e0b',
        )
        maxContentY = Math.max(maxContentY, res.maxY)
        cursorX = res.endX + GAP_X
      }

      // 居中放置中心焦点符号
      const centerX = cursorX
      const rightStartX = centerX + CENTER_W + GAP_X
      let rightEndX = centerX + CENTER_W

      if (downstreamNodes.length > 0) {
        const res = placeColumnGroup(
          downstreamNodes,
          rightStartX,
          `下游依赖 (${downstreamNodes.length})`,
          '中心符号调用或依赖的节点',
          '#38bdf8',
        )
        maxContentY = Math.max(maxContentY, res.maxY)
        rightEndX = res.endX
      }

      if (extraNodes.length > 0) {
        const extraStartX = rightEndX + GAP_X
        const res = placeColumnGroup(
          extraNodes,
          extraStartX,
          `其他关联节点 (${extraNodes.length})`,
          '同子图上下文符号',
          '#94a3b8',
        )
        maxContentY = Math.max(maxContentY, res.maxY)
        rightEndX = res.endX
      }

      const centerY = Math.max(topPad, Math.round((topPad + maxContentY - CENTER_H) / 2))
      headers.push({
        x: centerX + CENTER_W / 2,
        y: 28,
        title: '当前焦点符号',
        subtitle: '点击任意卡片可切换焦点',
        color: '#ef4444',
      })
      posMap.set(centerNode.id, {
        node: centerNode,
        x: centerX,
        y: centerY,
        w: CENTER_W,
        h: CENTER_H,
      })

      const items = Array.from(posMap.values())
      return {
        items,
        posMap,
        headers,
        contentWidth: rightEndX + 48,
        contentHeight: Math.max(maxContentY + 48, centerY + CENTER_H + 48),
        focusPoint: { x: centerX + CENTER_W / 2, y: centerY + CENTER_H / 2 },
        mode: 'focused' as const,
      }
    }

    // 全仓总览模式：按所属文件聚类排序，宽间距网格卡片布局，文字清晰不重叠
    const sorted = [...nodes].sort((a, b) => {
      if (a.file_path !== b.file_path) return a.file_path.localeCompare(b.file_path)
      return a.start_line - b.start_line
    })
    const cols = sorted.length <= 9 ? 3 : sorted.length <= 24 ? 4 : 5
    const stepX = CARD_W + 44
    const stepY = CARD_H + 26
    const padX = 36
    const padY = 58

    const totalHint = totalRepoSymbols && totalRepoSymbols > 0 ? ` / 全仓共 ${totalRepoSymbols} 符号` : ''
    const scopeTitle = moduleFilter.trim()
      ? `模块调用地图 [${moduleFilter.trim()}]（当前展示 ${sorted.length}${totalHint} · ${edges.length} 条边）`
      : `仓库调用地图总览（当前展示 Top ${sorted.length}${totalHint} · ${edges.length} 条边）`

    headers.push({
      x: padX + (cols * stepX - 44) / 2,
      y: 26,
      title: scopeTitle,
      subtitle: '悬停卡片可高亮关联调用链，点击任意卡片进入以它为中心的上下游影响面视图',
      color: '#38bdf8',
    })

    let maxX = 0
    let maxY = 0
    sorted.forEach((n, idx) => {
      const col = idx % cols
      const row = Math.floor(idx / cols)
      const x = padX + col * stepX
      const y = padY + row * stepY
      posMap.set(n.id, { node: n, x, y, w: CARD_W, h: CARD_H })
      maxX = Math.max(maxX, x + CARD_W)
      maxY = Math.max(maxY, y + CARD_H)
    })

    const items = Array.from(posMap.values())
    return {
      items,
      posMap,
      headers,
      contentWidth: maxX + 48,
      contentHeight: maxY + 48,
      focusPoint: { x: (maxX + 48) / 2, y: Math.min(340, (maxY + 48) / 2) },
      mode: 'overview' as const,
    }
  }, [data, totalRepoSymbols, moduleFilter])

  /** 将视图重置为清晰可读的初始居中状态（不低于 0.8x，保证字号清晰） */
  const resetReadableView = useCallback(() => {
    const box = containerRef.current?.getBoundingClientRect()
    const vw = box?.width || 960
    const vh = box?.height || 640
    const fitX = (vw - 32) / Math.max(layout.contentWidth, 1)
    const fitY = (vh - 32) / Math.max(layout.contentHeight, 1)
    const naturalFit = Math.min(fitX, fitY, 1.05)
    // 关键体验保护：自动初始化时不缩到 0.8x 以下，确保卡片文字一眼看清
    const nextScale = layout.mode === 'focused' ? Math.max(0.85, Math.min(1.05, naturalFit)) : Math.max(0.82, Math.min(1.0, naturalFit))
    setScale(nextScale)
    if (layout.contentWidth * nextScale <= vw && layout.contentHeight * nextScale <= vh) {
      setOffset({
        x: Math.round((vw - layout.contentWidth * nextScale) / 2),
        y: Math.round((vh - layout.contentHeight * nextScale) / 2),
      })
    } else if (layout.mode === 'focused') {
      // 以焦点符号为视觉中心对齐
      setOffset({
        x: Math.round(vw / 2 - layout.focusPoint.x * nextScale),
        y: Math.round(vh / 2 - layout.focusPoint.y * nextScale),
      })
    } else {
      setOffset({ x: 20, y: 16 })
    }
  }, [layout])

  /** 将整张图完整塞进当前画布窗口 */
  const fitAllToView = useCallback(() => {
    const box = containerRef.current?.getBoundingClientRect()
    const vw = box?.width || 960
    const vh = box?.height || 640
    const nextScale = Math.max(
      0.35,
      Math.min(1.15, Math.min((vw - 32) / Math.max(layout.contentWidth, 1), (vh - 32) / Math.max(layout.contentHeight, 1))),
    )
    setScale(nextScale)
    setOffset({
      x: Math.round((vw - layout.contentWidth * nextScale) / 2),
      y: Math.round((vh - layout.contentHeight * nextScale) / 2),
    })
  }, [layout])

  // 数据切换或全屏状态变化后自动重新对齐画布
  useEffect(() => {
    const timer = window.setTimeout(() => resetReadableView(), 20)
    return () => window.clearTimeout(timer)
  }, [resetReadableView, isFullscreen])

  // 支持按 ESC 退出全屏查看
  useEffect(() => {
    if (!isFullscreen) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setIsFullscreen(false)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [isFullscreen])

  /** 以画布中心或鼠标位置为中心平滑缩放 */
  const zoomBy = useCallback((factor: number, clientX?: number, clientY?: number) => {
    const box = containerRef.current?.getBoundingClientRect()
    setScale((prevScale) => {
      const nextScale = Math.max(0.35, Math.min(2.4, Number((prevScale * factor).toFixed(3))))
      if (box) {
        const px = clientX !== undefined ? clientX - box.left : box.width / 2
        const py = clientY !== undefined ? clientY - box.top : box.height / 2
        setOffset((prevOffset) => {
          const worldX = (px - prevOffset.x) / prevScale
          const worldY = (py - prevOffset.y) / prevScale
          return {
            x: Math.round(px - worldX * nextScale),
            y: Math.round(py - worldY * nextScale),
          }
        })
      }
      return nextScale
    })
  }, [])

  const hasGraphNodes = Boolean(data && data.nodes.length > 0)

  // 使用原生 non-passive wheel 监听：仅在按住 Ctrl/Cmd 时缩放画布并阻止浏览器整页缩放，普通滚轮正常滚动页面
  useEffect(() => {
    if (!hasGraphNodes) return
    const el = containerRef.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      if (!e.ctrlKey && !e.metaKey) return
      e.preventDefault()
      zoomBy(e.deltaY < 0 ? 1.12 : 0.89, e.clientX, e.clientY)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [zoomBy, hasGraphNodes])

  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    dragStateRef.current = {
      dragging: true,
      moved: false,
      startX: e.clientX,
      startY: e.clientY,
      originX: offset.x,
      originY: offset.y,
    }
  }

  const handlePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const st = dragStateRef.current
    if (!st.dragging) return
    const dx = e.clientX - st.startX
    const dy = e.clientY - st.startY
    if (Math.abs(dx) > 4 || Math.abs(dy) > 4) {
      st.moved = true
    }
    setOffset({ x: st.originX + dx, y: st.originY + dy })
  }

  const handlePointerUp = () => {
    dragStateRef.current.dragging = false
  }

  if (!data || data.nodes.length === 0) {
    return (
      <div className="empty-box graph-empty">
        暂无调用子图数据。请先点击顶部 <strong>“增量更新地图”</strong>，或在左侧混合检索结果中点击任意符号。
      </div>
    )
  }

  const hoveredNode = hoveredId ? layout.posMap.get(hoveredId)?.node ?? null : null
  const hoveredNeighbors = hoveredId ? adjacency.get(hoveredId) ?? new Set<string>() : null

  /** 计算两张卡片之间的平滑贝塞尔连线路径 */
  const buildEdgePath = (src: PositionedNode, dst: PositionedNode): string => {
    // 左向连右（典型调用流）
    if (src.x + src.w + 10 <= dst.x) {
      const x1 = src.x + src.w
      const y1 = src.y + src.h / 2
      const x2 = dst.x
      const y2 = dst.y + dst.h / 2
      const bend = Math.max(40, Math.abs(x2 - x1) * 0.45)
      return `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`
    }
    // 右向连左
    if (dst.x + dst.w + 10 <= src.x) {
      const x1 = src.x
      const y1 = src.y + src.h / 2
      const x2 = dst.x + dst.w
      const y2 = dst.y + dst.h / 2
      const bend = Math.max(40, Math.abs(x2 - x1) * 0.45)
      return `M ${x1} ${y1} C ${x1 - bend} ${y1}, ${x2 + bend} ${y2}, ${x2} ${y2}`
    }
    // 同列上下连线：走右侧弧线绕开卡片正文
    const x1 = src.x + src.w
    const y1 = src.y + src.h / 2
    const x2 = dst.x + dst.w
    const y2 = dst.y + dst.h / 2
    const arcX = Math.max(x1, x2) + 46
    return `M ${x1} ${y1} C ${arcX} ${y1}, ${arcX} ${y2}, ${x2} ${y2}`
  }

  return (
    <div className={`graph-wrapper ${isFullscreen ? 'graph-fullscreen' : ''}`}>
      {/* 顶部图例与交互缩放控制条 */}
      <div className="graph-toolbar">
        <div className="graph-legend">
          <span><i className="dot" style={{ background: '#ef4444' }} /> 焦点符号</span>
          <span><i className="dot" style={{ background: '#f59e0b' }} /> FastAPI 路由</span>
          <span><i className="dot" style={{ background: '#a78bfa' }} /> 类</span>
          <span><i className="dot" style={{ background: '#38bdf8' }} /> 方法</span>
          <span><i className="dot" style={{ background: '#10b981' }} /> 函数</span>
          <span className="graph-stat">
            展示 {data.nodes.length}
            {totalRepoSymbols && totalRepoSymbols > 0 ? ` / ${totalRepoSymbols}` : ''} 符号 · {data.edges.length} 条边
          </span>
        </div>

        <div className="graph-controls">
          {onApplyModuleFilter && (
            <form
              className="graph-filter-form"
              onSubmit={(e) => {
                e.preventDefault()
                onApplyModuleFilter(filterInput.trim())
              }}
            >
              <input
                className="graph-filter-input"
                placeholder="按模块路径筛选（如 starlette/middleware）"
                value={filterInput}
                onChange={(e) => setFilterInput(e.target.value)}
              />
              <button type="submit">筛选</button>
              {moduleFilter && (
                <button
                  type="button"
                  onClick={() => {
                    setFilterInput('')
                    onApplyModuleFilter('')
                  }}
                >
                  清空
                </button>
              )}
            </form>
          )}
          {onChangeMaxNodes && (
            <select
              className="graph-limit-select"
              value={maxNodes}
              onChange={(e) => onChangeMaxNodes(Number(e.target.value))}
              title="切换总览显示的最大节点数量"
            >
              <option value={60}>Top 60（默认）</option>
              <option value={150}>Top 150</option>
              <option value={300}>Top 300</option>
              <option value={500}>最多 500</option>
            </select>
          )}
          {layout.mode === 'focused' && onResetOverview && (
            <button type="button" onClick={onResetOverview} title="返回仓库总览视图">
              返回总览
            </button>
          )}
          <button type="button" onClick={() => zoomBy(0.85)} title="缩小">－</button>
          <span className="zoom-readout">{Math.round(scale * 100)}%</span>
          <button type="button" onClick={() => zoomBy(1.18)} title="放大">＋</button>
          <button type="button" onClick={resetReadableView} title="重置清晰视图">清晰居中</button>
          <button type="button" onClick={fitAllToView} title="查看完整全图">适应全图</button>
          <button
            type="button"
            className="primary"
            onClick={() => setIsFullscreen((prev) => !prev)}
            title="切换全屏大图模式（ESC 退出）"
          >
            {isFullscreen ? '退出全屏' : '全屏放大'}
          </button>
        </div>
      </div>

      {/* 可拖拽、可 Ctrl+滚轮缩放的高清大画布 */}
      <div
        ref={containerRef}
        className="graph-canvas"
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerLeave={handlePointerUp}
      >
        <svg className="graph-svg" width="100%" height="100%">
          <defs>
            <pattern id="ps-grid" width="28" height="28" patternUnits="userSpaceOnUse">
              <path d="M 28 0 L 0 0 0 28" fill="none" stroke="#152038" strokeWidth="1" />
            </pattern>
            <marker id="ps-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b" />
            </marker>
            <marker id="ps-arrow-hi" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto">
              <path d="M 0 1 L 10 5 L 0 9 z" fill="#38bdf8" />
            </marker>
            <marker id="ps-arrow-dep" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto">
              <path d="M 0 1 L 10 5 L 0 9 z" fill="#f59e0b" />
            </marker>
          </defs>

          <rect width="100%" height="100%" fill="url(#ps-grid)" />

          <g transform={`translate(${offset.x}, ${offset.y}) scale(${scale})`}>
            {/* 分列标题 */}
            {layout.headers.map((h, i) => (
              <g key={i}>
                <text x={h.x} y={h.y} textAnchor="middle" fill={h.color} fontSize={14} fontWeight={700}>
                  {h.title}
                </text>
                <text x={h.x} y={h.y + 18} textAnchor="middle" fill="#94a3b8" fontSize={11.5}>
                  {h.subtitle}
                </text>
              </g>
            ))}

            {/* 绘制有向曲线调用边 */}
            {data.edges.map((e, idx) => {
              const src = layout.posMap.get(e.source)
              const dst = layout.posMap.get(e.target)
              if (!src || !dst || e.source === e.target) return null
              const isLsp = e.edge_source === 'lsp_verified'
              const isDepends = e.edge_type === 'FASTAPI_DEPENDS'
              const isHighlighted = hoveredId !== null && (e.source === hoveredId || e.target === hoveredId)
              const isDimmed = hoveredId !== null && !isHighlighted
              const stroke = isHighlighted
                ? isDepends
                  ? '#fbbf24'
                  : '#38bdf8'
                : isDepends
                  ? '#f59e0b'
                  : isLsp
                    ? '#38bdf8'
                    : '#475569'
              return (
                <path
                  key={`${e.source}-${e.target}-${idx}`}
                  d={buildEdgePath(src, dst)}
                  fill="none"
                  stroke={stroke}
                  strokeWidth={isHighlighted ? 2.6 : isLsp || isDepends ? 1.8 : 1.3}
                  strokeDasharray={isDepends ? '6,4' : undefined}
                  markerEnd={isHighlighted ? (isDepends ? 'url(#ps-arrow-dep)' : 'url(#ps-arrow-hi)') : 'url(#ps-arrow)'}
                  opacity={isDimmed ? 0.12 : isHighlighted ? 1 : layout.mode === 'overview' ? 0.5 : 0.85}
                />
              )
            })}

            {/* 绘制高对比度卡片节点 */}
            {layout.items.map(({ node, x, y, w, h }) => {
              const accent = kindColor(node)
              const isHovered = hoveredId === node.id
              const isConnected = hoveredNeighbors?.has(node.id) ?? false
              const isDimmed = hoveredId !== null && !isHovered && !isConnected
              const maxTitleChars = node.is_center ? 26 : 23
              const titleStr = truncateText(node.label, maxTitleChars)
              const fileStr = `${shortFilePath(node.file_path, 26)}:${node.start_line}`

              return (
                <g
                  key={node.id}
                  transform={`translate(${x}, ${y})`}
                  className="graph-node"
                  opacity={isDimmed ? 0.22 : 1}
                  onMouseEnter={() => setHoveredId(node.id)}
                  onMouseLeave={() => setHoveredId(null)}
                  onClick={(ev) => {
                    ev.stopPropagation()
                    if (dragStateRef.current.moved) return
                    onSelectSymbol?.(node.id)
                  }}
                >
                  {/* 卡片主体背景 */}
                  <rect
                    width={w}
                    height={h}
                    rx={10}
                    fill={node.is_center ? '#221320' : isHovered ? '#172542' : '#111c33'}
                    stroke={node.is_center ? '#ef4444' : isHovered ? '#38bdf8' : isConnected ? accent : '#29354d'}
                    strokeWidth={node.is_center || isHovered ? 2.2 : 1.3}
                  />
                  {/* 左侧类型色条 */}
                  <rect width={6} height={h} rx={3} fill={accent} />

                  {/* 符号名称（14px 清晰白字） */}
                  <text
                    x={16}
                    y={node.is_center ? 28 : 24}
                    fill="#f8fafc"
                    fontSize={node.is_center ? 14.5 : 13.5}
                    fontWeight={700}
                  >
                    {titleStr}
                  </text>

                  {/* 文件路径与行号副标题 */}
                  <text x={16} y={node.is_center ? 50 : 45} fill="#94a3b8" fontSize={11.5}>
                    {fileStr}
                  </text>

                  {/* 右上角类型小徽章 */}
                  <rect x={w - 48} y={8} width={38} height={18} rx={4} fill="rgba(15, 23, 42, 0.9)" stroke={accent} strokeWidth={0.9} />
                  <text x={w - 29} y={20.5} textAnchor="middle" fill={accent} fontSize={10.5} fontWeight={600}>
                    {kindText(node.kind)}
                  </text>
                </g>
              )
            })}
          </g>
        </svg>
      </div>

      {/* 底部实时详情提示栏（悬停显示完整路径与行号，未悬停显示操作引导） */}
      <div className="graph-tooltip">
        {hoveredNode ? (
          <>
            <span className="pill" style={{ color: kindColor(hoveredNode) }}>{kindText(hoveredNode.kind)}</span>
            <strong>{hoveredNode.label}</strong>
            <span className="muted">位置：{hoveredNode.file_path}:{hoveredNode.start_line}</span>
            <span className="tooltip-hint">点击卡片切换为焦点符号</span>
          </>
        ) : (
          <span className="muted">
            操作提示：Ctrl + 滚轮缩放 · 鼠标左键拖拽画布平移 · 悬停卡片高亮关联调用链 · 点击任意卡片聚焦查看其上下游影响面
          </span>
        )}
      </div>
    </div>
  )
}
