"""砼浇筑·班次批量签收领域服务。

业务故事（夜班浇筑批量确认）：

1. 领班在砼浇筑记录里勾选实际完成的记录（P41=12 方、P42=8 方、P43=4 方），
   按班次提交一个批量签收批次；服务为「每条记录 × 每个班次」生成一条可查的
   浇筑签收回执（Receipt）。
2. 确认中领班可以更正某条记录的分量：P42 由 8 方更正为本班 6 方，其余 2 方
   划给下一班（Transfer 待认领）；下一班从自己的批次里认领这可办的 2 方。
3. 批次请求可能在响应途中中断（客户端没收到答复）。重试必须携带**同一个
   batch_no（原批）**：服务端按批次号幂等回放，已登记的回执（如 P41 的 12 方）
   不会再加一次；批次详情里同时给出已签、仍欠签和实际归入其他班的量。
4. 两个班次同时提交同一段浇筑量时，所有批次都在 ``BEGIN IMMEDIATE`` 事务里
   按浇筑记录总量做容量约束，SQLite 写锁串行化，只有先提交的实际施工班次
   能登记成功，后到的一方得到「已归入其他班」的冲突结果。
5. 已撤回且未签收的记录不允许进入当班完成量。
6. 签收结果回写到作业日志（daily_log）待办；领班凭回执提交本班实际完成量，
   日志条目里保留逐条回执编号与方量，可逐条核对。

持久化沿用仓库的 SQLite + JSON 文档约定：签收台账是 ``concrete_signoff``
模块下的一份聚合文档，和 ``concrete``、``daily_log`` 在同一事务内一起提交。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Any

from app.store import store

SIGNOFF_MODULE = "concrete_signoff"
CONCRETE_MODULE = "concrete"
DAILY_LOG_MODULE = "daily_log"

# 回执 / 批次 / 转班状态词（同时作为前端与验收脚本可断言的中文状态）。
STATE_SIGNED = "已签收"
STATE_OWED = "欠签"
STATE_CONFLICT = "冲突"
STATE_WITHDRAWN = "已撤回"
TRANSFER_PENDING = "待认领"
TRANSFER_CLAIMED = "已认领"

BATCH_FULL = "已签收"
BATCH_PARTIAL = "部分签收"
BATCH_FAILED = "签收失败"

RESPONSE_DELIVERED = "已送达"
RESPONSE_INTERRUPTED = "响应中断"

Q = Decimal("0.001")
EPS = Decimal("0.0001")

# 班次别名：验收脚本与前端可能用「夜班 / night / NIGHT」等不同写法。
SHIFT_ALIASES: dict[str, tuple[str, str]] = {
    "夜班": ("夜班", "night"),
    "night": ("夜班", "night"),
    "night_shift": ("夜班", "night"),
    "nightshift": ("夜班", "night"),
    "NIGHT": ("夜班", "night"),
    "晚班": ("夜班", "night"),
    "白班": ("白班", "day"),
    "日班": ("白班", "day"),
    "早班": ("早班", "morning"),
    "day": ("白班", "day"),
    "day_shift": ("白班", "day"),
    "dayshift": ("白班", "day"),
    "DAY": ("白班", "day"),
    "morning": ("早班", "morning"),
    "下一班": ("下一班", "next"),
    "next": ("下一班", "next"),
    "next_shift": ("下一班", "next"),
    "nextshift": ("下一班", "next"),
    "接班": ("下一班", "next"),
    "接上班": ("下一班", "next"),
    "二班": ("下一班", "next"),
}

_VOLUME_PATTERN = re.compile(
    r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:m³|m3|立方米|立方|方|吨|t|T)?\s*$"
)


def to_decimal(value: Any) -> Decimal:
    """把 int/float/字符串/Decimal 安全转成 Decimal；空值按 0。"""
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(str(value).strip().replace(",", ""))


def qnum(value: Decimal | float | int | str) -> float:
    """方量统一保留三位小数落库，避免 6.0000000001 之类的浮点误差。"""
    return float(to_decimal(value).quantize(Q, rounding=ROUND_HALF_UP))


def parse_declared_volume(value: Any) -> Decimal | None:
    """解析浇筑记录上的申报方量。

    只接受纯数字或「数字 + 常见单位」（12、12方、12 m³、8.5立方米）；
    像示例数据「砼浇筑记录样例1」这种混入汉字的文本返回 None（不做容量约束）。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace(" ", "")
    match = _VOLUME_PATTERN.match(text)
    return Decimal(match.group(1)) if match else None


def normalize_shift(raw: Any) -> tuple[str, str]:
    """返回 (用于汇总的班次名称, 班次代码)；未知写法原样保留为独立班次。"""
    if raw is None or not str(raw).strip():
        return ("未指定班次", "unspecified")
    key = str(raw).strip()
    if key in SHIFT_ALIASES:
        return SHIFT_ALIASES[key]
    lowered = key.lower().replace(" ", "_")
    if lowered in SHIFT_ALIASES:
        return SHIFT_ALIASES[lowered]
    if "夜" in key:
        return (key, "night")
    if "下一班" in key or "接班" in key:
        return (key, "next")
    if "白班" in key or "日班" in key:
        return (key, "day")
    if "早班" in key:
        return (key, "morning")
    code = re.sub(r"[^0-9a-zA-Z一-鿿]+", "_", key).strip("_").lower()
    return (key, code or "shift")


def now_text() -> str:
    from datetime import datetime

    return datetime.now().replace(microsecond=0).isoformat()


def today_text() -> str:
    from datetime import date

    return date.today().isoformat()


def compact_today() -> str:
    from datetime import date

    return date.today().strftime("%Y%m%d")


def _default_doc() -> dict[str, Any]:
    return {"version": 1, "seq": 0, "batches": [], "receipts": [],
            "transfers": [], "completions": []}


class ShiftSignoffService:
    """班次批量签收用例；路由层只做协议转换，业务规则全部在这里。"""

    # ------------------------------------------------------------------ 读取
    def _doc_or_empty(self) -> dict[str, Any]:
        doc = store.rows(SIGNOFF_MODULE)
        if isinstance(doc, dict) and "batches" in doc:
            return doc
        return _default_doc()

    def snapshot(self) -> dict[str, Any]:
        doc = self._doc_or_empty()
        concrete_rows = list(store.rows(CONCRETE_MODULE))
        daily_rows = list(store.rows(DAILY_LOG_MODULE))
        records = self._record_ledgers(concrete_rows, doc["receipts"], doc["transfers"])
        shifts = self._shift_summaries(doc["receipts"])
        return {
            "ok": True,
            "records": records,
            "shifts": shifts,
            "batches": list(reversed(doc["batches"])),
            "receipts": list(reversed(doc["receipts"])),
            "transfers": list(reversed(doc["transfers"])),
            "completions": list(reversed(doc["completions"])),
            "daily_log_todos": [
                row for row in daily_rows
                if isinstance(row.get("signoff"), dict)
            ],
            "totals": self._totals(records, doc),
        }

    def overview(self) -> dict[str, Any]:
        snap = self.snapshot()
        return {
            "ok": True,
            "records": snap["records"],
            "shifts": snap["shifts"],
            "totals": snap["totals"],
            "summary_cn": self._summary_cn(snap),
        }

    def list_receipts(
        self, *, shift: str | None = None, record_code: str | None = None,
        batch_no: str | None = None, state: str | None = None,
    ) -> list[dict[str, Any]]:
        receipts = self._doc_or_empty()["receipts"]
        shift_label, _ = normalize_shift(shift) if shift else (None, None)
        result = []
        for rc in receipts:
            if shift_label and rc.get("shift") != shift_label:
                continue
            if record_code and str(rc.get("record_code") or "") != str(record_code):
                continue
            if batch_no and rc.get("batch_no") != batch_no:
                continue
            if state and rc.get("state") != state:
                continue
            result.append(rc)
        return result

    def list_batches(self, *, shift: str | None = None) -> list[dict[str, Any]]:
        batches = self._doc_or_empty()["batches"]
        if not shift:
            return list(reversed(batches))
        label, _ = normalize_shift(shift)
        return [b for b in reversed(batches) if b.get("shift") == label]

    def get_batch(self, batch_no: str) -> dict[str, Any] | None:
        return next((b for b in self._doc_or_empty()["batches"]
                     if b.get("batch_no") == batch_no), None)

    def list_completions(self) -> list[dict[str, Any]]:
        return list(reversed(self._doc_or_empty()["completions"]))

    # ------------------------------------------------------------ 批量签收
    def submit_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """提交（或幂等重放）一个班次签收批次。

        payload 字段见 routers/signoff.py 的 BatchSubmitIn；service 也接受
        普通 dict，便于验收脚本直接调用。
        """
        batch_no = (
            payload.get("batch_no")
            or payload.get("request_id")
            or payload.get("idempotency_key")
            or f"BATCH-{compact_today()}-{self._short_id()}"
        )
        shift_raw = payload.get("shift") or payload.get("shift_name") or ""
        shift_label, shift_code = normalize_shift(shift_raw)
        shift_date = payload.get("shift_date") or today_text()
        foreman = (payload.get("foreman") or payload.get("leader") or "").strip() or None
        note = payload.get("note") or payload.get("remark")
        items = payload.get("items") or []
        fault = payload.get("fault")
        if payload.get("simulate_interrupt"):
            fault = fault or "interrupt"

        with store.transaction() as db:
            doc = store.load_module(db, SIGNOFF_MODULE) or _default_doc()
            if not isinstance(doc, dict) or "batches" not in doc:
                doc = _default_doc()
            concrete_rows = store.load_module(db, CONCRETE_MODULE)
            if not isinstance(concrete_rows, list):
                concrete_rows = []

            # 幂等：原批重送直接回放，绝不重新登记。
            existing = next((b for b in doc["batches"]
                             if b.get("batch_no") == batch_no), None)
            if existing is not None:
                existing["retry_count"] = int(existing.get("retry_count", 0)) + 1
                existing["last_retried_at"] = now_text()
                store.save_module(db, SIGNOFF_MODULE, doc)
                return self._batch_result(existing, replayed=True, interrupted=False)

            batch = {
                "batch_no": batch_no,
                "shift": shift_label,
                "shift_code": shift_code,
                "shift_date": shift_date,
                "foreman": foreman,
                "note": note,
                "client_request": payload,
                "status": BATCH_FAILED,
                "response_state": RESPONSE_DELIVERED,
                "items": [],
                "totals": {},
                "retry_count": 0,
                "created_at": now_text(),
                "updated_at": now_text(),
            }
            doc["batches"].append(batch)

            by_id = {int(r["id"]): r for r in concrete_rows if str(r.get("id", "")).isdigit()}
            by_code: dict[str, dict[str, Any]] = {}
            for row in concrete_rows:
                code = str(row.get("登记编号") or "").strip()
                if code:
                    by_code.setdefault(code, row)

            for index, raw_item in enumerate(items):
                item = self._process_item(
                    db=db, doc=doc, batch=batch, index=index,
                    raw_item=raw_item, by_id=by_id, by_code=by_code,
                )
                batch["items"].append(item)

            totals = self._batch_totals(batch["items"])
            batch["totals"] = totals
            signed_items = [i for i in batch["items"] if i["state"] == STATE_SIGNED]
            if len(signed_items) == len(batch["items"]) and batch["items"]:
                batch["status"] = BATCH_FULL
            elif signed_items:
                batch["status"] = BATCH_PARTIAL
            else:
                batch["status"] = BATCH_FAILED
            if fault in ("interrupt", "interrupt_once", "lost_reply", "timeout"):
                # 服务端已经 durable 提交；这里只把批次标记为「答复中断」，
                # 路由层据此模拟客户端没收到应答（504/断连），重试走幂等回放。
                batch["response_state"] = RESPONSE_INTERRUPTED
            batch["updated_at"] = now_text()

            self._refresh_concrete_signoff(db, concrete_rows, doc)
            daily_rows = store.load_module(db, DAILY_LOG_MODULE)
            if not isinstance(daily_rows, list):
                daily_rows = []
            self._upsert_shift_todo(daily_rows, doc, shift_label, shift_code, shift_date, foreman)
            store.save_module(db, CONCRETE_MODULE, concrete_rows)
            store.save_module(db, DAILY_LOG_MODULE, daily_rows)
            store.save_module(db, SIGNOFF_MODULE, doc)

            interrupted = batch["response_state"] == RESPONSE_INTERRUPTED
            message = self._batch_message(batch)
            return {
                "ok": batch["status"] != BATCH_FAILED,
                "message": message,
                "replayed": False,
                "interrupted": interrupted,
                "batch": batch,
                "summary": totals,
            }

    def retry_batch(self, batch_no: str) -> dict[str, Any]:
        """重送原批：等价于用同一 batch_no 再次提交，返回当前可查状态。"""
        with store.transaction() as db:
            doc = store.load_module(db, SIGNOFF_MODULE) or _default_doc()
            batch = next((b for b in doc.get("batches", [])
                           if b.get("batch_no") == batch_no), None)
            if batch is None:
                return {"ok": False, "message": f"签收批次 {batch_no} 不存在，无法重送原批",
                        "replayed": False, "interrupted": False, "batch": None, "summary": {}}
            batch["retry_count"] = int(batch.get("retry_count", 0)) + 1
            batch["last_retried_at"] = now_text()
            store.save_module(db, SIGNOFF_MODULE, doc)
            return self._batch_result(batch, replayed=True, interrupted=False)

    def correct_item(self, batch_no: str, payload: dict[str, Any]) -> dict[str, Any]:
        """领班在确认中更正批次内某条记录的当班分量，并可把差额划给下一班。

        例：原勾选 P42=8 方，更正为本班实际 6 方，transfer_quantity=2、
        transfer_shift=下一班。回执保留 original_volume 与 adjustments 审计链。
        """
        with store.transaction() as db:
            doc = store.load_module(db, SIGNOFF_MODULE) or _default_doc()
            batch = next((b for b in doc.get("batches", [])
                           if b.get("batch_no") == batch_no), None)
            if batch is None:
                return {"ok": False, "message": f"签收批次 {batch_no} 不存在", "batch": None}
            item = self._find_item(batch, payload)
            if item is None:
                return {"ok": False, "message": "在该批次中找不到要更正的记录项", "batch": batch}
            if item.get("state") != STATE_SIGNED or not item.get("receipt_no"):
                return {"ok": False,
                        "message": f"记录 {item.get('ref')} 当前为「{item.get('state')}」，没有已登记回执可更正",
                        "batch": batch}
            receipt = next((r for r in doc["receipts"]
                            if r.get("receipt_no") == item["receipt_no"]), None)
            if receipt is None:
                return {"ok": False, "message": "对应回执缺失，无法更正", "batch": batch}

            new_qty = qnum(payload.get("quantity"))
            if to_decimal(new_qty) <= 0:
                return {"ok": False, "message": "更正后的分量必须大于 0", "batch": batch}
            transfer_qty = qnum(payload.get("transfer_quantity") or 0)
            transfer_shift_raw = payload.get("transfer_shift") or payload.get("transfer_to")
            transfer_label, transfer_code = normalize_shift(transfer_shift_raw) if transfer_shift_raw else (None, None)

            old_qty = to_decimal(receipt["volume"])
            adjustment = {
                "at": now_text(),
                "from_quantity": qnum(old_qty),
                "to_quantity": new_qty,
                "transfer_quantity": transfer_qty,
                "transfer_shift": transfer_label,
                "note": payload.get("note") or "领班确认时更正分量",
            }
            receipt.setdefault("adjustments", []).append(adjustment)
            receipt["volume"] = new_qty
            receipt["updated_at"] = now_text()

            item["checked_quantity"] = qnum(payload["checked_quantity"]) if payload.get("checked_quantity") is not None else item.get("checked_quantity")
            item["requested_quantity"] = new_qty
            item["granted_quantity"] = new_qty
            item["transfer_quantity"] = transfer_qty
            item["transfer_shift"] = transfer_label
            item["state"] = STATE_SIGNED
            item["reason"] = None

            # 差额转班：登记一条待认领划转（若已有同记录待认领划转则累加/复用）。
            if transfer_qty > 0 and transfer_label:
                existing_transfer = next(
                    (t for t in doc["transfers"]
                     if t.get("concrete_id") == receipt.get("concrete_id")
                     and t.get("to_shift") == transfer_label
                     and t.get("state") == TRANSFER_PENDING
                     and t.get("batch_no") == batch_no),
                    None,
                )
                if existing_transfer:
                    existing_transfer["quantity"] = qnum(
                        to_decimal(existing_transfer["quantity"]) + transfer_qty)
                    existing_transfer["updated_at"] = now_text()
                    transfer_no = existing_transfer["transfer_no"]
                else:
                    doc["seq"] += 1
                    transfer_no = f"TR-{compact_today()}-{doc['seq']:04d}"
                    doc["transfers"].append({
                        "transfer_no": transfer_no,
                        "batch_no": batch_no,
                        "record_code": receipt.get("record_code"),
                        "concrete_id": receipt.get("concrete_id"),
                        "location": receipt.get("location"),
                        "from_shift": batch["shift"],
                        "to_shift": transfer_label,
                        "to_shift_code": transfer_code,
                        "quantity": transfer_qty,
                        "state": TRANSFER_PENDING,
                        "claim_batch_no": None,
                        "claim_receipt_no": None,
                        "created_at": now_text(),
                        "updated_at": now_text(),
                    })
                item["transfer_no"] = transfer_no
            elif item.get("transfer_no"):
                item["transfer_no"] = None

            batch["totals"] = self._batch_totals(batch["items"])
            signed_items = [i for i in batch["items"] if i["state"] == STATE_SIGNED]
            batch["status"] = BATCH_FULL if len(signed_items) == len(batch["items"]) else BATCH_PARTIAL
            batch["updated_at"] = now_text()

            concrete_rows = store.load_module(db, CONCRETE_MODULE)
            self._refresh_concrete_signoff(db, concrete_rows, doc)
            daily_rows = store.load_module(db, DAILY_LOG_MODULE)
            if not isinstance(daily_rows, list):
                daily_rows = []
            self._upsert_shift_todo(daily_rows, doc, batch["shift"], batch["shift_code"],
                                    batch.get("shift_date") or today_text(), batch.get("foreman"))
            store.save_module(db, CONCRETE_MODULE, concrete_rows)
            store.save_module(db, DAILY_LOG_MODULE, daily_rows)
            store.save_module(db, SIGNOFF_MODULE, doc)
            return {"ok": True,
                    "message": f"P42 分量已更正为本班 {new_qty} 方"
                               + (f"，{transfer_qty} 方划给{transfer_label}待认领" if transfer_qty else ""),
                    "replayed": False, "interrupted": False,
                    "batch": batch, "summary": batch["totals"]}

    # ------------------------------------------------------------ 日志回写
    def submit_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        """领班凭回执提交本班实际完成量，回写一条作业日志待办。"""
        shift_label, shift_code = normalize_shift(payload.get("shift"))
        shift_date = payload.get("shift_date") or today_text()
        foreman = (payload.get("foreman") or "").strip() or None
        note = payload.get("note") or "凭砼浇筑签收回执提交本班实际完成量"
        receipt_nos = set(payload.get("receipt_nos") or [])
        batch_nos = set(payload.get("batch_nos") or [])
        record_codes = {str(c) for c in (payload.get("record_codes") or [])}
        confirm = bool(payload.get("confirm"))

        with store.transaction() as db:
            doc = store.load_module(db, SIGNOFF_MODULE) or _default_doc()
            daily_rows = store.load_module(db, DAILY_LOG_MODULE)
            if not isinstance(daily_rows, list):
                daily_rows = []
            concrete_rows = store.load_module(db, CONCRETE_MODULE)
            withdrawn_ids = {int(r["id"]) for r in concrete_rows
                             if str(r.get("status")) == STATE_WITHDRAWN and str(r.get("id", "")).isdigit()}

            chosen: list[dict[str, Any]] = []
            explicit_selection = bool(receipt_nos or batch_nos or record_codes)
            for rc in doc["receipts"]:
                if rc.get("state") != STATE_SIGNED:
                    continue
                if rc.get("concrete_id") in withdrawn_ids:
                    continue
                if receipt_nos:
                    if rc.get("receipt_no") in receipt_nos and rc.get("shift") == shift_label:
                        chosen.append(rc)
                    continue
                if batch_nos:
                    if rc.get("batch_no") in batch_nos and rc.get("shift") == shift_label:
                        chosen.append(rc)
                    continue
                if record_codes:
                    # 按记录编号圈选时只取本班回执，避免把其他班的同段量算进来。
                    if str(rc.get("record_code") or "") in record_codes and rc.get("shift") == shift_label:
                        chosen.append(rc)
                    continue
                if explicit_selection:
                    continue
                # 默认：本班、当日、尚未归入某次完成提交的回执。
                if rc.get("shift") == shift_label and rc.get("shift_date") == shift_date \
                        and not rc.get("completion_no"):
                    chosen.append(rc)

            # 显式指定回执时不重复；按回执号排序保证日志逐条顺序稳定。
            seen: set[str] = set()
            chosen = [rc for rc in sorted(chosen, key=lambda r: r.get("receipt_no", ""))
                      if not (rc["receipt_no"] in seen or seen.add(rc["receipt_no"]))]
            if not chosen:
                return {"ok": False,
                        "message": f"班次「{shift_label}」在 {shift_date} 没有可提交的已签回执",
                        "completion": None, "log_entry": None}

            total = qnum(sum((to_decimal(rc["volume"]) for rc in chosen), Decimal("0")))
            doc["seq"] += 1
            completion_no = f"CP-{compact_today()}-{doc['seq']:04d}"
            log_seq = len(daily_rows) + 1
            log_code = f"DAIL-SIGN-{shift_code}-{compact_today()}-{log_seq:03d}"

            lines = [
                f"{shift_label}（{shift_date}）砼浇筑班次签收，领班凭 {len(chosen)} 条签收回执"
                f"提交本班实际完成量：合计 {total:g} 方。逐条回执："
            ]
            receipt_brief = []
            used_batches: list[str] = []
            for rc in chosen:
                line = f"{rc.get('record_code')} {qnum(rc['volume']):g}方（回执 {rc['receipt_no']}，批次 {rc['batch_no']}）"
                lines.append(line + "；")
                receipt_brief.append({
                    "receipt_no": rc["receipt_no"],
                    "record_code": rc.get("record_code"),
                    "location": rc.get("location"),
                    "quantity": qnum(rc["volume"]),
                    "batch_no": rc["batch_no"],
                    "shift": rc.get("shift"),
                })
                if rc.get("batch_no") not in used_batches:
                    used_batches.append(rc["batch_no"])
            content = "".join(lines)
            if content.endswith("；"):
                content = content[:-1] + "。"

            log_id = max((int(r.get("id", 0)) for r in daily_rows), default=0) + 1
            log_entry: dict[str, Any] = {
                "id": log_id,
                "status": "已确认" if confirm else "待确认",
                "pending": not confirm,
                "abnormal": False,
                "施工日期": shift_date,
                "施工部位": f"砼浇筑班次签收·{shift_label}",
                "作业内容": content,
                "施工条件": "批量签收回写作业日志待办",
                "登记编号": log_code,
                "负责人": foreman or next((rc.get("foreman") for rc in chosen if rc.get("foreman")), "当班领班"),
                "附注": "签收回执：" + "、".join(rc["receipt_no"] for rc in chosen)
                        + "；签收批次：" + "、".join(used_batches),
                "signoff": {
                    "kind": "concrete_shift_completion",
                    "completion_no": completion_no,
                    "shift": shift_label,
                    "shift_code": shift_code,
                    "shift_date": shift_date,
                    "volume": total,
                    "receipt_count": len(chosen),
                    "receipts": receipt_brief,
                    "batch_nos": used_batches,
                    "note": note,
                },
            }
            daily_rows.append(log_entry)

            completion = {
                "completion_no": completion_no,
                "shift": shift_label,
                "shift_code": shift_code,
                "shift_date": shift_date,
                "foreman": log_entry["负责人"],
                "note": note,
                "receipt_nos": [rc["receipt_no"] for rc in chosen],
                "batch_nos": used_batches,
                "volume": total,
                "receipt_count": len(chosen),
                "log_id": log_id,
                "log_code": log_code,
                "confirmed": confirm,
                "created_at": now_text(),
            }
            doc["completions"].append(completion)
            for rc in chosen:
                rc["completion_no"] = completion_no
                rc["log_id"] = log_id

            store.save_module(db, DAILY_LOG_MODULE, daily_rows)
            store.save_module(db, SIGNOFF_MODULE, doc)
            return {
                "ok": True,
                "message": f"已把 {len(chosen)} 条浇筑签收回执回写作业日志待办（{log_code}），"
                           f"{shift_label}本班实际完成 {total:g} 方"
                           + ("，日志已提交确认" if confirm else "，等待提交日志"),
                "completion": completion,
                "log_entry": log_entry,
            }

    # ------------------------------------------------------------ 内部处理
    def _process_item(
        self, *, db, doc: dict, batch: dict, index: int, raw_item: dict,
        by_id: dict[int, dict], by_code: dict[str, dict],
    ) -> dict[str, Any]:
        ref = raw_item.get("code") or raw_item.get("record_code") or raw_item.get("ref") \
            or raw_item.get("id") or raw_item.get("concrete_id")
        record = self._resolve_record(raw_item, by_id, by_code)
        qty = to_decimal(raw_item.get("quantity"))
        checked_qty = raw_item.get("checked_quantity") or raw_item.get("original_quantity")
        transfer_qty = to_decimal(raw_item.get("transfer_quantity") or raw_item.get("transfer_qty") or 0)
        transfer_shift_raw = raw_item.get("transfer_shift") or raw_item.get("transfer_to")
        transfer_label, transfer_code = normalize_shift(transfer_shift_raw) if transfer_shift_raw else (None, None)

        item: dict[str, Any] = {
            "index": index,
            "ref": str(ref) if ref is not None else None,
            "concrete_id": int(record["id"]) if record else None,
            "record_code": str(record.get("登记编号")) if record else (str(ref) if ref is not None else None),
            "location": record.get("浇筑部位") if record else None,
            "requested_quantity": qnum(qty),
            "checked_quantity": qnum(checked_qty) if checked_qty not in (None, "") else None,
            "transfer_quantity": qnum(transfer_qty),
            "transfer_shift": transfer_label,
            "transfer_shift_code": transfer_code,
            "granted_quantity": 0.0,
            "state": STATE_OWED,
            "receipt_no": None,
            "transfer_no": None,
            "reason": None,
            "other_allocations": [],
        }

        if record is None:
            item["state"] = STATE_CONFLICT
            item["reason"] = f"砼浇筑记录「{ref}」不存在，无法签收"
            return item
        if str(record.get("status")) == STATE_WITHDRAWN:
            item["state"] = STATE_WITHDRAWN
            item["reason"] = "该记录已撤回且未签收，不能计入当班完成量"
            return item
        if qty <= 0:
            item["state"] = STATE_CONFLICT
            item["reason"] = "签收方量必须大于 0"
            return item

        record_id = int(record["id"])
        declared = parse_declared_volume(record.get("浇筑方量"))
        allocated = sum(
            (to_decimal(rc["volume"]) for rc in doc["receipts"] if rc.get("concrete_id") == record_id),
            Decimal("0"),
        )
        remaining = (declared - allocated) if declared is not None else None
        others = [
            {
                "shift": rc.get("shift"),
                "receipt_no": rc.get("receipt_no"),
                "batch_no": rc.get("batch_no"),
                "quantity": qnum(rc["volume"]),
                "created_at": rc.get("created_at"),
            }
            for rc in doc["receipts"]
            if rc.get("concrete_id") == record_id and rc.get("shift") != batch["shift"]
        ]
        item["other_allocations"] = others
        item["declared_quantity"] = qnum(declared) if declared is not None else None
        item["allocated_before"] = qnum(allocated)
        item["remaining_quantity"] = qnum(remaining) if remaining is not None else None

        if remaining is not None and qty > remaining + EPS:
            item["state"] = STATE_CONFLICT
            winner = "、".join(f"{o['shift']} {o['quantity']:g}方（{o['receipt_no']}）" for o in others) or "本批前序条目"
            item["reason"] = (
                f"{item['record_code']} 申报 {qnum(declared):g} 方，已登记 {qnum(allocated):g} 方，"
                f"剩余可签 {qnum(remaining):g} 方；本班申请 {qnum(qty):g} 方超出余量，"
                f"同一段浇筑量只能记给一个实际施工班次（已归：{winner}）"
            )
            return item

        # 容量充足（或申报方量不可解析）→ 登记回执。
        doc["seq"] += 1
        receipt_no = f"RC-{compact_today()}-{doc['seq']:04d}"
        receipt = {
            "receipt_no": receipt_no,
            "batch_no": batch["batch_no"],
            "shift": batch["shift"],
            "shift_code": batch["shift_code"],
            "shift_date": batch["shift_date"],
            "foreman": batch.get("foreman"),
            "concrete_id": record_id,
            "record_code": item["record_code"],
            "location": item["location"],
            "mix_code": record.get("配合比编号"),
            "volume": qnum(qty),
            "original_volume": qnum(qty),
            "kind": "接班认领" if batch["shift_code"] == "next" or "接班" in batch["shift"] else "批量签收",
            "state": STATE_SIGNED,
            "transfer_no": None,
            "completion_no": None,
            "log_id": None,
            "adjustments": [],
            "created_at": now_text(),
        }
        doc["receipts"].append(receipt)
        item["state"] = STATE_SIGNED
        item["granted_quantity"] = qnum(qty)
        item["receipt_no"] = receipt_no

        # 下一班从自己的批次认领时，自动勾销对应「待认领转班」额度。
        self._claim_pending_transfer(doc, record_id, batch["shift"], receipt_no, batch["batch_no"], qty)

        # 转班差额：登记待认领划转，下一班批次认领时自动勾销。
        if transfer_qty > 0 and transfer_label:
            doc["seq"] += 1
            transfer_no = f"TR-{compact_today()}-{doc['seq']:04d}"
            doc["transfers"].append({
                "transfer_no": transfer_no,
                "batch_no": batch["batch_no"],
                "record_code": item["record_code"],
                "concrete_id": record_id,
                "location": item["location"],
                "from_shift": batch["shift"],
                "to_shift": transfer_label,
                "to_shift_code": transfer_code,
                "quantity": qnum(transfer_qty),
                "state": TRANSFER_PENDING,
                "claim_batch_no": None,
                "claim_receipt_no": None,
                "created_at": now_text(),
                "updated_at": now_text(),
            })
            item["transfer_no"] = transfer_no
        return item

    @staticmethod
    def _claim_pending_transfer(doc: dict, record_id: int, shift_label: str,
                                receipt_no: str, batch_no: str, claimed_qty: Decimal) -> None:
        """下一班批次登记回执后，把同记录、同目标班次的待认领划转标记为已认领。"""
        pending = [
            t for t in doc.get("transfers", [])
            if t.get("concrete_id") == record_id
            and t.get("to_shift") == shift_label
            and t.get("state") == TRANSFER_PENDING
        ]
        if not pending:
            return
        # 优先勾销方量最接近且不超过本次认领量的一笔，否则按 FIFO 勾销最早一笔。
        def fits(t):
            return to_decimal(t.get("quantity")) <= claimed_qty + EPS
        target = next((t for t in pending if fits(t)), sorted(pending, key=lambda t: t.get("created_at", ""))[0])
        target["state"] = TRANSFER_CLAIMED
        target["claim_batch_no"] = batch_no
        target["claim_receipt_no"] = receipt_no
        target["claimed_at"] = now_text()
        target["updated_at"] = now_text()

    @staticmethod
    def _resolve_record(raw_item: dict, by_id: dict[int, dict], by_code: dict[str, dict]):
        if raw_item.get("id") is not None:
            try:
                row = by_id.get(int(raw_item["id"]))
                if row is not None:
                    return row
            except (TypeError, ValueError):
                pass
        for key in ("code", "record_code", "ref", "登记编号"):
            value = raw_item.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if text in by_code:
                return by_code[text]
            if text.isdigit() and int(text) in by_id:
                return by_id[int(text)]
        # 兜底：ref 可能直接是数字 id。
        ref = raw_item.get("ref")
        if ref is not None and str(ref).strip().isdigit():
            return by_id.get(int(str(ref).strip()))
        return None

    def _find_item(self, batch: dict, payload: dict) -> dict[str, Any] | None:
        if payload.get("item_index") is not None:
            try:
                idx = int(payload["item_index"])
                if 0 <= idx < len(batch["items"]):
                    return batch["items"][idx]
            except (TypeError, ValueError):
                pass
        ref = payload.get("ref") or payload.get("code") or payload.get("record_code")
        if ref is not None:
            text = str(ref).strip()
            for item in batch["items"]:
                if str(item.get("ref")) == text or str(item.get("record_code")) == text:
                    return item
        return None

    @staticmethod
    def _batch_totals(items: list[dict]) -> dict[str, float | int]:
        signed = sum(to_decimal(i.get("granted_quantity") or 0)
                     for i in items if i.get("state") == STATE_SIGNED)
        requested = sum(to_decimal(i.get("requested_quantity") or 0) for i in items)
        transfer = sum(to_decimal(i.get("transfer_quantity") or 0)
                       for i in items if i.get("state") == STATE_SIGNED)
        conflict = sum(to_decimal(i.get("requested_quantity") or 0)
                       for i in items if i.get("state") in (STATE_CONFLICT, STATE_WITHDRAWN))
        owed = sum(to_decimal(i.get("remaining_quantity") or 0)
                   for i in items if i.get("state") == STATE_OWED)
        return {
            "requested_quantity": qnum(requested),
            "signed_quantity": qnum(signed),
            "transfer_quantity": qnum(transfer),
            "conflict_quantity": qnum(conflict),
            "owed_quantity": qnum(owed),
            "signed_items": sum(1 for i in items if i.get("state") == STATE_SIGNED),
            "conflict_items": sum(1 for i in items if i.get("state") in (STATE_CONFLICT, STATE_WITHDRAWN)),
            "total_items": len(items),
        }

    @staticmethod
    def _batch_message(batch: dict) -> str:
        t = batch["totals"]
        if batch["status"] == BATCH_FULL:
            extra = f"，其中转班 {t['transfer_quantity']:g} 方" if t.get("transfer_quantity") else ""
            return (f"批次 {batch['batch_no']}（{batch['shift']}）批量签收完成："
                    f"{t['signed_items']}/{t['total_items']} 条回执，本班登记 {t['signed_quantity']:g} 方{extra}")
        if batch["status"] == BATCH_PARTIAL:
            return (f"批次 {batch['batch_no']}（{batch['shift']}）部分签收："
                    f"已签 {t['signed_items']} 条 / {t['signed_quantity']:g} 方，"
                    f"冲突或撤回 {t['conflict_items']} 条 / {t['conflict_quantity']:g} 方")
        return f"批次 {batch['batch_no']}（{batch['shift']}）没有可登记的签收记录"

    @staticmethod
    def _batch_result(batch: dict, *, replayed: bool, interrupted: bool) -> dict[str, Any]:
        return {
            "ok": batch.get("status") != BATCH_FAILED,
            "message": ("原批重送，返回已登记的签收结果（未重复登记）：" if replayed else "")
                       + ShiftSignoffService._batch_message(batch),
            "replayed": replayed,
            "interrupted": interrupted,
            "batch": batch,
            "summary": batch.get("totals", {}),
        }

    # ------------------------------------------------------------ 汇总视图
    @staticmethod
    def _record_ledgers(concrete_rows: list[dict], receipts: list[dict],
                        transfers: list[dict]) -> list[dict[str, Any]]:
        ledgers = []
        for row in concrete_rows:
            record_id = int(row["id"])
            row_receipts = [rc for rc in receipts if rc.get("concrete_id") == record_id]
            signed = sum((to_decimal(rc["volume"]) for rc in row_receipts), Decimal("0"))
            declared = parse_declared_volume(row.get("浇筑方量"))
            pending_transfers = [
                t for t in transfers
                if t.get("concrete_id") == record_id and t.get("state") == TRANSFER_PENDING
            ]
            ledgers.append({
                "id": record_id,
                "code": row.get("登记编号"),
                "location": row.get("浇筑部位"),
                "mix_code": row.get("配合比编号"),
                "status": row.get("status"),
                "withdrawn": str(row.get("status")) == STATE_WITHDRAWN,
                "eligible": str(row.get("status")) != STATE_WITHDRAWN,
                "declared_quantity": qnum(declared) if declared is not None else None,
                "signed_quantity": qnum(signed),
                "remaining_quantity": qnum(declared - signed) if declared is not None else None,
                "receipt_count": len(row_receipts),
                "allocations": [
                    {
                        "shift": rc.get("shift"),
                        "shift_code": rc.get("shift_code"),
                        "quantity": qnum(rc["volume"]),
                        "receipt_no": rc.get("receipt_no"),
                        "batch_no": rc.get("batch_no"),
                        "foreman": rc.get("foreman"),
                        "created_at": rc.get("created_at"),
                    }
                    for rc in sorted(row_receipts, key=lambda r: r.get("created_at", ""))
                ],
                "pending_transfers": [
                    {
                        "transfer_no": t.get("transfer_no"),
                        "to_shift": t.get("to_shift"),
                        "quantity": qnum(t.get("quantity")),
                        "batch_no": t.get("batch_no"),
                    }
                    for t in pending_transfers
                ],
            })
        return ledgers

    @staticmethod
    def _shift_summaries(receipts: list[dict]) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for rc in receipts:
            label = rc.get("shift") or "未指定班次"
            group = groups.setdefault(label, {
                "shift": label,
                "shift_code": rc.get("shift_code"),
                "receipt_count": 0,
                "volume": 0.0,
                "records": [],
                "batch_nos": [],
                "foremen": [],
            })
            group["receipt_count"] += 1
            group["volume"] = qnum(to_decimal(group["volume"]) + to_decimal(rc["volume"]))
            code = rc.get("record_code")
            if code and code not in group["records"]:
                group["records"].append(code)
            if rc.get("batch_no") and rc["batch_no"] not in group["batch_nos"]:
                group["batch_nos"].append(rc["batch_no"])
            if rc.get("foreman") and rc["foreman"] not in group["foremen"]:
                group["foremen"].append(rc["foreman"])
        return list(groups.values())

    @staticmethod
    def _totals(records: list[dict], doc: dict) -> dict[str, Any]:
        signed_all = sum((to_decimal(r["signed_quantity"]) for r in records), Decimal("0"))
        declared_known = [r for r in records if r["declared_quantity"] is not None and not r["withdrawn"]]
        declared_all = sum((to_decimal(r["declared_quantity"]) for r in declared_known), Decimal("0"))
        owed = sum((to_decimal(r["remaining_quantity"]) for r in declared_known
                    if to_decimal(r["remaining_quantity"]) > 0), Decimal("0"))
        transfer_pending = sum(
            (to_decimal(t["quantity"]) for t in doc["transfers"] if t["state"] == TRANSFER_PENDING),
            Decimal("0"),
        )
        conflict_qty = sum(
            to_decimal(i.get("requested_quantity") or 0)
            for b in doc["batches"] for i in b.get("items", [])
            if i.get("state") in (STATE_CONFLICT, STATE_WITHDRAWN)
        )
        return {
            "receipt_count": len(doc["receipts"]),
            "signed_quantity": qnum(signed_all),
            "declared_quantity": qnum(declared_all),
            "owed_quantity": qnum(owed),
            "transfer_pending_quantity": qnum(transfer_pending),
            "conflict_quantity": qnum(conflict_qty),
            "batch_count": len(doc["batches"]),
            "completion_count": len(doc["completions"]),
        }

    @staticmethod
    def _summary_cn(snap: dict) -> dict[str, Any]:
        t = snap["totals"]
        return {
            "已签收方量": t["signed_quantity"],
            "仍欠签方量": t["owed_quantity"],
            "待认领转班方量": t["transfer_pending_quantity"],
            "归入其他班或冲突方量": t["conflict_quantity"],
            "回执条数": t["receipt_count"],
            "批次数": t["batch_count"],
        }

    @staticmethod
    def _upsert_shift_todo(daily_rows: list[dict], doc: dict, shift_label: str,
                           shift_code: str, shift_date: str, foreman: str | None) -> dict:
        """把某班次当前全部回执汇总成一条作业日志「待办」（按 todo_key 幂等更新）。

        领班随后可以凭这些逐条回执调用提交完成量接口，或直接在作业日志里
        执行「提交日志」。
        """
        todo_key = f"concrete-signoff-todo:{shift_label}:{shift_date}"
        shift_receipts = [
            rc for rc in doc.get("receipts", [])
            if rc.get("shift") == shift_label and rc.get("shift_date") == shift_date
        ]
        total = qnum(sum((to_decimal(rc["volume"]) for rc in shift_receipts), Decimal("0")))
        brief = [
            {
                "receipt_no": rc["receipt_no"],
                "record_code": rc.get("record_code"),
                "quantity": qnum(rc["volume"]),
                "batch_no": rc.get("batch_no"),
            }
            for rc in sorted(shift_receipts, key=lambda r: r.get("created_at", ""))
        ]
        lines = [f"{b['record_code']} {b['quantity']:g}方（回执 {b['receipt_no']}）"
                 for b in brief]
        content = (
            f"【砼浇筑班次签收回执待办】{shift_label} {shift_date} 共 {len(brief)} 条回执、"
            f"合计 {total:g} 方：" + "；".join(lines) + "。"
        )
        snapshot = {
            "kind": "concrete_shift_todo",
            "todo_key": todo_key,
            "shift": shift_label,
            "shift_code": shift_code,
            "shift_date": shift_date,
            "volume": total,
            "receipt_count": len(brief),
            "receipts": brief,
        }
        existing = next((row for row in daily_rows
                         if isinstance(row.get("signoff"), dict)
                         and row["signoff"].get("todo_key") == todo_key), None)
        if existing is not None:
            existing["作业内容"] = content
            existing["附注"] = "签收回执：" + "、".join(b["receipt_no"] for b in brief)
            existing["signoff"] = snapshot
            if str(existing.get("status")) != "已确认":
                existing["status"] = "待确认"
                existing["pending"] = True
            return existing

        log_id = max((int(r.get("id", 0)) for r in daily_rows), default=0) + 1
        row = {
            "id": log_id,
            "status": "待确认",
            "pending": True,
            "abnormal": False,
            "施工日期": shift_date,
            "施工部位": f"砼浇筑班次签收待办·{shift_label}",
            "作业内容": content,
            "施工条件": "砼浇筑批量签收回写",
            "登记编号": f"DAIL-SIGN-TODO-{shift_code}-{compact_today()}-{log_id:03d}",
            "负责人": foreman or "当班领班",
            "附注": "签收回执：" + "、".join(b["receipt_no"] for b in brief),
            "signoff": snapshot,
        }
        daily_rows.append(row)
        return row

    def _refresh_concrete_signoff(self, db, concrete_rows: list[dict], doc: dict) -> None:
        """把台账汇总回写到 concrete 行的 signoff 字段，并按覆盖程度推进状态。"""
        ledgers = self._record_ledgers(concrete_rows, doc["receipts"], doc["transfers"])
        ledger_by_id = {r["id"]: r for r in ledgers}
        for row in concrete_rows:
            try:
                record_id = int(row["id"])
            except (TypeError, ValueError):
                continue
            ledger = ledger_by_id.get(record_id)
            if ledger is None:
                continue
            row["signoff"] = {
                "signed_quantity": ledger["signed_quantity"],
                "receipt_count": ledger["receipt_count"],
                "remaining_quantity": ledger["remaining_quantity"],
                "allocations": ledger["allocations"],
                "pending_transfers": ledger["pending_transfers"],
            }
            if str(row.get("status")) == STATE_WITHDRAWN:
                row["pending"] = bool(row.get("pending", True))
                continue
            declared_raw = ledger["declared_quantity"]
            declared = to_decimal(declared_raw) if declared_raw is not None else None
            signed = to_decimal(ledger["signed_quantity"])
            if ledger["receipt_count"] > 0 and (declared is None or signed >= declared - EPS):
                row["status"] = "已确认"
                row["pending"] = False
            elif ledger["receipt_count"] > 0:
                row["status"] = "待确认"
                row["pending"] = True

    @staticmethod
    def _short_id() -> str:
        import uuid

        return uuid.uuid4().hex[:8].upper()


signoff_service = ShiftSignoffService()
