"""符号级 BM25 + 向量混合检索引擎模块。

以函数、方法、类与路由为最小检索文档单元（避免传统固定长度切块截断代码逻辑），
结合代码标识符分词器、BM25 词法召回与语义向量召回，采用 RRF（倒数排名融合）
生成带可解释分数的候选符号列表。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from rank_bm25 import BM25Okapi

# 拆分蛇形命名、驼峰命名与中文片段的复合分词正则
CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")
# 从函数体中提取异常名、关键字符串与调用标识符的通用正则（不绑定任何具体仓库）
BODY_RAISE_RE = re.compile(r"\b(?:raise|except)\s+([A-Za-z_][A-Za-z0-9_]*)")
BODY_STRING_RE = re.compile(r"""["']([A-Za-z0-9 _:\-/.,]{3,48})["']""")
BODY_CALL_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]{2,})\s*\(")


def _extract_body_feature_text(
    repo_root: Path | None,
    sym: dict[str, Any],
    file_cache: dict[str, list[str]],
    max_lines: int = 120,
) -> str:
    """从函数或方法源码体内提取轻量通用语义词（异常类型、关键提示串与调用名）。

    仅对函数/方法/路由节点生效，避免大类节点把全类文本混入单一检索单元。
    """
    if repo_root is None or sym.get("kind") not in ("function", "method", "route"):
        return ""
    rel_path = str(sym.get("file_path", ""))
    if not rel_path:
        return ""
    if rel_path not in file_cache:
        abs_path = (repo_root / rel_path).resolve()
        if not abs_path.is_file():
            file_cache[rel_path] = []
        else:
            file_cache[rel_path] = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
    lines = file_cache[rel_path]
    if not lines:
        return ""
    start = max(1, int(sym.get("start_line", 1)))
    end = min(len(lines), int(sym.get("end_line", start)), start + max_lines - 1)
    snippet = "\n".join(lines[start - 1 : end])

    terms: list[str] = []
    seen: set[str] = set()
    for match in BODY_RAISE_RE.findall(snippet):
        low = match.lower()
        if low not in seen:
            seen.add(low)
            terms.append(match)
    for lit in BODY_STRING_RE.findall(snippet):
        cleaned = lit.strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            terms.append(cleaned)
        if len(terms) >= 24:
            break
    for call_name in BODY_CALL_RE.findall(snippet):
        low = call_name.lower()
        if low not in seen and low not in {"if", "for", "while", "return", "isinstance", "len", "str", "int"}:
            seen.add(low)
            terms.append(call_name)
        if len(terms) >= 40:
            break
    return " ".join(terms)


def tokenize_code_text(text: str) -> list[str]:
    """面向代码与中文 Issue 的双语标识符分词器。

    自动拆分 `snake_case`、`camelCase` 和英文单词，同时对中文按单字与二元词切分，
    提升报错关键字、函数名与中文问题描述的匹配率。

    参数:
        text: 待分词的代码签名、Docstring 或 Issue 文本
    返回值:
        list[str]: 规范化小写词元列表
    """
    if not text:
        return []
    tokens: list[str] = []
    cjk_buffer: list[str] = []

    for raw in TOKEN_RE.findall(text):
        if "\u4e00" <= raw <= "\u9fff":
            cjk_buffer.append(raw)
            tokens.append(raw)
            continue

        # 刷新相邻中文二元片段（bigram），增强中文词组区分度
        if len(cjk_buffer) >= 2:
            for idx in range(len(cjk_buffer) - 1):
                tokens.append(cjk_buffer[idx] + cjk_buffer[idx + 1])
        cjk_buffer.clear()

        # 保留完整标识符，同时按下划线与驼峰拆出子词
        lower_full = raw.lower()
        tokens.append(lower_full)
        for part in raw.split("_"):
            if not part:
                continue
            for sub in CAMEL_SPLIT_RE.split(part):
                sub_low = sub.lower()
                if len(sub_low) >= 2 and sub_low != lower_full:
                    tokens.append(sub_low)

    if len(cjk_buffer) >= 2:
        for idx in range(len(cjk_buffer) - 1):
            tokens.append(cjk_buffer[idx] + cjk_buffer[idx + 1])
    return tokens


@dataclass
class SearchHit:
    """单条混合检索命中结果（含可解释分项得分）。"""

    symbol_id: str
    file_path: str
    qualname: str
    kind: str
    start_line: int
    end_line: int
    signature: str
    bm25_score: float
    vector_score: float
    rrf_score: float


class SymbolHybridIndex:
    """符号级 BM25 + 向量混合检索引擎。

    支持两种向量模式：
    1. 启用 `enable_dense_embedding=True` 且本地已安装 `sentence-transformers` 时，使用神经语义向量；
    2. 离线/默认轻量模式下，自动使用基于 L2 归一化 TF-IDF + 字符 3-gram 哈希向量（256 维），
       保证零网络依赖、毫秒级建库与可复现余弦相似度检索。
    """

    def __init__(
        self,
        enable_dense_embedding: bool = False,
        embedding_model: str = "BAAI/bge-small-zh-v1.5",
        rrf_k: int = 60,
    ) -> None:
        """初始化混合检索引擎参数。

        参数:
            enable_dense_embedding: 是否尝试加载 Sentence-Transformers 稠密模型
            embedding_model: 稠密嵌入模型名
            rrf_k: RRF 倒数排名平滑常数，默认 60
        返回值:
            None
        """
        self.enable_dense_embedding = enable_dense_embedding
        self.embedding_model_name = embedding_model
        self.rrf_k = rrf_k
        self._dense_model: Any = None

        self._docs: list[dict[str, Any]] = []  # 符号文档元数据列表
        self._bm25: BM25Okapi | None = None  # BM25 词法索引实例
        self._vectors: np.ndarray | None = None  # 归一化后的符号特征矩阵 (N, D)
        self._idf: dict[str, float] = {}  # 离线轻量向量通道使用的词项 IDF 权重

    def build(self, symbols: list[dict[str, Any]], repo_root: Path | None = None) -> int:
        """根据仓库符号列表构建 BM25 与向量混合索引。

        参数:
            symbols: 符号字典列表（排除无意义的 `<module>` 节点）
            repo_root: 可选仓库根路径；提供时额外提取函数体内的异常名、提示串与调用词增强大仓召回
        返回值:
            int: 实际入库索引的符号总数
        """
        self._docs = [s for s in symbols if s.get("qualname") != "<module>"]
        if not self._docs:
            self._bm25 = None
            self._vectors = None
            return 0

        corpus_texts: list[str] = []
        tokenized_corpus: list[list[str]] = []
        file_cache: dict[str, list[str]] = {}

        for sym in self._docs:
            decorators_str = " ".join(sym.get("decorators", []))
            body_features = _extract_body_feature_text(repo_root, sym, file_cache)
            # 拼接路径、限定名、签名、装饰器、文档注释与轻量函数体特征词，增强大仓语义召回
            text = (
                f"{sym.get('file_path', '')} {sym.get('qualname', '')} "
                f"{decorators_str} {sym.get('signature', '')} {sym.get('docstring', '')} "
                f"{body_features}"
            )
            corpus_texts.append(text)
            tokens = tokenize_code_text(text)
            tokenized_corpus.append(tokens if tokens else ["_empty"])

        # 1. 构建 BM25 词法检索索引
        self._bm25 = BM25Okapi(tokenized_corpus)

        # 2. 构建语义/轻量特征向量矩阵
        if self.enable_dense_embedding and self._try_load_dense_model():
            raw_vecs = self._dense_model.encode(corpus_texts, normalize_embeddings=True)
            self._vectors = np.asarray(raw_vecs, dtype=np.float32)
        else:
            self._idf = self._compute_idf(tokenized_corpus)
            self._vectors = np.vstack(
                [
                    self._hash_embed(tokens, text)
                    for tokens, text in zip(tokenized_corpus, corpus_texts, strict=True)
                ]
            )

        return len(self._docs)

    def search(
        self,
        query: str,
        top_k: int = 8,
        module_prefix: str | None = None,
        traceback_symbols: set[str] | None = None,
    ) -> list[SearchHit]:
        """执行双路混合检索并返回按 RRF 融合分数排序的 Top-K 符号。

        参数:
            query: Issue 描述、报错信息或代码检索词
            top_k: 返回候选符号上限
            module_prefix: 可选模块路径前缀，限制仅在目标范围附近召回
            traceback_symbols: 可选报错栈直接命中的符号 ID 集合（叠加硬证据加成）
        返回值:
            list[SearchHit]: 按综合 RRF 分数降序排列的命中列表
        """
        if not self._docs or self._bm25 is None or self._vectors is None:
            return []

        q_tokens = tokenize_code_text(query)
        if not q_tokens:
            return []

        # 1. 计算 BM25 词法分数
        bm25_scores = np.asarray(self._bm25.get_scores(q_tokens), dtype=np.float64)

        # 2. 计算向量余弦相似度分数（向量均已做 L2 归一化，内积即余弦相似度）
        if self._dense_model is not None:
            q_vec = np.asarray(
                self._dense_model.encode([query], normalize_embeddings=True)[0],
                dtype=np.float32,
            )
        else:
            q_vec = self._hash_embed(q_tokens, query)
        vec_scores = np.dot(self._vectors, q_vec).astype(np.float64)

        # 3. 按可选 module_prefix 筛选有效候选索引
        valid_indices = [
            idx
            for idx, doc in enumerate(self._docs)
            if not module_prefix or str(doc.get("file_path", "")).startswith(module_prefix)
        ]
        if not valid_indices:
            return []

        # 4. 分别对两路得分排序并按 RRF 公式融合
        bm25_order = sorted(valid_indices, key=lambda i: bm25_scores[i], reverse=True)
        vec_order = sorted(valid_indices, key=lambda i: vec_scores[i], reverse=True)

        bm25_rank = {idx: rank + 1 for rank, idx in enumerate(bm25_order)}
        vec_rank = {idx: rank + 1 for rank, idx in enumerate(vec_order)}
        tb_set = traceback_symbols or set()

        scored: list[SearchHit] = []
        for idx in valid_indices:
            doc = self._docs[idx]
            sid = str(doc["symbol_id"])
            b_score = float(bm25_scores[idx])
            v_score = float(vec_scores[idx])

            # 仅对存在正向匹配信号的通道累加 RRF 贡献，避免零分噪声拉平排序
            rrf = 0.0
            if b_score > 0:
                rrf += 0.6 / (self.rrf_k + bm25_rank[idx])
            if v_score > 0.05:
                rrf += 0.4 / (self.rrf_k + vec_rank[idx])
            # 报错栈直接命中的符号获得显著硬证据加权
            if sid in tb_set:
                rrf += 0.05

            if rrf <= 0:
                continue

            scored.append(
                SearchHit(
                    symbol_id=sid,
                    file_path=str(doc.get("file_path", "")),
                    qualname=str(doc.get("qualname", "")),
                    kind=str(doc.get("kind", "")),
                    start_line=int(doc.get("start_line", 0)),
                    end_line=int(doc.get("end_line", 0)),
                    signature=str(doc.get("signature", "")),
                    bm25_score=round(b_score, 4),
                    vector_score=round(v_score, 4),
                    rrf_score=round(rrf, 6),
                )
            )

        scored.sort(key=lambda h: (h.rrf_score, h.bm25_score, h.vector_score), reverse=True)
        return scored[:top_k]

    def _try_load_dense_model(self) -> bool:
        """按需懒加载 Sentence-Transformers 模型，环境缺失时优雅降级。"""
        if self._dense_model is not None:
            return True
        try:
            from sentence_transformers import SentenceTransformer

            self._dense_model = SentenceTransformer(self.embedding_model_name)
            return True
        except Exception:
            self._dense_model = None
            return False

    @staticmethod
    def _compute_idf(tokenized_corpus: list[list[str]]) -> dict[str, float]:
        """计算语料库词项的平滑逆文档频率（IDF）。"""
        n_docs = len(tokenized_corpus)
        df: dict[str, int] = {}
        for tokens in tokenized_corpus:
            for tok in set(tokens):
                df[tok] = df.get(tok, 0) + 1
        return {
            tok: math.log((n_docs + 1) / (count + 1)) + 1.0
            for tok, count in df.items()
        }

    def _hash_embed(self, tokens: list[str], raw_text: str, dim: int = 256) -> np.ndarray:
        """基于加权词元与字符 3-gram 的确定性 L2 归一化特征哈希向量（离线零依赖兜底）。"""
        vec = np.zeros(dim, dtype=np.float32)
        for tok in tokens:
            weight = self._idf.get(tok, 1.0)
            bucket = self._stable_hash(tok) % dim
            vec[bucket] += weight
        # 叠加小写字符 3-gram，提升拼写变体与子串模糊召回能力
        compact = re.sub(r"\s+", " ", raw_text.lower()).strip()
        for idx in range(max(0, len(compact) - 2)):
            gram = compact[idx : idx + 3]
            bucket = self._stable_hash(gram) % dim
            vec[bucket] += 0.25
        norm = float(np.linalg.norm(vec))
        if norm > 1e-9:
            vec /= norm
        return vec

    @staticmethod
    def _stable_hash(text: str) -> int:
        """跨进程确定性的 FNV-1a 32 位哈希函数（替代受 PYTHONHASHSEED 影响的内置 hash）。"""
        h = 2166136261
        for b in text.encode("utf-8"):
            h ^= b
            h = (h * 16777619) & 0xFFFFFFFF
        return h
