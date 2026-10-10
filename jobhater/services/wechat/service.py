"""微信数据源编排：检测 → 密钥 → 解密 → 解析 → 招聘识别 → 导入。

运行模型：
- ``start_scan`` 在后台线程执行全流程（避免 HTTP 请求超时）；
- 前端轮询 ``status()`` 拿阶段进度（detect/decrypt/parse/analyze/done/failed）；
- 结果（含每条命中及其证据、来源会话与时间）缓存为 JSON；
- ``import_hits`` 把选中命中经 ``JobService.ingest`` 走项目统一入库链
  （去重/规范化/FTS 一致），source_id 固定 ``wechat``。

隐私边界：
- 密钥仅在内存中使用，绝不持久化；
- 解密产物在扫描收尾（done/failed/异常兜底）自动删除（BC-003/SEC-003）——
  结果已固化于 scan_result.json（只含命中字段+证据链），明文整库不驻留磁盘；
  ``purge()`` 保留为用户显式兜底入口；
- 分析只保留命中消息的必要字段（会话名/发送者/时间/正文），不做全量聊天导出。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jobhater import config
from jobhater.metrics import wechat_scan_duration_seconds
from jobhater.services.wechat import parser as wx_parser
from jobhater.services.wechat import recruit as wx_recruit
from jobhater.services.wechat.article_fetch import collect_urls, fetch_articles
from jobhater.services.wechat.decrypt import decrypt_database, verify_key
from jobhater.services.wechat.detect import WeChatAccount
from jobhater.services.wechat.detect import detect as detect_env
from jobhater.services.wechat.keyring_scan import find_key
from jobhater.services.wechat.ocr import run_ocr

# 同发送者在同一会话内的消息合并窗口（秒）：拆成多条发的 JD 能拼回整体
BURST_WINDOW_S = 180
MIN_CONFIDENCE = 0.35


def hit_id_for(hit: dict) -> str:
    """内容寻址稳定键（BC-006）：sha1(talker|create_time|title|company[:60])[:16]。

    取代「过滤后列表的枚举序号」作为导入选择键——序号在两端过滤参数差异或
    结果刷新时即刻漂移导错行；内容键与 ingest 去重链的内容指纹同模式，跨刷新稳定。
    """
    basis = "|".join((
        str(hit.get("talker") or ""),
        str(hit.get("create_time") or ""),
        str(hit.get("title") or ""),
        str(hit.get("company") or "")[:60],
    ))
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]


def _want_dbs(account: WeChatAccount) -> list[tuple[str, Path]]:
    """待解密库清单（消息+公众号+联系人），附类别标签。"""
    return (
        [("message", p) for p in account.message_dbs]
        + [("biz", p) for p in account.biz_dbs]
        + [("contact", p) for p in account.contact_dbs]
    )


def _partition_decrypted(decrypted: dict[str, Path]) -> tuple[list[Path], list[Path]]:
    """解密产物按类别分区：。"""
    contact_dbs = [p for name, p in decrypted.items() if name.startswith("contact")]
    message_dbs = [p for name, p in decrypted.items() if name.startswith("message")]
    return contact_dbs, message_dbs


def _best_link_index(hits: list[dict]) -> dict[str, int]:
    """「链接 xxx」投递方式的 URL → 该 URL 下置信度最高 hit 的下标。"""
    best_by_url: dict[str, int] = {}
    for i, h in enumerate(hits):
        am = h.get("apply_method") or ""
        if am.startswith("链接 "):
            u = am[3:].strip()
            if u not in best_by_url or hits[best_by_url[u]].get("confidence", 0) < h.get("confidence", 0):
                best_by_url[u] = i
    return best_by_url


def _merge_article(hits: list[dict], idx: int | None, url: str, art) -> None:
    """单篇文章与既有 hit 的融合：更优则回填字段；无对应 hit 则新增一条。"""
    ah = wx_recruit.analyze((art.title or "") + "\n" + art.text)
    if not ah or ah.confidence < 0.5:
        return
    if idx is None:
        hits.append({
            **ah.to_dict(),
            "talker": "article_fetch",
            "talker_name": "文章正文（公众号深挖）",
            "sender_name": "",
            "create_time": 0,
            "time_str": "",
            "source_text": art.text[:4000],
            "merged": False,
        })
        return
    if not (ah.confidence > hits[idx].get("confidence", 0)
            or len(art.text) > len(hits[idx].get("source_text", "")) * 1.5):
        return
    hits[idx]["source_text"] = art.text[:4000]
    hits[idx]["confidence"] = ah.confidence
    for k in ("company", "title", "cities", "salary", "education", "cohort", "kind", "deadline"):
        v = getattr(ah, k, None)
        if v and (not hits[idx].get(k) or k in ("cohort", "kind")):
            hits[idx][k] = v
    hits[idx]["evidence"] = ah.evidence + ["正文深挖（公众号文章全文）"]


@contextlib.contextmanager
def scan_phase(phase: str) -> Iterator[None]:
    """扫描阶段计时（BC-010 wechat_scan_duration_seconds{phase}）。

    finally 语义：阶段中途失败/停止时部分耗时同样落账（降级原因可观测）。
    """
    start = time.perf_counter()
    try:
        yield
    finally:
        wechat_scan_duration_seconds.labels(phase=phase).observe(time.perf_counter() - start)


@dataclass
class ScanState:
    """后台扫描状态（线程共享, 读写字段均为原子替换）。"""

    phase: str = "idle"  # idle/detecting/extracting_key/decrypting/parsing/analyzing/done/failed
    message: str = ""
    started_at: float | None = None
    finished_at: float | None = None
    progress_detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    # 统计
    accounts: int = 0
    dbs_decrypted: int = 0
    messages_total: int = 0
    messages_analyzed: int = 0
    hits: int = 0

    def to_dict(self) -> dict:
        return {
            "phase": self.phase, "message": self.message,
            "started_at": self.started_at, "finished_at": self.finished_at,
            "progress": self.progress_detail, "error": self.error,
            "stats": {
                "accounts": self.accounts, "dbs_decrypted": self.dbs_decrypted,
                "messages_total": self.messages_total,
                "messages_analyzed": self.messages_analyzed, "hits": self.hits,
            },
        }


class WeChatService:
    """微信扫描编排（进程内单例语义由 API 层持有）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_flag = threading.Event()  # ARCH-002: 跨线程停止信号（原子置位/清除）
        self.state = ScanState()

    # ---------- 目录 ----------

    def work_dir(self) -> Path:
        d = config.data_dir() / "wechat"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def decrypted_dir(self) -> Path:
        return self.work_dir() / "decrypted"

    def result_path(self) -> Path:
        return self.work_dir() / "scan_result.json"

    def purge(self) -> None:
        """清除全部解密产物与结果缓存（不动微信原始数据）。"""
        self.stop_scan()
        wd = self.work_dir()
        if wd.exists():
            shutil.rmtree(wd)

    def _cleanup_decrypted(self) -> None:
        """收尾清理解密产物（BC-003/SEC-003）：明文整库不驻留磁盘。

        ignore_errors——清理失败不阻断扫描状态回执（结果已固化 scan_result.json）；
        亦覆盖上一轮异常中断残留的历史明文。
        """
        shutil.rmtree(self.decrypted_dir(), ignore_errors=True)

    # ---------- 扫描生命周期 ----------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        out = self.state.to_dict()
        out["running"] = self.running
        if not self.running and self.result_path().exists():
            out["has_result"] = True
        return out

    def stop_scan(self) -> None:
        self._stop_flag.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def start_scan(self, *, min_confidence: float = MIN_CONFIDENCE) -> dict:
        """启动后台全流程扫描。已在跑 → 返回当前状态（幂等）。"""
        with self._lock:
            if self.running:
                return self.status()
            self.state = ScanState(phase="detecting", started_at=time.time())
            self._stop_flag.clear()
            self._thread = threading.Thread(target=self._run_scan, args=(min_confidence,), daemon=True)
            self._thread.start()
        return self.status()

    # ---------- 主流程 ----------

    def _run_scan(self, min_confidence: float) -> None:
        try:
            self._scan_impl(min_confidence)
        except Exception as e:  # noqa: BLE001  # 后台线程兜底: 任何失败都要可见
            self.state.phase = "failed"
            self.state.error = f"{type(e).__name__}: {e}"
            self.state.finished_at = time.time()
            self._cleanup_decrypted()  # BC-003: 异常兜底同样不留明文

    def _scan_impl(self, min_confidence: float) -> None:
        state = self.state
        # 1) 环境检测
        account = self._phase_detect(state)
        if account is None:
            return
        want = _want_dbs(account)
        # 2) 密钥提取（全部消息+联系人+公众号库的第一页做锚点：每库密钥独立缓存，多锚提高命中面）
        key = self._phase_key(state, want)
        if key is None:
            return
        # 3) 解密（消息/联系人；同库共享密钥失败时单独重扫该库）
        decrypted = self._phase_decrypt(state, account, want, key)
        if decrypted is None:
            return
        contact_dbs, message_dbs = _partition_decrypted(decrypted)
        # 4) 联系人 + 消息
        contacts = self._phase_contacts(state, contact_dbs)
        # 5) 招聘识别（含 burst 合并 + 图片 OCR + 公众号正文深挖两路增强）
        hits = self._phase_analyze(state, account, message_dbs, contacts, min_confidence)
        # 6) 结果落盘（不含密钥；tmp+rename 原子写，避免轮询读到半文件）
        self._persist_results(state, account, contacts, hits)

    def _phase_contacts(self, state, contact_dbs) -> dict[str, dict]:
        """阶段 4：加载联系人（单个库损坏不阻断整体）。"""
        state.phase = "parsing"
        with scan_phase("parsing"):
            contacts: dict[str, dict] = {}
            for cdb in contact_dbs:
                try:
                    contacts.update(wx_parser.load_contacts(cdb))
                except Exception:  # noqa: BLE001  # 单个库损坏不阻断整体
                    continue
            state.progress_detail = {"contacts": len(contacts)}
        return contacts

    def _phase_analyze(self, state, account, message_dbs, contacts, min_confidence) -> list[dict]:
        """阶段 5：招聘识别（burst 合并 + 图片 OCR + 公众号正文深挖两路增强）。"""
        state.phase = "analyzing"
        with scan_phase("analyzing"):
            hits = self._analyze(message_dbs, contacts, account.wxid, min_confidence, state)
            self._phase_ocr(state, account, hits, min_confidence)
            self._phase_articles(state, hits)
            hits.sort(key=lambda h: (-h["confidence"], h.get("create_time") or 0))
            state.hits = len(hits)
        return hits

    def _phase_detect(self, state) -> WeChatAccount | None:
        """阶段 1：环境检测。阻塞项存在时置 failed 并返回 None。"""
        with scan_phase("detecting"):
            env = detect_env()
            if env.blockers:
                state.phase = "failed"
                state.error = "；".join(env.blockers)
                state.finished_at = time.time()
                self._cleanup_decrypted()  # BC-003: failed 收尾不留历史残留
                return None
            account = max(env.accounts, key=lambda a: a.total_db_bytes)
            state.accounts = len(env.accounts)
            state.message = f"账号 {account.wxid}，消息库 {len(account.message_dbs)} 个"
        return account

    def _phase_key(self, state, want) -> bytes | None:
        """阶段 2：密钥提取。停止/失败时置相应状态并返回 None。"""
        state.phase = "extracting_key"
        with scan_phase("extracting_key"):
            anchors = []
            for _kind, db in want:
                try:
                    anchors.append(db.read_bytes()[:4096])
                except OSError:
                    continue

            def _prog(p: dict) -> None:
                state.progress_detail = dict(p)

            key = find_key(anchors, progress=lambda pr: _prog(pr.to_dict()), stop_check=lambda: self._stop_flag.is_set())
            if self._stop_flag.is_set():
                state.phase = "idle"
                self._cleanup_decrypted()  # BC-003: 中途停止不留半程明文
                return None
            if key is None:
                state.phase = "failed"
                state.error = (
                    "未能在微信进程内存中找到数据库密钥——密钥只在微信刚启动/刚登录的"
                    "瞬间驻留内存。请退出微信并重新打开（自动登录即可），登录完成后立即"
                    "重新扫描；仍失败可在重启后 1 分钟内多试几次。"
                )
                state.finished_at = time.time()
                self._cleanup_decrypted()  # BC-003: failed 收尾不留历史残留
                return None
        return key

    def _phase_decrypt(self, state, account, want, key: bytes) -> dict[str, Path] | None:
        """阶段 3：逐库解密（同库共享密钥失败时单独重扫该库）。
        中途停止时置 idle 并返回 None。"""
        state.phase = "decrypting"
        with scan_phase("decrypting"):
            out_root = self.decrypted_dir() / account.key
            out_root.mkdir(parents=True, exist_ok=True)
            keys: dict[bytes, None] = {key: None}  # 已知密钥集合(按 salt 试全部)
            decrypted: dict[str, Path] = {}
            for _kind, db in want:
                if self._stop_flag.is_set():
                    state.phase = "idle"
                    self._cleanup_decrypted()  # BC-003: 中途停止不留半程明文
                    return None
                p1 = db.read_bytes()[:4096]
                k = next((c for c in keys if verify_key(c, p1)), None)
                if k is None:
                    k = find_key(p1, stop_check=lambda: self._stop_flag.is_set())
                    if k is not None:
                        keys[k] = None
                if k is None:
                    continue
                out = out_root / db.parent.name / db.name
                r = decrypt_database(db, out, k)
                if r.ok:
                    decrypted[f"{db.parent.name}/{db.name}"] = out
                    state.dbs_decrypted += 1
            return decrypted

    def _phase_ocr(self, state, account, hits: list[dict], min_confidence: float) -> None:
        """阶段 5.5：图片 OCR 增强通道（Windows cache 明文图：海报/截图里的招聘信息；
        .dat 专有容器暂无公开解法，此通道覆盖近期看过的图；失败降级不阻断）。"""
        try:
            for oh in run_ocr(account.root / "cache"):
                hit = wx_recruit.analyze(oh.text)
                if hit and hit.confidence >= min_confidence:
                    hits.append({
                        **hit.to_dict(),
                        "talker": "image_ocr",
                        "talker_name": "图片识别（海报/截图）",
                        "sender_name": "",
                        "create_time": 0,
                        "time_str": oh.mtime,
                        "source_text": f"[图片OCR {oh.mtime}] {oh.text}"[:4000],
                        "merged": False,
                    })
        except Exception as e:  # noqa: BLE001  # 增强通道: 任何失败不阻断主结果
            state.progress_detail = {"ocr_error": str(e)[:200]}

    def _phase_articles(self, state, hits: list[dict]) -> None:
        """阶段 5.6：公众号文章正文深挖（卡片只带标题摘要，正文里是完整 JD；
        限速并发抓取，失败/过期链接静默跳过）。"""
        try:
            urls = collect_urls(hits)
            if not urls:
                return
            state.progress_detail = {"article_fetch": len(urls)}
            arts = fetch_articles(urls, progress=lambda p: setattr(state, "progress_detail", {"article_fetching": p}))
            best_by_url = _best_link_index(hits)
            for u, art in arts.items():
                _merge_article(hits, best_by_url.get(u), u, art)
        except Exception as e:  # noqa: BLE001  # 增强通道: 任何失败不阻断主结果
            state.progress_detail = {"article_error": str(e)[:200]}

    def _persist_results(self, state, account, contacts: dict, hits: list[dict]) -> None:
        """阶段 6：结果落盘（不含密钥；tmp+rename 原子写，避免轮询读到半文件）。
        每条 hit 标注内容寻址 hit_id（BC-006）——导入选择键随结果固化。"""
        for h in hits:
            h.setdefault("hit_id", hit_id_for(h))
        result = {
            "generated_at": time.time(),
            "account": account.wxid,
            "stats": state.to_dict()["stats"] | {"contacts": len(contacts)},
            "hits": hits,
        }
        tmp = self.result_path().with_suffix(".json.tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.result_path())
        # BC-003/SEC-003：结果原子落盘成功后立即清理解密产物——只含命中字段+
        # 证据链的 scan_result.json 已是唯一业务所需，明文整库不得驻留磁盘。
        self._cleanup_decrypted()
        state.phase = "done"
        state.message = f"扫描完成：{state.messages_analyzed} 条消息中识别出 {len(hits)} 条招聘信息"
        state.finished_at = time.time()

    def _analyze(
        self,
        message_dbs: list[Path],
        contacts: dict[str, dict],
        self_wxid: str,
        min_confidence: float,
        state: ScanState,
    ) -> list[dict]:
        """逐条识别 + 同发送者连发合并识别，去重后按置信度排序。"""
        msgs = wx_parser.iter_messages(message_dbs, contacts, self_wxid=self_wxid)
        hits: list[dict] = []
        seen_keys: set[str] = set()
        burst: list[wx_parser.WeChatMessage] = []

        def _flush_burst() -> None:
            if not burst:
                return
            if len(burst) >= 2:
                merged_text = "\n".join(m.content for m in burst)
                hit = wx_recruit.analyze(merged_text, sender_name=burst[0].sender_name, talker_name=burst[0].talker_name)
                if hit and hit.confidence >= min_confidence:
                    _add(hit, burst[0], merged_text, merged=True)
            burst.clear()

        def _add(hit: wx_recruit.RecruitHit, msg: wx_parser.WeChatMessage, text: str, *, merged: bool = False) -> None:
            key = f"{hit.company or ''}|{hit.title or ''}|{msg.talker}|{text[:80]}"
            if key in seen_keys:
                return
            seen_keys.add(key)
            hits.append(
                {
                    **hit.to_dict(),
                    "talker": msg.talker,
                    "talker_name": msg.talker_name,
                    "sender_name": msg.sender_name,
                    "create_time": msg.create_time,
                    "time_str": msg.time_str,
                    "source_text": text[:4000],
                    "merged": merged,
                }
            )

        for m in msgs:
            state.messages_total += 1
            # 49 型卡片已在 parser 层文本化（title/des/url），与文本同权重进引擎
            if not m.content or m.is_self or m.msg_type not in (1, 49):
                continue
            state.messages_analyzed += 1
            # burst: 同会话同发送者且时间相邻
            if burst and (
                burst[0].talker != m.talker or burst[0].sender != m.sender or m.create_time - burst[-1].create_time > BURST_WINDOW_S
            ):
                _flush_burst()
            hit = wx_recruit.analyze(m.content, sender_name=m.sender_name, talker_name=m.talker_name)
            if hit and hit.confidence >= min_confidence:
                _add(hit, m, m.content)
            burst.append(m)
            if state.messages_total % 2000 == 0:
                state.progress_detail = {"messages": state.messages_total, "hits": len(hits)}
        _flush_burst()
        hits.sort(key=lambda h: (-h["confidence"], h["create_time"]))
        return hits

    # ---------- 结果 / 导入 ----------

    def results(self) -> dict | None:
        p = self.result_path()
        if not p.exists():
            return None
        try:
            res = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        # 老结果文件（BC-006 之前落盘）缺 hit_id：读路径按同一公式补齐，
        # 使导入选择键对新旧结果一致可用
        for h in res.get("hits", []):
            if "hit_id" not in h:
                h["hit_id"] = hit_id_for(h)
        return res
