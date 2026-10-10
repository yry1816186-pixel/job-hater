"""分层匹配引擎（§8）：

  A. Eligibility Gate   —— 硬性约束，全部来自用户 preset，可配置，透明拒绝
  B. Retrieval/Relevance—— FTS BM25 + 结构化信号，岗位-画像相关性
  C. Personalized Rank  —— 加权维度分，权重/阈值是用户数据而非代码常量
  D. (LLM Deep Review)  —— 可选增强层，由 AI Provider 提供；永远不能推翻 A 层事实

铁律：
- 不预设立场：国企≠更好、专业对口≠优先、薪资高≠更好、应届≠不能投社招——
  这些都是 Gate/维度的用户配置，不是系统价值判断。
- 每个结果必须可解释：结论 + 依据 + 不确定性，三者齐全。
- 同输入同输出：纯函数 + engine_version 版本化，结果可复现可回放。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3

from jobhater import textproc as tp
from jobhater.db.connection import transaction
from jobhater.domain.models import DimensionScore, GateOutcome, JobPosting, MatchOutcome
from jobhater.services.profile import degree_rank

ENGINE_VERSION = "2.3.0"  # 2.2.1 修复批量相关性 BM25 恒空；2.3.0 相关性融合进 skill_match（0.6/0.4 校准）

# ARCH-004/LOG-008：「最近一次匹配」的唯一判定口径——computed_at 打平（同毫秒
# 追加写）时以 id 决胜。latest_for_job 与 jobs 检索排序子查询共同消费，
# 单一定义杜绝双实现口径漂移（旧 MAX(id) 与 computed_at DESC 时钟回拨下会选不同行）。
LATEST_MATCH_ORDER = "computed_at DESC, id DESC"

# 维度默认权重与结论阈值——"数据层默认"而非代码铁律：用户在 preset.weights 可全量覆盖。
DEFAULT_WEIGHTS: dict[str, float] = {
    "skill_match": 0.30,
    "experience_relevance": 0.25,
    "location_fit": 0.15,
    "salary_fit": 0.15,
    "recency": 0.10,
    "feedback": 0.05,
}
DEFAULT_VERDICTS: dict[str, float] = {"strong_recommend": 80, "recommend": 65, "consider": 50}

# 内置技能同义组（数据层种子词表，非代码逻辑）：JD 写法与用户写法不同义时仍能命中。
# 用户在技能上的 aliases 与此并集；此表可在未来版本随 preset 数据下发或由用户扩充。
SKILL_SYNONYM_GROUPS: dict[str, list[str]] = {
    "go": ["golang", "go语言"],
    "python": ["python3", "py3"],
    "java": ["j2ee", "spring", "springboot", "spring boot", "java后端"],
    "javascript": ["js", "es6", "ecmascript"],
    "typescript": ["ts"],
    "react": ["reactjs", "react.js"],
    "vue": ["vuejs", "vue.js"],
    "kubernetes": ["k8s", "容器编排"],
    "docker": ["容器化"],
    "mysql": ["关系型数据库"],
    "redis": ["缓存"],
    "机器学习": ["machine learning", "ml"],
    "深度学习": ["deep learning", "dl"],
    "大模型": ["llm", "大语言模型", "aigc"],
    "nlp": ["自然语言处理", "文本处理"],
    "计算机视觉": ["cv", "image processing", "图像处理"],
    "产品经理": ["pm", "产品策划", "产品设计"],
    "前端": ["frontend", "web前端"],
    "后端": ["backend", "服务端"],
    "测试": ["qa", "质量保证"],
    "运维": ["sre", "devops", "基础设施"],
    "数据分析": ["data analysis", "bi"],
}

# 硬领域词（v1 打磨经验保留）：JD 命中这些词而用户画像完全不含该领域时，
# 词法命中大概率是巧合（如「IC 后端」命中「后端」）——相关维度封顶50并如实说明。
HARD_DOMAIN_WORDS: list[str] = [
    "芯片", "半导体", "集成电路", "fpga", "单片机", "pcb", "硬件工程师", "模电", "数电",
    "机械设计", "模具", "注塑", "焊接", "数控", "工艺工程师",
    "土木", "施工", "结构工程师", "造价",
    "化工", "制药", "药学", "临床",
    "券商", "投行", "注会", "审计",
]

# 城市薪资保守参考线（K/月，数据层默认；低于线=疑似倒挂，仅提示不淘汰——
# 行情因行业而异，最终判断属于用户）。来自公开招聘数据的保守下沿。
CITY_SALARY_FLOOR_K: dict[str, float] = {
    "北京": 15, "上海": 15, "深圳": 14, "广州": 12, "杭州": 12, "南京": 12,
    "苏州": 11, "成都": 10, "武汉": 10, "西安": 9, "长沙": 9, "合肥": 9,
    "重庆": 9, "天津": 10, "宁波": 10, "无锡": 10, "佛山": 9, "东莞": 9,
    "厦门": 9, "青岛": 9, "济南": 8, "郑州": 8, "沈阳": 7, "大连": 8, "哈尔滨": 6,
}

# 反馈事件的排序影响（数据驱动，可查看可重置）。惩罚默认强于奖励（机会成本不对称）。
FEEDBACK_WEIGHTS: dict[str, float] = {
    "interested": 1.0,
    "not_interested": -1.5,
    "too_far": -1.0,
    "low_pay": -1.0,
    "bad_industry": -1.5,
    "bad_company": -2.0,
    "skill_mismatch": -1.0,
    "applied": 0.5,
    "rejected": -0.5,
    "got_interview": 1.0,
    "got_offer": 1.0,
}

_GRAD_YEAR_RE_STR = r"(20\d{2})\s*届"


def _job_text(job: JobPosting) -> str:
    parts = [
        job.title, job.employer_name, job.department or "", job.description or "",
        job.responsibilities or "", " ".join(job.keywords), job.city or "",
        job.experience_required_text or "",
    ]
    return " ".join(p for p in parts if p).lower()


# ========== A. Eligibility Gates ==========


def _add(out: list[GateOutcome], code: str, passed: bool, detail: str) -> None:
    out.append(GateOutcome(code=code, passed=passed, detail=detail))


def _gate_recruitment(job, preset, out: list[GateOutcome]) -> None:
    """招聘批次类型（unknown 不淘汰——数据不足不是候选人的错，标注不确定性）。"""
    if not preset.employment_types:
        return
    rt = job.recruitment_type.value
    if rt == "unknown":
        _add(out, "recruitment_type", True, "信源未提供批次类型，无法核验（不淘汰，建议人工确认）")
    elif rt not in preset.employment_types:
        _add(out, "recruitment_type", False, f"岗位为 {rt}，偏好为 {preset.employment_types}")
    else:
        _add(out, "recruitment_type", True, f"批次类型 {rt} 符合偏好")


def _gate_experience(job, preset, out: list[GateOutcome]) -> None:
    """经验年限（岗位要求超出偏好上限 → 淘汰；有要求但在范围内 → 通过并标注）。"""
    if (
        preset.max_experience_years_required is not None
        and job.experience_required_min is not None
        and job.experience_required_min > preset.max_experience_years_required
    ):
        _add(
            out, "experience_over_max", False,
            f"岗位要求 ≥{job.experience_required_min:g} 年经验，"
            f"偏好上限 {preset.max_experience_years_required:g} 年",
        )
    elif job.experience_required_min is not None:
        _add(out, "experience_over_max", True,
             f"岗位要求 ≥{job.experience_required_min:g} 年经验，在可接受范围")


def _gate_education(job, profile_view: dict, out: list[GateOutcome]) -> None:
    """学历（双方都可判定时才硬判；缺数据 → 通过+不确定性）。"""
    job_edu = degree_rank(job.education_required)
    my_edu = max(
        (degree_rank(e.get("degree")) or 0 for e in profile_view.get("educations", [])),
        default=0,
    )
    if job_edu is None:
        return
    if my_edu == 0:
        _add(out, "education", True, "岗位要求学历但画像未填学历，无法核验（不淘汰，建议补全画像）")
    elif job_edu > my_edu:
        _add(out, "education", False,
             f"岗位要求 {job.education_required}，画像最高学历不足（gate 可在偏好中关闭）")
    else:
        _add(out, "education", True, "学历满足要求")


def _city_hit(city: str, target_cities) -> bool:
    """城市双向包含匹配（「北京」↔「北京市朝阳区」这类写法差异）。"""
    return any(c and (c in city or city and city in c) for c in target_cities)


def _gate_city(job, preset, gates_cfg: dict, out: list[GateOutcome]) -> None:
    """城市/远程（含「放行未知城市」偏好与远程偏好两道软通道）。"""
    if not preset.target_cities:
        return
    city = job.city or ""
    if _city_hit(city, preset.target_cities):
        _add(out, "city", True, f"{city} 在目标城市 {preset.target_cities} 内")
    elif job.work_mode.value == "remote" and preset.remote_ok:
        _add(out, "city", True, "岗位支持远程，符合远程偏好")
    elif not city and gates_cfg.get("accept_unknown_city"):
        # 与「数据不足不是候选人的错」原则对齐（同 accept_incomplete_salary）：
        # 信源没给城市 ≠ 岗位不在目标城市。放行但如实标注，详情页人工确认。
        _add(out, "city", True, "城市未知（偏好已开启放行未知城市）——建议人工核实工作地点")
    else:
        _add(out, "city", False, f"{city or '城市未知'} 不在目标城市 {preset.target_cities} 内")


def _gate_salary(job, preset, out: list[GateOutcome]) -> None:
    """薪资底线（未标注时的放行语义由 accept_incomplete_salary 决定）。"""
    if preset.salary_min_k is None:
        return
    if job.salary_max_k is None:
        if not preset.accept_incomplete_salary:
            _add(out, "salary_floor", False, "薪资未标注且偏好要求明确薪资")
        else:
            _add(out, "salary_floor", True, "薪资未标注（按偏好放行，面试前需确认）")
    elif job.salary_max_k < preset.salary_min_k:
        _add(out, "salary_floor", False,
             f"薪资上限 {job.salary_max_k:g}K 低于底线 {preset.salary_min_k:g}K")
    else:
        _add(out, "salary_floor", True,
             f"薪资上限 {job.salary_max_k:g}K ≥ 底线 {preset.salary_min_k:g}K")


def _gate_exclusions(job, preset, text: str, gates_cfg: dict, out: list[GateOutcome]) -> None:
    """排除项（企业/关键词）+ 可选 Gate（猎头/外包，默认关）+ 过期。"""
    if any(tp.norm_key(e) == tp.norm_key(job.employer_name) for e in preset.exclude_employers):
        _add(out, "excluded_employer", False, f"{job.employer_name} 在排除企业名单中")
    if preset.exclude_keywords:
        hits = tp.hit_words(text, preset.exclude_keywords)
        if hits:
            _add(out, "excluded_keyword", False, f"命中排除关键词：{hits[:5]}")

    flags = (job.extras or {}).get("flags", {})
    if gates_cfg.get("exclude_headhunter") and flags.get("headhunter_signal"):
        _add(out, "headhunter", False, "检测到猎头/RPO 信号")
    if gates_cfg.get("exclude_outsourcing") and flags.get("outsourcing_signal"):
        _add(out, "outsourcing", False, "检测到外包/驻场信号")
    if job.status.value == "expired":
        _add(out, "expired", False, "岗位已过截止日期")
    elif gates_cfg.get("exclude_expired") is False:
        pass  # 用户显式关闭过期 gate 时，过期岗位仍参与（详情页仍会展示过期状态）


def _gate_graduation(job, preset, text: str, out: list[GateOutcome]) -> None:
    """毕业年份（校招定向批次：JD 明确写了届数且与用户不符 → 淘汰）。"""
    if not (preset.graduation_year and job.recruitment_type.value == "campus"):
        return
    years = {int(y) for y in re.findall(_GRAD_YEAR_RE_STR, text)}
    if years and preset.graduation_year not in years:
        _add(out, "graduation_year", False,
             f"岗位面向 {sorted(years)} 届，与你的 {preset.graduation_year} 届不符")


def eligibility_gates(
    job: JobPosting,
    profile_view: dict,
    preset,
) -> list[GateOutcome]:
    """逐条评估硬性 Gate。passed=False 即淘汰；全部结论（含通过）都保留供展示。"""
    out: list[GateOutcome] = []
    text = _job_text(job)
    gates_cfg: dict = preset.gates or {}
    _gate_recruitment(job, preset, out)
    _gate_experience(job, preset, out)
    _gate_education(job, profile_view, out)
    _gate_city(job, preset, gates_cfg, out)
    _gate_salary(job, preset, out)
    _gate_exclusions(job, preset, text, gates_cfg, out)
    _gate_graduation(job, preset, text, out)
    return out


# ========== B. Relevance（检索信号） ==========


def _bm25_scores(
    con: sqlite3.Connection, terms: list[str], limit: int = 500
) -> dict[int, float]:
    """对 FTS 查询返回 {rowid: 归一化 bm25 信号 0-100}。无词项时返回空。

    joiner=" OR "：terms 是多路同义信号（目标角色+核心技能），命中任一即参与排序；
    AND 语义下没有任何文档能同时满足全部词组，恒空集（v2.1.0 及之前的相关性恒 None bug）。
    """
    expr = tp.fts_query(terms, joiner=" OR ")
    if not expr.strip():
        return {}
    try:
        rows = con.execute(
            "SELECT rowid, rank FROM job_postings_fts WHERE job_postings_fts MATCH ? "
            "ORDER BY rank LIMIT ?",
            (expr, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    if not rows:
        return {}
    # fts5 rank = -bm25（越小越相关）。转正后按最大值归一。
    raw = {r["rowid"]: -r["rank"] for r in rows}
    mx = max(raw.values())
    if mx <= 0:
        return {k: 0.0 for k in raw}
    return {k: 100.0 * v / mx for k, v in raw.items()}


# ========== C. 维度评分 ==========


def _core_skills(profile_view: dict, top: int = 10) -> list[dict]:
    skills = list(profile_view.get("skills", []))
    skills.sort(key=lambda s: (s.get("level") or 0, s.get("years") or 0), reverse=True)
    return skills[:top]


def _match_words_for_skill(skill: dict) -> list[str]:
    """技能的匹配词集 = 名称 + 用户别名 + 内置同义组（并集，去重）。"""
    name = str(skill["name"])
    words: list[str] = [name] + [str(a) for a in (skill.get("aliases") or [])]
    lowered = {w.lower() for w in words}
    for key, members in SKILL_SYNONYM_GROUPS.items():
        group = {key.lower(), *(m.lower() for m in members)}
        if lowered & group:
            for w in [key, *members]:
                if w.lower() not in lowered:
                    words.append(w)
                    lowered.add(w.lower())
    return words


def _profile_vocab(profile_view: dict) -> list[str]:
    """用户画像全部词面（技能/别名/经历/项目标签）——判断 JD 领域是否真属于用户。"""
    vocab: set[str] = set()
    for s in profile_view.get("skills", []):
        for w in _match_words_for_skill(s):
            vocab.add(w.lower())
    for e in profile_view.get("experiences", []) + profile_view.get("projects", []):
        vocab.update(t.lower() for t in (e.get("tags") or []))
        if e.get("title"):
            vocab.add(str(e["title"]).lower())
        if e.get("description"):
            vocab.add(str(e["description"]).lower())
    return list(vocab)


def _token_cosine(a: str, b: str) -> float:
    """分词后词频向量的余弦相似度（本地无依赖的语义粗检）。"""
    from collections import Counter

    ca = Counter(tp.tokenize_for_fts(a).split())
    cb = Counter(tp.tokenize_for_fts(b).split())
    if not ca or not cb:
        return 0.0
    dot = sum(n * cb.get(t, 0) for t, n in ca.items())
    na = sum(n * n for n in ca.values()) ** 0.5
    nb = sum(n * n for n in cb.values()) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def _dim_skill(job_text, core, evidence) -> DimensionScore:
    """skill_match：核心技能在 JD 中的覆盖（词法部分；融合/封顶由调用方追加）。"""
    matched, missing = [], []
    for s in core:
        words = _match_words_for_skill(s)
        if tp.hit_words(job_text, words):
            matched.append(s["name"])
        else:
            missing.append(s["name"])
    evidence["matched_skills"] = matched
    evidence["unmatched_core_skills"] = missing
    if not matched:
        return DimensionScore(
            score=30, reasons=[f"核心技能无一出现在 JD（缺口：{missing[:6]}）"],
            uncertainty=None,
        )
    score = round(100 * len(matched) / len(core))
    score = max(score, 30)  # 有命中时保底30，避免长尾技能稀释
    return DimensionScore(
        score=score,
        reasons=[f"核心技能命中 {len(matched)}/{len(core)}：{matched[:8]}"],
    )


def _blend_relevance(base: DimensionScore, relevance: float) -> DimensionScore:
    """相关性融合（2.3.0 校准）：词法命中是精确但稀疏的信号（JD 标题往往
    不写全技能栈），BM25 是稠密但含噪的信号（标题+正文词面重叠）。
    0.6/0.4 让两者互相牵制：BM25 高但词法 0 → 不超过 40+30×0.6；
    词法命中但 BM25 低（词面巧合）→ 被拉回。避免任何单一信号独大。"""
    lexical = base.score
    blended = round(0.6 * lexical + 0.4 * relevance)
    return DimensionScore(
        score=blended,
        reasons=[
            *base.reasons,
            f"检索相关性(BM25归一) {relevance:.0f}/100",
            f"校准：词法{lexical}×0.6 + 相关性{relevance:.0f}×0.4 = {blended}",
        ],
        uncertainty=base.uncertainty,
    )


def _cap_hard_domain(base: DimensionScore, hard_hits) -> DimensionScore:
    """硬领域封顶：JD 命中硬领域词而画像不含该领域 → 词法命中疑似巧合，封顶50。"""
    return DimensionScore(
        score=min(base.score, 50),
        reasons=base.reasons + [
            f"JD 命中硬领域词 {hard_hits[:4]} 而画像不含该领域，词法命中疑似巧合，封顶50"
        ],
        uncertainty=base.uncertainty or "疑似领域错位，建议人工复核",
    )


def _experience_tags(profile_view: dict) -> set[str]:
    """经历/项目的标签与职位名（小写）。"""
    tags: set[str] = set()
    for e in profile_view.get("experiences", []):
        tags.update(t.lower() for t in (e.get("tags") or []))
        if e.get("title"):
            tags.add(str(e["title"]).lower())
    for p in profile_view.get("projects", []):
        tags.update(t.lower() for t in (p.get("tags") or []))
    return tags


def _exp_score(tag_hits: list, tag_list: list, role_hits: list, hard_domain_cap,
               hard_hits) -> tuple[int, list[str], str | None]:
    """experience_relevance 的分数/依据/不确定性计算。"""
    denom = max(len(tag_list), 1)
    score = round(100 * len(tag_hits) / denom)
    score = max(score, 20)
    if role_hits:
        score = min(100, score + 20)
    reasons = []
    if tag_hits:
        reasons.append(f"经历/项目标签命中 {len(tag_hits)}/{len(tag_list)}：{tag_hits[:6]}")
    if role_hits:
        reasons.append(f"目标角色信号：{role_hits[:3]}")
    if not reasons:
        reasons.append("画像经历标签与 JD 无直接交集")
    uncertainty = None
    if hard_domain_cap:
        score = min(score, 50)
        reasons.append(f"硬领域词 {hard_hits[:4]} 不属于画像领域，命中按巧合处理，封顶50")
        uncertainty = "疑似领域错位，建议人工复核"
    return score, reasons, uncertainty


def _dim_experience(job, job_text, profile_view, preset,
                    hard_domain_cap, hard_hits, evidence) -> DimensionScore:
    """experience_relevance：经历/项目标签与目标角色。"""
    role_hits = [
        role for role in preset.target_roles or []
        if role.lower() in job_text or tp.title_similarity(role, job.title) >= 0.3
    ]
    tag_list = sorted(_experience_tags(profile_view))
    tag_hits = [t for t in tag_list if t and t in job_text]
    if not tag_list and not preset.target_roles:
        return DimensionScore(
            score=50, reasons=["画像无经历标签且偏好无目标角色，按中性分50"],
            uncertainty="经历信号缺失",
        )
    score, reasons, uncertainty = _exp_score(tag_hits, tag_list, role_hits,
                                             hard_domain_cap, hard_hits)
    evidence["tag_hits"] = tag_hits
    evidence["role_hits"] = role_hits
    return DimensionScore(score=score, reasons=reasons, uncertainty=uncertainty)


def _cross_check_conflict(dims: dict, core, vocab_blob: str, job_text: str, evidence) -> None:
    """词法-语义交叉校验（防关键词堆砌）：skill 分高但整体文本相关性极低 → 提示人工复核。"""
    profile_text = " ".join(
        [*(s["name"] for s in core), *vocab_blob.split()[:200]]
    )
    cos = _token_cosine(job_text, profile_text) if core else 0.0
    if (
        dims["skill_match"].score is not None
        and dims["skill_match"].score >= 65
        and cos < 0.12
    ):
        evidence["lexical_semantic_conflict"] = round(cos, 3)
        dims["skill_match"].reasons.append(
            f"整体文本相关性仅 {cos:.0%}（词面命中高但语境不相似），疑似关键词堆砌/领域错位"
        )
        dims["skill_match"].uncertainty = (
            (dims["skill_match"].uncertainty + "；" if dims["skill_match"].uncertainty else "")
            + "词法与语义信号冲突"
        )


def _dim_location(job, preset) -> DimensionScore:
    """location_fit：目标城市命中/远程/未知三分。"""
    if not preset.target_cities:
        return DimensionScore(score=60, reasons=["未设置目标城市，按中性分60"])
    city = job.city or ""
    if any(c in city or (city and city in c) for c in preset.target_cities):
        return DimensionScore(score=100, reasons=[f"{city} 在目标城市内"])
    if job.work_mode.value == "remote" and preset.remote_ok:
        return DimensionScore(score=90, reasons=["支持远程"])
    if city:
        return DimensionScore(score=30, reasons=[f"{city} 不在目标城市内"])
    return DimensionScore(score=60, reasons=["城市未知"], uncertainty="地点数据缺失")


def _dim_salary(job, preset, evidence) -> DimensionScore:
    """salary_fit：期望比对 + 城市行情倒挂提示（数据参考线，非淘汰）。"""
    if preset.salary_min_k is None:
        dim = DimensionScore(score=60, reasons=["未设置薪资期望，按中性分60"])
    elif job.salary_max_k is None:
        dim = DimensionScore(
            score=60, reasons=["薪资未标注"], uncertainty="薪资数据缺失，面试前确认"
        )
    elif job.salary_max_k >= preset.salary_min_k:
        dim = DimensionScore(
            score=100,
            reasons=[f"上限 {job.salary_max_k:g}K ≥ 期望 {preset.salary_min_k:g}K"],
        )
    else:
        ratio = job.salary_max_k / preset.salary_min_k
        dim = DimensionScore(
            score=round(60 * ratio),
            reasons=[f"上限 {job.salary_max_k:g}K < 期望 {preset.salary_min_k:g}K，按比例给分"],
        )
    _flag_salary_inversion(job, dim, evidence)
    return dim


def _flag_salary_inversion(job, dim: DimensionScore, evidence) -> None:
    """达到用户底线但显著低于城市保守参考线 → 追加倒挂提示（行情因行业而异，仅供参考）。"""
    if job.salary_max_k is None or not job.city:
        return
    floor = CITY_SALARY_FLOOR_K.get((job.city or "").strip()[:2])
    if floor is not None and job.salary_max_k < floor:
        dim.reasons.append(
            f"疑似薪资倒挂：{job.city} 保守参考线约 {floor:g}K/月，本岗上限 {job.salary_max_k:g}K"
            "（行情因行业而异，仅供参考）"
        )
        evidence["salary_inversion"] = {
            "city": job.city, "job_max_k": job.salary_max_k, "city_reference_k": floor,
        }


def _dim_recency(job) -> DimensionScore:
    """recency：发布时间分档。
    黄金集 recency-stale-job 抓出的存量bug：原实现用 ref[:10].isdigit() 做日期守卫，
    但 ISO 日期含连字符恒为 False → 一切带日期岗位都被判「发布时间未知」。
    修复：直接尝试 fromisoformat 解析（合法日期才计天数）。"""
    ref = job.published_at or job.last_seen_at
    days = None
    if ref:
        try:
            days = (dt.date.today() - dt.date.fromisoformat(ref[:10])).days
        except ValueError:
            days = None
    if days is None:
        return DimensionScore(score=50, reasons=["发布时间未知"], uncertainty="时效数据缺失")
    if days <= 7:
        return DimensionScore(score=100, reasons=[f"{days} 天内发布"])
    if days <= 30:
        return DimensionScore(score=round(100 - (days - 7) * (30 / 23)), reasons=[f"{days} 天前发布"])
    if days <= 90:
        return DimensionScore(score=round(70 - (days - 30) * (30 / 60)), reasons=[f"{days} 天前发布"])
    return DimensionScore(score=20, reasons=[f"{days} 天前发布，信息可能过时"])


def _dim_feedback(employer_feedback_sum: float | None) -> DimensionScore:
    """feedback：历史反馈净分（±20 截断 × 2.5 映射到 0-100 区间内偏移）。"""
    if employer_feedback_sum is None:
        return DimensionScore(score=50, reasons=["暂无对该雇主的反馈记录"])
    adj = max(-20.0, min(20.0, employer_feedback_sum)) * 2.5
    return DimensionScore(
        score=round(50 + adj),
        reasons=[f"历史反馈净分 {employer_feedback_sum:+g}（可查看可重置）"],
    )


def dimension_scores(
    job: JobPosting,
    profile_view: dict,
    preset,
    relevance: float | None,
    employer_feedback_sum: float | None,
) -> tuple[dict[str, DimensionScore], dict]:
    """返回 (维度分, 匹配证据)。每个维度：分数+依据+不确定性。"""
    text = _job_text(job)
    dims: dict[str, DimensionScore] = {}
    evidence: dict = {}

    # 硬领域巧合检测（v1 防误报机制保留）：JD 命中硬领域词而画像全无该领域词面
    vocab = _profile_vocab(profile_view)
    vocab_blob = " ".join(vocab)
    hard_hits = [w for w in HARD_DOMAIN_WORDS if w in text and w not in vocab_blob]
    hard_domain_cap = len(hard_hits) >= 2

    # --- skill_match：核心技能在 JD 中的覆盖 ---
    core = _core_skills(profile_view)
    if not core:
        dims["skill_match"] = DimensionScore(
            score=50, reasons=["画像未填技能，按中性分50"], uncertainty="画像技能缺失"
        )
    else:
        dims["skill_match"] = _dim_skill(text, core, evidence)
        if relevance is not None:
            dims["skill_match"] = _blend_relevance(dims["skill_match"], relevance)
        if hard_domain_cap:
            dims["skill_match"] = _cap_hard_domain(dims["skill_match"], hard_hits)
            evidence["hard_domain_flag"] = hard_hits[:6]

    # --- experience_relevance：经历/项目标签与目标角色 ---
    dims["experience_relevance"] = _dim_experience(
        job, text, profile_view, preset, hard_domain_cap, hard_hits, evidence
    )

    # 词法-语义交叉校验（防关键词堆砌）
    _cross_check_conflict(dims, core, vocab_blob, text, evidence)

    dims["location_fit"] = _dim_location(job, preset)
    dims["salary_fit"] = _dim_salary(job, preset, evidence)
    dims["recency"] = _dim_recency(job)
    dims["feedback"] = _dim_feedback(employer_feedback_sum)
    return dims, evidence


def combine(
    dims: dict[str, DimensionScore], weights_cfg: dict
) -> tuple[float | None, str | None]:
    """加权合成总分与结论。权重缺失的维度不参与（而不是按0分惩罚）。"""
    weights = {**DEFAULT_WEIGHTS, **(weights_cfg or {})}
    used = {k: v for k, v in weights.items() if k in dims and isinstance(v, (int, float)) and v != 0}
    if not used:
        return None, None
    total_w = sum(used.values())
    total = sum(dims[k].score * w for k, w in used.items()) / total_w
    verdicts = {**DEFAULT_VERDICTS, **(weights_cfg or {}).get("verdicts", {})}
    if total >= verdicts.get("strong_recommend", 80):
        label = "强烈推荐"
    elif total >= verdicts.get("recommend", 65):
        label = "推荐"
    elif total >= verdicts.get("consider", 50):
        label = "可考虑"
    else:
        label = "暂缓"
    return round(total, 1), label


# ========== 服务封装（持久化 + 批量） ==========

_MATCH_INSERT_SQL = """INSERT INTO match_results (
     id, job_id, profile_id, preset_id, engine_version, eligible,
     gate_reasons_json, relevance_score, rank_score, verdict,
     dims_json, evidence_json, needs_review
   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"""


class MatchService:
    def __init__(self, con: sqlite3.Connection) -> None:
        self.con = con

    def evaluate(
        self,
        job: JobPosting,
        profile_view: dict,
        preset,
        *,
        relevance: float | None = None,
        feedback_sum: float | None = None,
    ) -> MatchOutcome:
        gates = eligibility_gates(job, profile_view, preset)
        eligible = all(g.passed for g in gates)
        dims, evidence = dimension_scores(job, profile_view, preset, relevance, feedback_sum)
        rank_score, verdict = combine(dims, preset.weights or {})
        uncertainty_count = sum(1 for d in dims.values() if d.uncertainty)
        needs_review = (
            uncertainty_count >= 2
            or bool((job.extras or {}).get("near_dup_of"))
        )
        rel = None if relevance is None else round(relevance, 1)
        return MatchOutcome(
            job_id=job.id,
            profile_id=profile_view["profile"]["id"],
            preset_id=getattr(preset, "id", None),
            engine_version=ENGINE_VERSION,
            eligible=eligible,
            gate_reasons=gates,
            relevance_score=rel,
            rank_score=rank_score,
            verdict=verdict if eligible else "不符合硬性条件",
            dims=dims,
            evidence=evidence,
            needs_review=needs_review,
        )

    def _row_for(self, outcome: MatchOutcome) -> tuple:
        return (
            f"mt_{outcome.job_id}_{outcome.profile_id}_{dt.datetime.now(dt.timezone.utc).strftime('%H%M%S%f')}",
            outcome.job_id, outcome.profile_id, outcome.preset_id,
            outcome.engine_version, outcome.eligible,
            json.dumps([g.model_dump() for g in outcome.gate_reasons], ensure_ascii=False),
            outcome.relevance_score, outcome.rank_score, outcome.verdict,
            json.dumps({k: v.model_dump() for k, v in outcome.dims.items()}, ensure_ascii=False),
            json.dumps(outcome.evidence, ensure_ascii=False),
            outcome.needs_review,
        )

    def persist(self, outcome: MatchOutcome) -> None:
        with transaction(self.con):
            self.con.execute(_MATCH_INSERT_SQL, self._row_for(outcome))

    def persist_many(self, outcomes: list[MatchOutcome]) -> None:
        """批量持久化：单事务 executemany（万级岗位从逐岗独立事务合并为一次提交）。"""
        if not outcomes:
            return
        with transaction(self.con):
            self.con.executemany(_MATCH_INSERT_SQL, [self._row_for(o) for o in outcomes])

    def rank_jobs(
        self,
        profile_view: dict,
        preset,
        jobs: list[JobPosting],
    ) -> list[MatchOutcome]:
        """批量评估 + 持久化，按（eligible 优先、rank_score 降序）返回。"""
        # 反馈聚合：employer_name → 净分
        profile_id = profile_view["profile"]["id"]
        fb_rows = self.con.execute(
            """SELECT j.employer_name AS name, f.kind AS kind FROM feedback_events f
                 JOIN job_postings j ON j.id = f.job_id
                 WHERE f.profile_id=? AND j.employer_name != ''""",
            (profile_id,),
        ).fetchall()
        fb_by_employer: dict[str, float] = {}
        for r in fb_rows:
            fb_by_employer[r["name"]] = (
                fb_by_employer.get(r["name"], 0.0) + FEEDBACK_WEIGHTS.get(r["kind"], 0.0)
            )
        # BM25 相关性（一次查询批量取）
        terms = list(preset.target_roles or []) + [
            s["name"] for s in _core_skills(profile_view)
        ]
        bm25 = _bm25_scores(self.con, terms, limit=2000)
        rowid_by_id = {
            r["id"]: r["rowid"]
            for r in self.con.execute("SELECT id, rowid FROM job_postings").fetchall()
        }
        outcomes = [
            self.evaluate(
                job, profile_view, preset,
                relevance=bm25.get(rowid_by_id.get(job.id, -1)),
                feedback_sum=fb_by_employer.get(job.employer_name),
            )
            for job in jobs
        ]
        self.persist_many(outcomes)
        # 合格优先 → rank 降序 → 检索相关性降序（rank 打平时的决胜信号）→ 稳定保序
        outcomes.sort(
            key=lambda o: (
                not o.eligible,
                -(o.rank_score or 0),
                -(o.relevance_score or 0),
            )
        )
        return outcomes

    def latest_for_job(self, job_id: str, profile_id: str) -> MatchOutcome | None:
        row = self.con.execute(
            f"""SELECT * FROM match_results WHERE job_id=? AND profile_id=?
                 AND engine_version=? ORDER BY {LATEST_MATCH_ORDER} LIMIT 1""",
            (job_id, profile_id, ENGINE_VERSION),
        ).fetchone()
        if not row:
            return None
        return MatchOutcome(
            job_id=row["job_id"], profile_id=row["profile_id"], preset_id=row["preset_id"],
            engine_version=row["engine_version"], eligible=bool(row["eligible"]),
            gate_reasons=[GateOutcome(**g) for g in json.loads(row["gate_reasons_json"])],
            relevance_score=row["relevance_score"], rank_score=row["rank_score"],
            verdict=row["verdict"],
            dims={k: DimensionScore(**v) for k, v in json.loads(row["dims_json"]).items()},
            evidence=json.loads(row["evidence_json"]),
            needs_review=bool(row["needs_review"]),
        )
