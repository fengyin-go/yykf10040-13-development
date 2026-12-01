"""砼浇筑·班次批量签收接口。

路径全部挂在 /api/concrete/signoff 下（并提供少量语义别名），
路由在资源通用路由之前注册，避免 ``/api/concrete/{entry_id}`` 抢先匹配。
返回值可能是 dict 或已构造的 JSONResponse（如中断 504 / 业务 400），
因此这些路由统一 ``response_model=None``，由端点自行决定序列化。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.services.shift_signoff import signoff_service

router = APIRouter(tags=["砼浇筑班次签收"])


class SignoffItemIn(BaseModel):
    # 允许验收脚本/前端用不同字段名描述同一条目，未知字段保留并交给服务兜底解析。
    model_config = ConfigDict(extra="allow")

    # 记录定位：id/record_id/concrete_id（主键）或 code/ref/登记编号（如 P41）。
    id: int | None = None
    record_id: int | None = None
    concrete_id: int | None = None
    code: str | None = None
    record_code: str | None = None
    pour_code: str | None = None
    ref: str | int | None = None
    # 本条记录在本班实际签收的方量（领班更正后的分量）；兼容 volume/amount/方量。
    quantity: float | None = Field(default=None, gt=0)
    volume: float | None = None
    amount: float | None = None
    # 勾选时记录上的原始方量（如 P42 勾选时为 8）。
    checked_quantity: float | None = None
    original_quantity: float | None = None
    # 更正后划给其他班次的方量与目标班次（如 2 方 → 下一班）。
    transfer_quantity: float | None = Field(default=None, ge=0)
    transfer_qty: float | None = None
    transfer_shift: str | None = None
    transfer_to: str | None = None
    target_shift: str | None = None
    note: str | None = None


class BatchSubmitIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    # 幂等批次号：中断后重送原批必须复用同一个值；缺省由服务生成。
    batch_no: str | None = None
    batch_id: str | None = None
    request_id: str | None = None
    idempotency_key: str | None = None
    signoff_no: str | None = None
    shift: str | None = None
    shift_name: str | None = None
    shift_date: str | None = None
    date: str | None = None
    foreman: str | None = None
    leader: str | None = None
    note: str | None = None
    remark: str | None = None
    items: list[SignoffItemIn] | None = None
    # 常见同义载荷名。
    records: list[SignoffItemIn] | None = None
    details: list[SignoffItemIn] | None = None
    lines: list[SignoffItemIn] | None = None
    # 验收/演练用：提交后模拟答复中断（服务端已落库，HTTP 返回 504）。
    fault: str | None = None
    simulate_interrupt: bool = False


class CorrectItemIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    item_index: int | None = None
    index: int | None = None
    ref: str | None = None
    code: str | None = None
    record_code: str | None = None
    quantity: float | None = Field(default=None, gt=0)
    volume: float | None = None
    checked_quantity: float | None = None
    transfer_quantity: float | None = Field(default=None, ge=0)
    transfer_qty: float | None = None
    transfer_shift: str | None = None
    transfer_to: str | None = None
    target_shift: str | None = None
    note: str | None = None


class CompletionIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    shift: str | None = None
    shift_name: str | None = None
    shift_date: str | None = None
    date: str | None = None
    foreman: str | None = None
    leader: str | None = None
    note: str | None = None
    # 三种圈选方式（可组合）；都不给时默认取本班当日尚未提交的回执。
    batch_nos: list[str] = Field(default_factory=list)
    receipt_nos: list[str] = Field(default_factory=list)
    record_codes: list[str] = Field(default_factory=list)
    codes: list[str] = Field(default_factory=list)
    volume: float | None = None
    confirm: bool = False


def _normalize_batch_data(payload: BatchSubmitIn) -> dict[str, Any]:
    data = payload.model_dump()
    items = payload.items or payload.records or payload.details or payload.lines
    data["items"] = [_normalize_item(item) for item in (items or [])]
    if not data.get("shift") and payload.shift_name:
        data["shift"] = payload.shift_name
    if not data.get("shift_date") and payload.date:
        data["shift_date"] = payload.date
    if not data.get("foreman") and payload.leader:
        data["foreman"] = payload.leader
    for alias in ("batch_id", "request_id", "idempotency_key", "signoff_no"):
        if not data.get("batch_no") and data.get(alias):
            data["batch_no"] = data[alias]
    return data


def _normalize_item(item: dict[str, Any]) -> dict[str, Any]:
    """把 volume/amount/record_id 等同义字段归并到服务约定的字段名。"""
    normalized = dict(item)
    if not normalized.get("quantity"):
        for key in ("volume", "amount", "方量", "浇筑方量", "quantity"):
            if normalized.get(key) not in (None, ""):
                normalized["quantity"] = normalized[key]
                break
    if normalized.get("id") is None:
        for key in ("record_id", "concrete_id"):
            if normalized.get(key) is not None:
                normalized["id"] = normalized[key]
                break
    if not normalized.get("code"):
        for key in ("record_code", "pour_code", "登记编号"):
            if normalized.get(key):
                normalized["code"] = normalized[key]
                break
    if not normalized.get("transfer_quantity"):
        for key in ("transfer_qty",):
            if normalized.get(key) not in (None, 0):
                normalized["transfer_quantity"] = normalized[key]
                break
    if not normalized.get("transfer_shift"):
        for key in ("transfer_to", "target_shift"):
            if normalized.get(key):
                normalized["transfer_shift"] = normalized[key]
                break
    return normalized


def _normalize_completion_data(payload: CompletionIn) -> dict[str, Any]:
    data = payload.model_dump()
    if not data.get("shift") and payload.shift_name:
        data["shift"] = payload.shift_name
    if not data.get("shift_date") and payload.date:
        data["shift_date"] = payload.date
    if not data.get("foreman") and payload.leader:
        data["foreman"] = payload.leader
    if not data.get("record_codes") and payload.codes:
        data["record_codes"] = payload.codes
    return data


@router.get("/api/concrete/signoff", response_model=None)
def signoff_snapshot() -> dict[str, Any]:
    """班次签收工作台：记录台账、班次汇总、批次、逐条回执、转班与回写记录。"""
    return signoff_service.snapshot()


@router.get("/api/concrete/shift-signoff", response_model=None)
def shift_signoff_snapshot_alias() -> dict[str, Any]:
    return signoff_service.snapshot()


@router.get("/api/concrete/signoff/overview", response_model=None)
def signoff_overview() -> dict[str, Any]:
    """容量/欠签/转班/冲突的汇总视图（含中文汇总键）。"""
    return signoff_service.overview()


@router.get("/api/concrete/signoff/records", response_model=None)
def signoff_records() -> dict[str, Any]:
    snap = signoff_service.snapshot()
    return {"ok": True, "items": snap["records"], "totals": snap["totals"]}


@router.get("/api/concrete/signoff/receipts", response_model=None)
def list_receipts(
    shift: str | None = None,
    record_code: str | None = None,
    batch_no: str | None = None,
    state: str | None = None,
) -> dict[str, Any]:
    items = signoff_service.list_receipts(
        shift=shift, record_code=record_code, batch_no=batch_no, state=state)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/concrete/signoff/receipts/{receipt_no}", response_model=None)
def get_receipt(receipt_no: str) -> Any:
    items = signoff_service.list_receipts()
    receipt = next((r for r in items if r.get("receipt_no") == receipt_no), None)
    if receipt is None:
        return JSONResponse(status_code=404,
                            content={"ok": False, "message": f"签收回执 {receipt_no} 不存在"})
    return {"ok": True, "item": receipt}


@router.get("/api/concrete/signoff/batches", response_model=None)
def list_batches(shift: str | None = None) -> dict[str, Any]:
    items = signoff_service.list_batches(shift=shift)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/concrete/signoffs", response_model=None)
def list_signoffs_alias(shift: str | None = None) -> dict[str, Any]:
    return list_batches(shift=shift)


@router.get("/api/concrete/signoff/completions", response_model=None)
def list_completions() -> dict[str, Any]:
    items = signoff_service.list_completions()
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/concrete/signoff/batches/{batch_no}", response_model=None)
def get_batch(batch_no: str) -> Any:
    batch = signoff_service.get_batch(batch_no)
    if batch is None:
        return JSONResponse(status_code=404,
                            content={"ok": False, "message": f"签收批次 {batch_no} 不存在"})
    receipts = signoff_service.list_receipts(batch_no=batch_no)
    return {"ok": True, "batch": batch, "receipts": receipts}


@router.get("/api/concrete/signoff/{batch_no}", response_model=None)
def get_batch_alias(batch_no: str) -> Any:
    # 别名：GET /api/concrete/signoff/{batch_no} 同样查原批。
    return get_batch(batch_no)


@router.post("/api/concrete/signoff/batches", response_model=None)
def submit_batch(payload: BatchSubmitIn, request: Request) -> Any:
    """提交班次批量签收；相同 batch_no 的重送幂等回放原批。"""
    data = _normalize_batch_data(payload)
    if not str(data.get("shift") or "").strip():
        return JSONResponse(status_code=400,
                            content={"ok": False, "message": "缺少班次（shift，如 夜班）"})
    if not data.get("items"):
        return JSONResponse(status_code=400,
                            content={"ok": False, "message": "批次至少包含一条签收记录（items/records）"})
    fault = payload.fault or request.headers.get("x-signoff-fault")
    if fault:
        data["fault"] = fault
    result = signoff_service.submit_batch(data)
    if result.get("interrupted"):
        # 答复中断模拟：批次与回执已事务提交，但客户端收到 504，需要用原 batch_no 重送。
        return JSONResponse(status_code=504, content=result)
    return result


@router.post("/api/signoff/batches", response_model=None)
def submit_batch_top_alias(payload: BatchSubmitIn, request: Request) -> Any:
    return submit_batch(payload, request)


@router.post("/api/concrete/signoff", response_model=None)
def submit_batch_alias(payload: BatchSubmitIn, request: Request) -> Any:
    return submit_batch(payload, request)


@router.post("/api/concrete/batch-signoff", response_model=None)
def submit_batch_alias2(payload: BatchSubmitIn, request: Request) -> Any:
    return submit_batch(payload, request)


@router.post("/api/concrete/shift-signoff", response_model=None)
def submit_batch_alias3(payload: BatchSubmitIn, request: Request) -> Any:
    return submit_batch(payload, request)


@router.post("/api/concrete/signoff/batches/{batch_no}/retry", response_model=None)
def retry_batch(batch_no: str) -> Any:
    """中断后重送原批：返回已签 / 欠签 / 归入其他班的可查状态，不重复登记。"""
    result = signoff_service.retry_batch(batch_no)
    if not result.get("ok"):
        return JSONResponse(status_code=404, content=result)
    return result


@router.post("/api/concrete/signoff/batches/{batch_no}/resend", response_model=None)
def resend_batch(batch_no: str) -> Any:
    return retry_batch(batch_no)


@router.post("/api/concrete/signoff/batches/{batch_no}/correct", response_model=None)
def correct_batch_item(batch_no: str, payload: CorrectItemIn) -> Any:
    """领班确认中更正批次内某条记录的分量（含转班差额）。"""
    data = payload.model_dump()
    if not data.get("quantity") and data.get("volume"):
        data["quantity"] = data["volume"]
    if not data.get("transfer_quantity") and data.get("transfer_qty"):
        data["transfer_quantity"] = data["transfer_qty"]
    if not data.get("transfer_shift"):
        data["transfer_shift"] = data.get("transfer_to") or data.get("target_shift")
    if not data.get("ref"):
        data["ref"] = data.get("code") or data.get("record_code")
    if data.get("item_index") is None and data.get("index") is not None:
        data["item_index"] = data["index"]
    result = signoff_service.correct_item(batch_no, data)
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    return result


@router.post("/api/concrete/signoff/shift-completions", response_model=None)
def submit_completion(payload: CompletionIn) -> Any:
    """凭回执提交本班实际完成量，回写一条作业日志待办。"""
    data = _normalize_completion_data(payload)
    if not str(data.get("shift") or "").strip():
        return JSONResponse(status_code=400,
                            content={"ok": False, "message": "缺少班次（shift，如 夜班）"})
    result = signoff_service.submit_completion(data)
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    return result


@router.post("/api/concrete/signoff/shift-completion", response_model=None)
def submit_completion_alias(payload: CompletionIn) -> Any:
    return submit_completion(payload)


@router.post("/api/daily_log/shift-completion", response_model=None)
def submit_daily_shift_completion(payload: CompletionIn) -> Any:
    """作业日志侧的语义别名：领班提交本班砼浇筑实际完成量。"""
    return submit_completion(payload)
