/**
 * Unified Diff 语法着色预览组件。
 * 对新增行（+）、删除行（-）与 Hunk 定位头（@@）做清晰高亮，便于人工代码审查。
 */
import React from 'react'

interface DiffViewerProps {
  /** 标准 Git Unified Diff 字符串 */
  diffText: string
}

export const DiffViewer: React.FC<DiffViewerProps> = ({ diffText }) => {
  if (!diffText || !diffText.trim()) {
    return <div className="empty-box">暂无补丁差异预览。</div>
  }

  const lines = diffText.replace(/\r\n/g, '\n').split('\n')

  return (
    <pre className="diff-box">
      {lines.map((line, idx) => {
        // 按标准 Diff 前缀区分行样式
        let cls = 'diff-ctx'
        if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-file'
        else if (line.startsWith('@@')) cls = 'diff-hunk'
        else if (line.startsWith('+')) cls = 'diff-add'
        else if (line.startsWith('-')) cls = 'diff-del'
        return (
          <div key={idx} className={`diff-line ${cls}`}>
            <span className="diff-ln">{idx + 1}</span>
            <span>{line || ' '}</span>
          </div>
        )
      })}
    </pre>
  )
}
