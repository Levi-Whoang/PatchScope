/**
 * 交互式 SVG 依赖与调用子图可视化组件。
 * 将 NetworkX 导出的节点与边按环形/分层力导布局清晰呈现，高亮中心目标符号与 1-hop/2-hop 调用边。
 */
import React, { useMemo, useState } from 'react'
import { GraphNode, SubgraphData } from '../api'

interface CallGraphViewProps {
  /** 后端返回的依赖与调用子图数据 */
  data: SubgraphData | null
  /** 点击任意节点时的回调，用于切换到该符号为中心继续探索 */
  onSelectSymbol?: (symbolId: string) => void
}

/** 按符号类别返回高对比度节点配色 */
function kindColor(node: GraphNode): string {
  if (node.is_center) return '#ef4444'
  switch (node.kind) {
    case 'route':
      return '#f59e0b'
    case 'class':
      return '#8b5cf6'
    case 'method':
      return '#38bdf8'
    default:
      return '#10b981'
  }
}

export const CallGraphView: React.FC<CallGraphViewProps> = ({ data, onSelectSymbol }) => {
  const [hovered, setHovered] = useState<GraphNode | null>(null)

  // 计算画布节点坐标：中心节点置中，其余节点按同心环均匀排布，保证零依赖秒渲染
  const layout = useMemo(() => {
    const nodes = data?.nodes ?? []
    const width = 760
    const height = 400
    const cx = width / 2
    const cy = height / 2
    const positions = new Map<string, { x: number; y: number }>()

    const others = nodes.filter((n) => !n.is_center)
    nodes.forEach((n) => {
      if (n.is_center) {
        positions.set(n.id, { x: cx, y: cy })
      }
    })

    const count = Math.max(others.length, 1)
    others.forEach((n, idx) => {
      const angle = (2 * Math.PI * idx) / count - Math.PI / 2
      const radiusX = count > 14 ? 300 : 240
      const radiusY = count > 14 ? 155 : 135
      positions.set(n.id, {
        x: cx + Math.cos(angle) * radiusX,
        y: cy + Math.sin(angle) * radiusY,
      })
    })
    return { width, height, positions }
  }, [data])

  if (!data || data.nodes.length === 0) {
    return <div className="empty-box">暂无调用子图数据，请先索引仓库或在左侧点击检索命中符号。</div>
  }

  return (
    <div className="graph-wrapper">
      <div className="graph-legend">
        <span><i className="dot" style={{ background: '#ef4444' }} /> 中心故障/焦点符号</span>
        <span><i className="dot" style={{ background: '#f59e0b' }} /> FastAPI 路由</span>
        <span><i className="dot" style={{ background: '#8b5cf6' }} /> 类定义</span>
        <span><i className="dot" style={{ background: '#38bdf8' }} /> 方法</span>
        <span><i className="dot" style={{ background: '#10b981' }} /> 函数</span>
        <span className="muted">点击任意节点可切换中心追踪影响面</span>
      </div>
      <svg viewBox={`0 0 ${layout.width} ${layout.height}`} className="graph-svg">
        <defs>
          <marker id="arrow" viewBox="0 0 10 10" refX="18" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b" />
          </marker>
        </defs>

        {/* 绘制依赖与调用有向边 */}
        {data.edges.map((e, idx) => {
          const p1 = layout.positions.get(e.source)
          const p2 = layout.positions.get(e.target)
          if (!p1 || !p2) return null
          const isLsp = e.edge_source === 'lsp_verified'
          const isDepends = e.edge_type === 'FASTAPI_DEPENDS'
          return (
            <line
              key={`${e.source}-${e.target}-${idx}`}
              x1={p1.x}
              y1={p1.y}
              x2={p2.x}
              y2={p2.y}
              stroke={isLsp ? '#38bdf8' : isDepends ? '#f59e0b' : '#475569'}
              strokeWidth={isLsp || isDepends ? 2 : 1.2}
              strokeDasharray={isDepends ? '5,3' : undefined}
              markerEnd="url(#arrow)"
              opacity={0.78}
            />
          )
        })}

        {/* 绘制符号圆点与简短标签 */}
        {data.nodes.map((node) => {
          const pos = layout.positions.get(node.id)
          if (!pos) return null
          const shortLabel = node.label.length > 22 ? `${node.label.slice(0, 20)}…` : node.label
          return (
            <g
              key={node.id}
              transform={`translate(${pos.x}, ${pos.y})`}
              className="graph-node"
              onMouseEnter={() => setHovered(node)}
              onMouseLeave={() => setHovered(null)}
              onClick={() => onSelectSymbol?.(node.id)}
            >
              <circle r={node.is_center ? 13 : 9} fill={kindColor(node)} stroke="#0f172a" strokeWidth={2} />
              <text y={node.is_center ? -18 : -13} textAnchor="middle" className="graph-label">
                {shortLabel}
              </text>
            </g>
          )
        })}
      </svg>

      {hovered && (
        <div className="graph-tooltip">
          <strong>{hovered.label}</strong> ({hovered.kind}) · {hovered.file_path}:{hovered.start_line}
        </div>
      )}
    </div>
  )
}
