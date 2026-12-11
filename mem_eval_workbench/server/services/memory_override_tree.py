"""Declarative method override tree and feature descriptors for the Workbench UI."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

REFERENCE_REVISION = "f70df2a80e16becace3ada391f69440641ee9c76"

R_PREFIX = "retriever.default.params."
F_PREFIX = "fuser.default.params."
E_PREFIX = "evolver.default.params."
Q_PREFIX = "query_parser.default.params."
S_PREFIX = "secondary_scorer.default.params."
FUSION_KEY = "fuser.default.target"


def _setting(
    key: str,
    label: str,
    default: Any,
    help_text: str,
    spec: tuple[float, float] | dict[str, str] | None = None,
) -> dict[str, Any]:
    kind = {bool: "boolean", int: "integer", float: "number", str: "enum"}[type(default)]
    low, high = spec if isinstance(spec, tuple) else (None, None)
    choices = spec if isinstance(spec, dict) else None
    return {
        "key": key,
        "label": label,
        "type": kind,
        "default": default,
        "help": help_text,
        "min": low,
        "max": high,
        "choices": choices,
    }


def _branch(
    title: str,
    *,
    fields: tuple[dict[str, Any], ...] = (),
    children: tuple[dict[str, Any], ...] = (),
    gate: dict[str, Any] | None = None,
    meta: tuple[tuple[str, list[str]] | None, str | None] = (None, None),
) -> dict[str, Any]:
    when, source = meta
    return {
        "title": title,
        "fields": fields,
        "children": children,
        "gate": gate,
        "when": when,
        "source": source,
    }


TREE: tuple[dict[str, Any], ...] = (
    _branch(
        "流程插件",
        fields=(
            _setting(
                "classifier",
                "记忆分类器",
                "keyword",
                "写入前判定记忆类别。",
                {"keyword": "关键词分类", "llm": "LLM 分类"},
            ),
            _setting(
                FUSION_KEY,
                "融合算法",
                "weighted_rrf",
                "选择关键词与向量候选的合并方式。",
                {
                    "weighted_rrf": "加权 RRF",
                    "rrf": "等权 RRF",
                    "score_max": "归一化最大分",
                    "BM25_scored_fuser": "BM25 词法融合",
                },
            ),
        ),
    ),
    _branch(
        "写入与构建",
        children=(
            _branch(
                "原文与索引",
                meta=(None, "jiuwen_memory/ingest/ingestor_impl/simple_ingestor.py"),
                fields=(
                    _setting(
                        "globals.max_unit_chars",
                        "原文预切分上限",
                        8000,
                        "按字符切分过长的输入单元。0 表示关闭预切分。",
                        (0, 1000000),
                    ),
                    _setting(
                        "globals.chunk_size",
                        "索引分块大小",
                        1024,
                        "固定窗口分块器写入索引时使用的字符数。",
                        (1, 65536),
                    ),
                    _setting(
                        "globals.importance_category_prompt_enabled",
                        "重要度分类提示",
                        False,
                        "在 LLM 分类或事实抽取提示中加入重要度类别。",
                    ),
                ),
            ),
            _branch(
                "写入推理",
                gate=_setting("infer", "写入推理", False, "随写入请求同步抽取事实。"),
                meta=(None, "docs/features/api/F02-write-infer-extract.md"),
                children=(
                    _branch(
                        "事实抽取",
                        meta=(None, "jiuwen_memory/construction/extractor_impl/llm_extractor.py"),
                        fields=(
                            _setting(
                                "extractor.default.params.extractor_min_confidence",
                                "抽取置信度下限",
                                0.5,
                                "丢弃置信度低于此值的事实。",
                                (0, 1),
                            ),
                            _setting(
                                "extractor.default.params.extract_batch_size",
                                "单批抽取单元数",
                                10,
                                "一次抽取调用容纳的原始记忆单元数。",
                                (1, 1000),
                            ),
                        ),
                    ),
                    _branch(
                        "去重与合并",
                        meta=(
                            None,
                            "jiuwen_memory/construction/evolver_impl/orchestrating_evolver.py",
                        ),
                        fields=(
                            _setting(
                                "globals.dedup_top_k",
                                "去重候选数",
                                5,
                                "向量去重时最多取回多少个相似候选。",
                                (1, 1000),
                            ),
                            _setting(
                                "globals.dedup_min_similarity",
                                "去重召回相似度下限",
                                0.5,
                                "进入向量去重候选集的最低相似度。",
                                (0, 1),
                            ),
                            _setting(
                                "globals.dedup_tier_filter",
                                "同类别去重",
                                False,
                                "将去重候选限制在相同记忆类别 tier 内。",
                            ),
                            _setting(
                                f"{E_PREFIX}dedup_medium_similarity",
                                "语义判定阈值",
                                0.7,
                                "通常低于此值时新增记忆。",
                                (0, 1),
                            ),
                            _setting(
                                f"{E_PREFIX}dedup_high_similarity",
                                "直接去重阈值",
                                0.9,
                                "达到此值且内容满足重复条件时跳过 LLM 判定。",
                                (0, 1),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    ),
    _branch(
        "查询解析",
        children=(
            _branch(
                "查询清洗",
                gate=_setting(
                    f"{Q_PREFIX}sanitize_enabled",
                    "查询清洗",
                    True,
                    "清理包装元数据、控制字符和多余空白。",
                ),
                meta=(None, "jiuwen_memory/retrieval/query_parser_impl/sanitize.py"),
                fields=(
                    _setting(
                        f"{Q_PREFIX}sanitize_strip_code",
                        "移除代码块",
                        False,
                        "清洗时删除整段 Markdown 围栏代码。",
                    ),
                ),
            ),
            _branch(
                "查询改写",
                gate=_setting("rewrite", "查询改写", False, "调用 rewrite 模型改写查询。"),
                meta=(None, "docs/features/retrieval/F09-query-rewrite.md"),
            ),
        ),
    ),
    _branch(
        "召回与融合",
        children=(
            _branch(
                "候选预算",
                meta=(None, "docs/features/retrieval/F02-retrieval-threshold-topk-design.md"),
                fields=(
                    _setting("cutoff", "检索深度 Top K", 10, "目标返回与评分深度。", (1, 200)),
                    _setting(
                        f"{R_PREFIX}over_fetch_factor",
                        "每路超采样倍数",
                        4,
                        "按 Top K 的倍数扩大每路候选。",
                        (1, 100),
                    ),
                    _setting(
                        f"{R_PREFIX}over_fetch_floor",
                        "每路候选下限",
                        60,
                        "与 Top K × 超采样倍数取较大值。",
                        (1, 10000),
                    ),
                    _setting(
                        f"{R_PREFIX}recall_max",
                        "每路候选上限",
                        200,
                        "限制每路召回数量，0 表示不限。",
                        (0, 10000),
                    ),
                    _setting(
                        f"{R_PREFIX}rerank_max",
                        "复核与精排预算",
                        50,
                        "限定融合后送入复核与精排的候选数。",
                        (1, 10000),
                    ),
                    _setting(
                        "recaller.vector.params.min_similarity",
                        "向量相似度下限",
                        0.0,
                        "正值过滤低于阈值的命中；<= 0 时关闭。",
                        (-1, 1),
                    ),
                ),
            ),
            _branch(
                "通道融合",
                meta=(None, "jiuwen_memory/retrieval/fuser_impl"),
                children=(
                    _branch(
                        "加权 RRF",
                        meta=((FUSION_KEY, ["weighted_rrf"]), None),
                        fields=(
                            _setting(
                                f"{F_PREFIX}fusion_rrf_k",
                                "加权 RRF 平滑常数",
                                20,
                                "值越大，相邻排名的贡献越接近。",
                                (1, 10000),
                            ),
                        ),
                    ),
                    _branch(
                        "等权 RRF",
                        meta=((FUSION_KEY, ["rrf"]), None),
                        fields=(
                            _setting(
                                f"{F_PREFIX}k",
                                "等权 RRF 平滑常数",
                                60,
                                "各通道按倒数排名等权融合。",
                                (1, 10000),
                            ),
                        ),
                    ),
                    _branch(
                        "通道权重",
                        meta=(
                            (FUSION_KEY, ["weighted_rrf", "score_max", "BM25_scored_fuser"]),
                            None,
                        ),
                        fields=(
                            _setting(
                                f"{F_PREFIX}fusion_channel_weights.vector",
                                "向量通道权重",
                                2.0,
                                "向量命中在融合分中的权重。",
                                (0, 100),
                            ),
                            _setting(
                                f"{F_PREFIX}fusion_channel_weights.keyword",
                                "关键词通道权重",
                                1.0,
                                "关键词命中在融合分中的权重。",
                                (0, 100),
                            ),
                        ),
                    ),
                    _branch(
                        "BM25 词法打分",
                        meta=(
                            (FUSION_KEY, ["BM25_scored_fuser"]),
                            "docs/features/retrieval/F07-bm25-scored-fuser.md",
                        ),
                        fields=(
                            _setting(
                                f"{F_PREFIX}bm25_k1",
                                "词频饱和系数 k1",
                                1.2,
                                "调节重复命中同一查询词的增益。",
                                (0.01, 10),
                            ),
                            _setting(
                                f"{F_PREFIX}bm25_b",
                                "长度归一化系数 b",
                                0.75,
                                "1 表示完整应用文档长度校正，0 表示关闭。",
                                (0, 1),
                            ),
                            _setting(
                                f"{F_PREFIX}bm25_lexical_weight",
                                "词法分权重",
                                1.0,
                                "候选并集的 BM25 词法轴权重。",
                                (0, 100),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    ),
    _branch(
        "过滤与排序",
        children=(
            _branch(
                "结果过滤",
                meta=(None, "docs/features/retrieval/F02-retrieval-threshold-topk-design.md"),
                fields=(
                    _setting(
                        f"{R_PREFIX}min_score_ratio_uncalibrated",
                        "未精排相对阈值",
                        0.0,
                        "未精排时按最高正分比例筛选。",
                        (0, 1),
                    ),
                    _setting(
                        f"{R_PREFIX}min_results",
                        "正分结果保底数",
                        0,
                        "阈值过滤后从正分候选回填。",
                        (0, 10000),
                    ),
                ),
            ),
            _branch(
                "词重叠精排",
                gate=_setting(
                    f"{R_PREFIX}rerank_enabled", "词重叠精排", False, "启用本机 overlap 精排。"
                ),
                meta=(None, "jiuwen_memory/common/reranker/reranker_impl/overlap_reranker.py"),
                fields=(
                    _setting(
                        f"{R_PREFIX}min_score", "精排绝对阈值", 0.0, "精排绝对分下限。", (0, 1)
                    ),
                    _setting(
                        f"{R_PREFIX}min_score_ratio",
                        "精排相对阈值",
                        0.0,
                        "精排相对分下限。",
                        (0, 1),
                    ),
                    _setting(
                        f"{R_PREFIX}rerank_max_query_chars",
                        "精排查询字符上限",
                        2000,
                        "截取送入精排器的查询文本。",
                        (1, 100000),
                    ),
                    _setting(
                        f"{R_PREFIX}rerank_max_doc_chars",
                        "精排候选字符上限",
                        4000,
                        "截取送入精排器的候选文本。",
                        (1, 100000),
                    ),
                ),
                children=(
                    _branch(
                        "重要度与时效性排序",
                        gate=_setting(
                            f"{R_PREFIX}secondary_rank_enabled",
                            "次级排序",
                            False,
                            "精排过滤后在相近分数带内重排。",
                        ),
                        meta=(
                            None,
                            "docs/features/retrieval/F11-recency-importance-secondary-rank.md",
                        ),
                        fields=(
                            _setting(
                                f"{S_PREFIX}score_band",
                                "分数带宽",
                                0.05,
                                "可互换顺序的分数范围。",
                                (0, 1),
                            ),
                            _setting(
                                f"{S_PREFIX}importance_weight",
                                "重要度权重",
                                0.5,
                                "重要度权重。",
                                (0, 100),
                            ),
                            _setting(
                                f"{S_PREFIX}recency_weight",
                                "时效性权重",
                                0.5,
                                "时效性权重。",
                                (0, 100),
                            ),
                            _setting(
                                f"{S_PREFIX}recency_tau_days",
                                "时效衰减天数",
                                30.0,
                                "按写入时间计算的半衰期天数。",
                                (0.01, 36500),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    ),
)

FEATURES: tuple[tuple[str, str, str], ...] = (
    (
        "实体属性与 Schema 时间线",
        "需提供实体 Schema、属性抽取器、Schema 演进器和实体索引。",
        "retrieval/F08-schema-temporal-entity.md",
    ),
    (
        "实体关联召回",
        "需在写入时生成实体关联，并在关键词召回端配置实体存储与关联扩展。",
        "retrieval/F06-entity-recall-channel.md",
    ),
    (
        "L0 / L1 分层索引",
        "需写入摘要和要点，同时启用对应索引的构建和召回。",
        "common/F01-memory-layer.md",
    ),
    (
        "TIME 层级树与 Dreaming",
        "需层级演进策略、父子合成器，以及触发周期演进的作业。",
        "construction/F13-dreaming.md",
    ),
    (
        "文档记忆",
        "需文档模式、影子索引和文件后端，由文档读取路径返回内容。",
        "F06-coding-document-memory.md",
    ),
    (
        "经验记忆与技能",
        "需经验抽取、周期整理与经验检索 profile，输入为任务轨迹。",
        "construction/F14-experience-memory-and-skill.md",
    ),
    ("群体记忆", "需团队空间、成员授权和群体抽取输入。", "control/F12-collective-memory.md"),
    (
        "视频与多模态记忆",
        "需媒体输入、对应的 Normalizer、模型和抽取器。",
        "construction/F05-construction-spec-multimodal-design.md",
    ),
)


def iter_settings(nodes: tuple[dict[str, Any], ...]) -> Iterator[dict[str, Any]]:
    """Yield every setting descriptor inside ``TREE``."""
    for node in nodes:
        if node["gate"]:
            yield node["gate"]
        yield from node["fields"]
        yield from iter_settings(node["children"])


TREE_PARAMETERS: dict[str, dict[str, Any]] = {
    field["key"]: field for field in iter_settings(TREE) if "." in field["key"]
}
