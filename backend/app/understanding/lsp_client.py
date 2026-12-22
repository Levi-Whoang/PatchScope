"""标准 LSP（Language Server Protocol）JSON-RPC 2.0 客户端模块。

通过 `stdio` 管道连接常驻的 Python 语言服务器（默认纯 Python 的
`jedi-language-server`，兼容 `pyright-langserver`），提供：
1. `initialize` / `initialized` 握手与文档同步（`textDocument/didOpen`）；
2. `textDocument/definition` 精确跳转定义；
3. `textDocument/references` 全仓精确符号引用定位；
4. 单次请求超时保护、异常自动重启及优雅降级信号。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse


@dataclass
class LspLocation:
    """LSP 返回的标准化符号位置对象。

    属性:
        file_path: 相对目标仓库根目录的正斜杠路径
        line: 起始行号（1-based，已从 LSP 的 0-based 转换）
        character: 起始列号（1-based）
        end_line: 结束行号（1-based）
        preview: 目标行源码预览文本
    """

    file_path: str
    line: int
    character: int
    end_line: int
    preview: str = ""


def path_to_file_uri(path: Path) -> str:
    """将本地绝对路径转换为标准 `file://` URI（兼容 Windows 盘符）。

    参数:
        path: 本地文件或目录路径
    返回值:
        str: 标准 RFC 8089 `file:///` URI
    """
    return path.resolve().as_uri()


def file_uri_to_path(uri: str) -> Path:
    """将 LSP 返回的 `file://` URI 安全还原为本地 Path 对象。

    参数:
        uri: 形如 `file:///D:/path/to/file.py` 的 URI 字符串
    返回值:
        Path: 本地文件系统路径对象
    """
    parsed = urlparse(uri)
    raw_path = unquote(parsed.path)
    # Windows 下 urlparse 会产生 `/D:/...` 前导斜杠，需去除首字符斜杠
    if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    return Path(raw_path)


class StdioLspClient:
    """基于 JSON-RPC 2.0 over stdio 的线程安全常驻 LSP 客户端。

    属性:
        repo_root: 目标仓库根目录绝对路径
        server_cmd: LSP 服务端启动命令参数列表（强制 shell=False 防注入）
        timeout_seconds: 单次请求超时时间（秒）
    """

    def __init__(
        self,
        repo_root: Path,
        server_cmd: list[str] | None = None,
        timeout_seconds: float = 5.0,
        cache_dir: Path | None = None,
    ) -> None:
        """初始化 LSP 客户端（延迟启动子进程，首次查询时自动拉起）。

        参数:
            repo_root: 目标仓库根目录
            server_cmd: 语言服务器启动命令列表，默认 `["jedi-language-server"]`
            timeout_seconds: 单次 RPC 请求超时时间（秒）
            cache_dir: LSP 隔离缓存目录，避免默认写入受限系统 AppData 目录引发权限错误
        返回值:
            None
        """
        self.repo_root = repo_root.resolve()
        # 默认通过当前解释器直调入口函数拉起，避免 Windows 虚拟环境目录改名后 .exe shebang 失效
        self.server_cmd = server_cmd or [
            sys.executable,
            "-c",
            "from jedi_language_server.cli import cli; cli()",
        ]
        self.timeout_seconds = timeout_seconds
        self.cache_dir = (
            cache_dir.resolve()
            if cache_dir is not None
            else Path(tempfile.gettempdir()) / "patchscope_lsp_cache"
        )

        self._proc: subprocess.Popen[bytes] | None = None  # 底层 LSP 子进程句柄
        self._lock = threading.Lock()  # 串行化单进程请求与读写状态
        self._next_id = 1  # JSON-RPC 递增请求 ID
        self._pending: dict[int, dict[str, Any]] = {}  # 待响应请求等待事件映射
        self._opened_uris: set[str] = set()  # 已发送 didOpen 的文件 URI 缓存
        self._reader_thread: threading.Thread | None = None  # 后台 stdout 读取线程
        self._initialized = False  # 是否已完成 initialize 握手

    def start(self) -> bool:
        """启动语言服务器进程并完成 LSP initialize/initialized 握手。

        参数:
            无
        返回值:
            bool: True 表示握手成功可用，False 表示启动或握手失败
        """
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._initialized:
                return True
            self._stop_unlocked()
            try:
                # 准备隔离的 LSP 缓存目录，避免 jedi 写入受限系统目录（如 AppData/Local/Jedi）报错
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                lsp_env = os.environ.copy()
                lsp_env["LOCALAPPDATA"] = str(self.cache_dir)
                lsp_env["XDG_CACHE_HOME"] = str(self.cache_dir)
                # 强制以参数列表方式拉起进程（shell=False），避免命令注入风险
                self._proc = subprocess.Popen(
                    self.server_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    cwd=str(self.repo_root),
                    env=lsp_env,
                )
            except OSError:
                self._proc = None
                return False

            # 启动后台守护线程持续解析 Content-Length 帧
            self._reader_thread = threading.Thread(
                target=self._read_loop,
                name="patchscope-lsp-reader",
                daemon=True,
            )
            self._reader_thread.start()

        # 发送 LSP 标准 initialize 请求（告知工作区根 URI 与最小能力集）
        root_uri = path_to_file_uri(self.repo_root)
        resp = self._send_request(
            "initialize",
            {
                "processId": None,
                "rootUri": root_uri,
                "workspaceFolders": [{"uri": root_uri, "name": self.repo_root.name}],
                "capabilities": {
                    "textDocument": {
                        "definition": {"linkSupport": False},
                        "references": {},
                        "documentSymbol": {},
                    }
                },
            },
            timeout=max(self.timeout_seconds, 10.0),
        )
        if resp is None or "error" in resp:
            self.close()
            return False

        # 握手成功后发送 initialized 通知完成生命周期激活
        self._send_notification("initialized", {})
        with self._lock:
            self._initialized = True
        return True

    def find_definition(
        self,
        rel_path: str,
        line: int,
        character: int,
    ) -> list[LspLocation]:
        """查询指定源码位置处符号的精确定义位置（1-based 输入输出）。

        参数:
            rel_path: 文件相对仓库路径
            line: 光标所在行号（1-based）
            character: 光标所在列号（1-based）
        返回值:
            list[LspLocation]: 规范化后的定义位置列表（超时或失败返回空列表）
        """
        if not self._ensure_ready():
            return []
        uri = self._ensure_document_open(rel_path)
        if uri is None:
            return []
        resp = self._send_request(
            "textDocument/definition",
            {
                "textDocument": {"uri": uri},
                # LSP 协议使用 0-based 行列坐标，需减 1 转换
                "position": {"line": max(0, line - 1), "character": max(0, character - 1)},
            },
            timeout=self.timeout_seconds,
        )
        if resp is None:
            return []
        return self._parse_locations(resp.get("result"))

    def find_references(
        self,
        rel_path: str,
        line: int,
        character: int,
        include_declaration: bool = False,
    ) -> list[LspLocation]:
        """查询指定符号在整个目标仓库内的全部精确引用位置。

        参数:
            rel_path: 符号所在文件相对路径
            line: 符号所在行号（1-based）
            character: 符号所在列号（1-based）
            include_declaration: 返回结果是否包含定义自身位置
        返回值:
            list[LspLocation]: 仓库内的全部引用位置列表
        """
        if not self._ensure_ready():
            return []
        uri = self._ensure_document_open(rel_path)
        if uri is None:
            return []
        resp = self._send_request(
            "textDocument/references",
            {
                "textDocument": {"uri": uri},
                "position": {"line": max(0, line - 1), "character": max(0, character - 1)},
                "context": {"includeDeclaration": include_declaration},
            },
            timeout=self.timeout_seconds,
        )
        if resp is None:
            return []
        locations = self._parse_locations(resp.get("result"))
        if not include_declaration:
            # 兜底修复 jedi-language-server 忽略 includeDeclaration=False 的上游缺陷：
            # 显式剔除位于查询定义自身行上的声明位置，只保留真正的外部/内部引用点
            norm_rel = rel_path.replace("\\", "/")
            locations = [
                loc
                for loc in locations
                if not (loc.file_path == norm_rel and loc.line == line)
            ]
        return locations

    def close(self) -> None:
        """优雅关闭语言服务器并释放全部管道与等待句柄。

        参数:
            无
        返回值:
            None
        """
        with self._lock:
            self._stop_unlocked()

    def _ensure_ready(self) -> bool:
        """检查 LSP 子进程是否存活；若异常退出则自动尝试拉起一次。

        参数:
            无
        返回值:
            bool: LSP 服务当前是否处于就绪状态
        """
        if self._proc is not None and self._proc.poll() is None and self._initialized:
            return True
        return self.start()

    def _ensure_document_open(self, rel_path: str) -> str | None:
        """确保目标文件已通过 `textDocument/didOpen` 通知给语言服务器。

        参数:
            rel_path: 文件相对路径
        返回值:
            str | None: 文件标准 URI；路径越界或文件不存在时返回 None
        """
        abs_path = (self.repo_root / rel_path).resolve()
        # 路径穿越防护：拒绝仓库根目录之外的文件读取
        if not abs_path.is_relative_to(self.repo_root) or not abs_path.is_file():
            return None
        uri = path_to_file_uri(abs_path)
        if uri not in self._opened_uris:
            text = abs_path.read_text(encoding="utf-8", errors="replace")
            self._send_notification(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": "python",
                        "version": 1,
                        "text": text,
                    }
                },
            )
            self._opened_uris.add(uri)
        return uri

    def _send_request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any] | None:
        """发送一条 JSON-RPC 请求并阻塞等待响应或超时。

        参数:
            method: LSP 方法名
            params: 方法参数字典
            timeout: 等待超时（秒）
        返回值:
            dict[str, Any] | None: 完整 JSON-RPC 响应对象；超时或进程断开返回 None
        """
        event = threading.Event()
        with self._lock:
            if self._proc is None or self._proc.stdin is None or self._proc.poll() is not None:
                return None
            req_id = self._next_id
            self._next_id += 1
            slot: dict[str, Any] = {"event": event, "response": None}
            self._pending[req_id] = slot
            payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            ok = self._write_frame_unlocked(payload)
            if not ok:
                self._pending.pop(req_id, None)
                return None

        # 在锁外等待后台读取线程唤醒，避免阻塞读线程回填响应
        signaled = event.wait(timeout=timeout)
        with self._lock:
            self._pending.pop(req_id, None)
        if not signaled:
            return None
        return slot["response"]

    def _send_notification(self, method: str, params: dict[str, Any]) -> None:
        """发送无需响应的 JSON-RPC 通知消息。

        参数:
            method: 通知方法名
            params: 参数字典
        返回值:
            None
        """
        with self._lock:
            if self._proc is None or self._proc.stdin is None or self._proc.poll() is not None:
                return
            payload = {"jsonrpc": "2.0", "method": method, "params": params}
            self._write_frame_unlocked(payload)

    def _write_frame_unlocked(self, payload: dict[str, Any]) -> bool:
        """按 LSP 标准的 Content-Length HTTP 头格式向子进程 stdin 写入一帧消息。

        参数:
            payload: JSON-RPC 字典
        返回值:
            bool: 写入是否成功
        """
        if self._proc is None or self._proc.stdin is None:
            return False
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        try:
            self._proc.stdin.write(header + body)
            self._proc.stdin.flush()
            return True
        except OSError:
            return False

    def _read_loop(self) -> None:
        """后台守护线程：持续从 LSP 子进程 stdout 解析响应帧并唤醒等待请求。

        参数:
            无
        返回值:
            None
        """
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        stdout = proc.stdout
        while True:
            # 1. 逐行读取 HTTP 风格头部，提取 Content-Length
            content_length: int | None = None
            while True:
                line = stdout.readline()
                if not line:
                    # 管道关闭说明语言服务器已退出，立即唤醒全部挂起请求
                    self._wake_all_pending()
                    return
                if line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("ascii", errors="ignore").strip()
                if decoded.lower().startswith("content-length:"):
                    try:
                        content_length = int(decoded.split(":", 1)[1].strip())
                    except ValueError:
                        content_length = None

            if content_length is None or content_length <= 0:
                continue

            # 2. 按精确字节长度读取 JSON 负载
            body = stdout.read(content_length)
            if not body or len(body) < content_length:
                self._wake_all_pending()
                return
            try:
                message = json.loads(body.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue

            # 3. 若消息包含 id，匹配挂起的请求槽并唤醒调用方线程
            req_id = message.get("id")
            if isinstance(req_id, int):
                with self._lock:
                    slot = self._pending.get(req_id)
                if slot is not None:
                    slot["response"] = message
                    slot["event"].set()

    def _wake_all_pending(self) -> None:
        """在子进程意外退出时唤醒所有等待中的请求，防止调用方死等至超时。"""
        with self._lock:
            for slot in self._pending.values():
                slot["event"].set()

    def _stop_unlocked(self) -> None:
        """在持有锁的情况下终止子进程并重置全部内部状态。"""
        self._initialized = False
        self._opened_uris.clear()
        for slot in self._pending.values():
            slot["event"].set()
        self._pending.clear()
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def _parse_locations(self, result: Any) -> list[LspLocation]:
        """将 LSP 返回的 Location / LocationLink / 列表统一规范化为仓库内 LspLocation。

        参数:
            result: JSON-RPC result 字段值
        返回值:
            list[LspLocation]: 仅保留落在目标仓库根目录内的位置列表
        """
        if not result:
            return []
        raw_items = result if isinstance(result, list) else [result]
        locations: list[LspLocation] = []
        line_cache: dict[Path, list[str]] = {}

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            # 同时兼容 Location（uri + range）与 LocationLink（targetUri + targetRange）
            uri = item.get("uri") or item.get("targetUri")
            rng = item.get("range") or item.get("targetSelectionRange") or item.get("targetRange")
            if not uri or not isinstance(rng, dict):
                continue
            target_path = file_uri_to_path(uri).resolve()
            # 过滤指向第三方库（.venv/site-packages）的外部引用，聚焦仓库内部
            if not target_path.is_relative_to(self.repo_root) or not target_path.is_file():
                continue

            rel_path = target_path.relative_to(self.repo_root).as_posix()
            start = rng.get("start", {})
            end = rng.get("end", {})
            line_no = int(start.get("line", 0)) + 1
            col_no = int(start.get("character", 0)) + 1
            end_line = int(end.get("line", line_no - 1)) + 1

            # 缓存文件内容提取单行预览文本，便于展示引用上下文
            if target_path not in line_cache:
                line_cache[target_path] = target_path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
            lines = line_cache[target_path]
            preview = lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else ""

            locations.append(
                LspLocation(
                    file_path=rel_path,
                    line=line_no,
                    character=col_no,
                    end_line=end_line,
                    preview=preview,
                )
            )
        return locations
