"""Method settings supported by the console's daily dialogue evaluation profile."""

from __future__ import annotations

import math
import re
from pathlib import Path

import yaml


REFERENCE_REVISION = "f70df2a80e16becace3ada391f69440641ee9c76"
_ENGINE_CONFIG = yaml.safe_load(
    (Path(__file__).resolve().parents[1] / "configs/console_engines.yml").read_text(encoding="utf8")
)
ENGINES = _ENGINE_CONFIG["engines"]
DEFAULT_ENGINE = _ENGINE_CONFIG["default_engine"]


def validate_engine(engine):
    if not isinstance(engine, str) or engine not in ENGINES:
        raise ValueError("请选择已支持的 Agent Memory 引擎")
    return engine


def apply_engine(memory_api, engine):
    memory_api.setdefault("engine", {})["default"] = {
        "target": validate_engine(engine), "params": dict(_ENGINE_CONFIG["dependencies"]),
    }


def setting(key, label, default, help_text, low=None, high=None, choices=None):
    kind = {bool: "boolean", int: "integer", float: "number", str: "enum"}[type(default)]
    return {"key": key, "label": label, "type": kind, "default": default, "help": help_text,
            "min": low, "max": high, "choices": choices}


def branch(title, *, fields=(), children=(), gate=None, when=None, source=None):
    return {"title": title, "fields": fields, "children": children, "gate": gate,
            "when": when, "source": source}


R = "retriever.default.params."
F = "fuser.default.params."
E = "evolver.default.params."
Q = "query_parser.default.params."
S = "secondary_scorer.default.params."
FUSION = "fuser.default.target"

# The four undotted keys are existing suite/request controls. Dotted keys are relative
# to memory_api. Defaults below describe this kit's profile over the referenced SDK.
TREE = (
    branch("流程插件", fields=(
        setting("classifier", "记忆分类器", "keyword", "写入前判定记忆类别。", choices={"keyword": "关键词分类", "llm": "LLM 分类"}),
        setting(FUSION, "融合算法", "weighted_rrf", "选择关键词与向量候选的合并方式。", choices={
            "weighted_rrf": "加权 RRF", "rrf": "等权 RRF", "score_max": "归一化最大分", "BM25_scored_fuser": "BM25 词法融合"}),
    )),
    branch("写入与构建", children=(
        branch("原文与索引", source="jiuwen_memory/ingest/ingestor_impl/simple_ingestor.py", fields=(
            setting("globals.max_unit_chars", "原文预切分上限", 8000, "按字符切分过长的输入单元。0 表示关闭预切分。", 0, 1000000),
            setting("globals.chunk_size", "索引分块大小", 1024, "固定窗口分块器写入索引时使用的字符数。", 1, 65536),
            setting("globals.importance_category_prompt_enabled", "重要度分类提示", False, "在 LLM 分类或事实抽取提示中加入重要度类别；关键词直写时无此模型步骤。"),
        )),
        branch("写入推理", gate=setting("infer", "写入推理", False, "随写入请求同步抽取事实。"),
               source="docs/features/api/F02-write-infer-extract.md", children=(
            branch("事实抽取", source="jiuwen_memory/construction/extractor_impl/llm_extractor.py", fields=(
                setting("extractor.default.params.extractor_min_confidence", "抽取置信度下限", 0.5, "丢弃置信度低于此值的事实。", 0, 1),
                setting("extractor.default.params.extract_batch_size", "单批抽取单元数", 10, "一次抽取调用容纳的原始记忆单元数。", 1, 1000),
            )),
            branch("去重与合并", source="jiuwen_memory/construction/evolver_impl/orchestrating_evolver.py", fields=(
                setting("globals.dedup_top_k", "去重候选数", 5, "向量去重时最多取回多少个相似候选。", 1, 1000),
                setting("globals.dedup_min_similarity", "去重召回相似度下限", 0.5, "进入向量去重候选集的最低相似度。", 0, 1),
                setting("globals.dedup_tier_filter", "同类别去重", False, "将去重候选限制在相同记忆类别 tier 内。"),
                setting(E+"dedup_medium_similarity", "语义判定阈值", 0.7, "通常低于此值时新增记忆；共享精确标识时仍可进入判定。", 0, 1),
                setting(E+"dedup_high_similarity", "直接去重阈值", 0.9, "达到此值且内容满足重复条件时跳过 LLM 判定。日评适配器默认 0.9。", 0, 1),
            )),
        )),
    )),
    branch("查询解析", children=(
        branch("查询清洗", gate=setting(Q+"sanitize_enabled", "查询清洗", True, "清理包装元数据、控制字符和多余空白。"),
               source="jiuwen_memory/retrieval/query_parser_impl/sanitize.py", fields=(
            setting(Q+"sanitize_strip_code", "移除代码块", False, "清洗时删除整段 Markdown 围栏代码。"),
        )),
        branch("查询改写", gate=setting("rewrite", "查询改写", False, "调用 rewrite 模型，将查询改写为检索文本。"),
               source="docs/features/retrieval/F09-query-rewrite.md"),
    )),
    branch("召回与融合", children=(
        branch("候选预算", source="docs/features/retrieval/F02-retrieval-threshold-topk-design.md", fields=(
            setting("cutoff", "检索深度 Top K", 10, "每题返回和评分的目标深度。", 1, 200),
            setting(R+"over_fetch_factor", "每路超采样倍数", 4, "按 Top K 的倍数扩大每路候选。", 1, 100),
            setting(R+"over_fetch_floor", "每路候选下限", 60, "与 Top K × 超采样倍数取较大值，再应用上限。", 1, 10000),
            setting(R+"recall_max", "每路候选上限", 200, "限制每路召回数量。设为 0 取消上限。", 0, 10000),
            setting(R+"rerank_max", "复核与精排预算", 50, "与 Top K 取较大值，限定融合后用于复核和精排的候选数。", 1, 10000),
            setting("recaller.vector.params.min_similarity", "向量相似度下限", 0.0, "正值过滤低于阈值的命中；小于或等于 0 时关闭过滤。", -1, 1),
        )),
        branch("通道融合", source="jiuwen_memory/retrieval/fuser_impl", children=(
            branch("加权 RRF", when=(FUSION, ["weighted_rrf"]), fields=(
                setting(F+"fusion_rrf_k", "加权 RRF 平滑常数", 20, "值越大，排名相邻的候选贡献越接近。", 1, 10000),
            )),
            branch("等权 RRF", when=(FUSION, ["rrf"]), fields=(
                setting(F+"k", "等权 RRF 平滑常数", 60, "各通道使用相同权重，按倒数排名贡献得分。", 1, 10000),
            )),
            branch("通道权重", when=(FUSION, ["weighted_rrf", "score_max", "BM25_scored_fuser"]), fields=(
                setting(F+"fusion_channel_weights.vector", "向量通道权重", 2.0, "向量命中在融合分中的权重。", 0, 100),
                setting(F+"fusion_channel_weights.keyword", "关键词通道权重", 1.0, "关键词命中在融合分中的权重。", 0, 100),
            )),
            branch("BM25 词法打分", when=(FUSION, ["BM25_scored_fuser"]), source="docs/features/retrieval/F07-bm25-scored-fuser.md", fields=(
                setting(F+"bm25_k1", "词频饱和系数 k1", 1.2, "调节重复命中同一查询词的增益。", 0.01, 10),
                setting(F+"bm25_b", "长度归一化系数 b", 0.75, "1 表示完整应用文档长度校正，0 表示关闭。", 0, 1),
                setting(F+"bm25_lexical_weight", "词法分权重", 1.0, "候选并集的 BM25 词法轴权重。0 表示关闭此轴。", 0, 100),
            )),
        )),
    )),
    branch("过滤与排序", children=(
        branch("结果过滤", source="docs/features/retrieval/F02-retrieval-threshold-topk-design.md", fields=(
            setting(R+"min_score_ratio_uncalibrated", "未精排相对阈值", 0.0, "未取得精排分数时，按最高正分的比例筛选。", 0, 1),
            setting(R+"min_results", "正分结果保底数", 0, "阈值过滤后从正分候选回填，最多回填到 Top K。", 0, 10000),
        )),
        branch("词重叠精排", gate=setting(R+"rerank_enabled", "词重叠精排", False, "启用本机 overlap 排序器，按查询与候选的分词重叠打分。"),
               source="jiuwen_memory/common/reranker/reranker_impl/overlap_reranker.py", fields=(
            setting(R+"min_score", "精排绝对阈值", 0.0, "精排成功后保留分数达到此值的候选。", 0, 1),
            setting(R+"min_score_ratio", "精排相对阈值", 0.0, "精排成功后按最高正分的比例筛选。", 0, 1),
            setting(R+"rerank_max_query_chars", "精排查询字符上限", 2000, "截取送入精排器的查询文本。", 1, 100000),
            setting(R+"rerank_max_doc_chars", "精排候选字符上限", 4000, "截取送入精排器的单条候选文本。", 1, 100000),
        ), children=(
            branch("重要度与时效性排序", gate=setting(R+"secondary_rank_enabled", "次级排序", False, "精排成功且阈值过滤完成后，在相近分数内重排。"),
                   source="docs/features/retrieval/F11-recency-importance-secondary-rank.md", fields=(
                setting(S+"score_band", "分数带宽", 0.05, "限定可以互相交换顺序的相关性分数范围。", 0, 1),
                setting(S+"importance_weight", "重要度权重", 0.5, "带内打分时记忆重要度的权重。", 0, 100),
                setting(S+"recency_weight", "时效性权重", 0.5, "带内打分时记忆新近程度的权重。", 0, 100),
                setting(S+"recency_tau_days", "时效衰减天数", 30.0, "按写入时间计算，经过此天数后时效项降到一半。", 0.01, 36500),
            )),
        )),
    )),
)


def iter_settings(nodes):
    for node in nodes:
        if node["gate"]:
            yield node["gate"]
        yield from node["fields"]
        yield from iter_settings(node["children"])


PARAMETERS = {field["key"]: field for field in iter_settings(TREE) if "." in field["key"]}

# Feature families that require an additional write/read contract or storage profile.
FEATURES = (
    ("实体属性与 Schema 时间线", "需提供实体 Schema、属性抽取器、Schema 演进器和实体索引，检索端还需时间查询计划或自动分支。", "retrieval/F08-schema-temporal-entity.md"),
    ("实体关联召回", "需在写入时生成实体关联，并在关键词召回端配置实体存储与关联扩展。", "retrieval/F06-entity-recall-channel.md"),
    ("L0 / L1 分层索引", "需写入摘要和要点，同时启用对应索引的构建和召回。", "common/F01-memory-layer.md"),
    ("TIME 层级树与 Dreaming", "需层级演进策略、父子合成器，以及触发周期演进的作业。", "construction/F13-dreaming.md"),
    ("文档记忆", "需文档模式、影子索引和文件后端，由文档读取路径返回内容。", "F06-coding-document-memory.md"),
    ("经验记忆与技能", "需经验抽取、周期整理与经验检索 profile，输入为任务轨迹。", "construction/F14-experience-memory-and-skill.md"),
    ("群体记忆", "需团队空间、成员授权和群体抽取输入。", "control/F12-collective-memory.md"),
    ("视频与多模态记忆", "需媒体输入、对应的 Normalizer、模型和抽取器。", "construction/F05-construction-spec-multimodal-design.md"),
)

_COMPONENT_PARAM = re.compile(
    r"(?:retriever\.default|fuser\.default|recaller\.(?:keyword|vector))\.params\.([a-z][a-z0-9_]{0,63})"
)
_WIRING = {
    "keyword_recaller", "vector_recaller", "graph_recaller", "reranker", "secondary_scorer",
    "query_parser", "selector", "fuser", "tokenizer", "discloser", "kv_store", "vector_store",
    "fulltext_store", "fusion_channel_weights",
}


def validate_overrides(values: dict) -> dict:
    if not isinstance(values, dict):
        raise ValueError("自定义参数必须为键值对象")
    result = {}
    for key, value in values.items():
        field = PARAMETERS.get(key)
        if field is None:
            match = _COMPONENT_PARAM.fullmatch(key)
            if (not match or match[1] in _WIRING or
                    set(match[1].split("_")) & {"key", "token", "secret", "password", "path", "url", "uri", "host", "endpoint"}):
                raise ValueError(f"无法通过 KV 配置该路径 {key}")
            if type(value) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", value):
                result[key] = value
            elif type(value) in (bool, int, float) and abs(value) < 1e16 and math.isfinite(value):
                result[key] = value
            else:
                raise ValueError(f"{key} 需要有限数值、布尔值或枚举名称")
        elif field["type"] == "boolean":
            if type(value) is not bool:
                raise ValueError(f'{field["label"]} 需要布尔值')
            result[key] = value
        elif field["type"] == "enum":
            if type(value) is not str or value not in field["choices"]:
                raise ValueError(f'{field["label"]} 不支持此选项')
            result[key] = value
        else:
            low, high = field["min"], field["max"]
            integer = field["type"] == "integer"
            allowed = (int,) if integer else (int, float)
            if type(value) not in allowed or not low <= value <= high:
                raise ValueError(f'{field["label"]} 需要 {low} 至 {high} 之间的{"整数" if integer else "数值"}')
            result[key] = int(value) if integer else float(value)
    low, high = (E+"dedup_medium_similarity", E+"dedup_high_similarity")
    if result.get(low, PARAMETERS[low]["default"]) > result.get(high, PARAMETERS[high]["default"]):
        raise ValueError("语义判定阈值不能高于直接去重阈值")
    return result


def active_overrides(config: dict) -> dict:
    saved = validate_overrides(config["overrides"])
    active = {key: value for key, value in saved.items() if key not in PARAMETERS}

    def visit(nodes):
        for node in nodes:
            if node["when"]:
                key, allowed = node["when"]
                if saved.get(key, PARAMETERS[key]["default"]) not in allowed:
                    continue
            gate = node["gate"]
            if gate:
                key = gate["key"]
                if key in saved:
                    active[key] = saved[key]
                if not saved.get(key, config.get(key, gate["default"])):
                    continue
            for field in node["fields"]:
                key = field["key"]
                if key in saved:
                    active[key] = saved[key]
            visit(node["children"])

    visit(TREE)
    return active


def ensure_secondary_scorer_instance(memory_api: dict) -> None:
    scorers = memory_api.setdefault("secondary_scorer", {})
    instance = scorers.setdefault("default", {})
    if isinstance(instance, str):
        # A target-only shorthand must be expanded before attaching parameters.
        scorers["default"] = instance = {"target": instance}
    instance.setdefault("target", "default")
    instance.setdefault("params", {})


def apply_overrides(memory_api: dict, values: dict) -> None:
    values = validate_overrides(values)
    if any(key.startswith(S) for key in values):
        # The pipeline without an explicit reference builds an anonymous scorer.
        memory_api["retriever"]["default"]["params"]["secondary_scorer"] = "default"
        ensure_secondary_scorer_instance(memory_api)
    if values.get(FUSION) == "BM25_scored_fuser":
        memory_api["fuser"]["default"]["params"]["tokenizer"] = "default"
    for key, value in values.items():
        node = memory_api
        parts = key.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
