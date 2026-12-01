"""班次批量签收领域规则的单元/并发回归测试（python -m unittest discover -s tests）。

不依赖 HTTP 与第三方测试库：直接驱动 ShiftSignoffService，
数据库使用临时 SQLite，每个用例前清空 modules 表并重新播种。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

# 必须在导入 app.store 之前指定临时库。
_TMP_DIR = tempfile.mkdtemp(prefix="signoff-unittest-")
os.environ["WORKBENCH_DB"] = str(Path(_TMP_DIR) / "test-workbench.sqlite3")

from app.seed import SEED_ROWS  # noqa: E402
from app.services.concrete import ConcreteService  # noqa: E402
from app.services.daily_log import DailyLogService  # noqa: E402
from app.services.shift_signoff import signoff_service as signoff  # noqa: E402
from app.store import store  # noqa: E402


def reset_store() -> None:
    with closing(store.connect()) as db, db:
        db.execute("DELETE FROM modules")
        db.executemany(
            "INSERT INTO modules (name, records) VALUES (?, ?)",
            [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
        )


def make_concrete(code: str, volume: int) -> dict:
    entry, missing = ConcreteService().create_entry({
        "浇筑部位": f"{code} 浇筑段",
        "浇筑方量": volume,
        "配合比编号": f"C30-{code}",
        "登记编号": code,
        "负责人": "测试领班",
    })
    assert entry is not None and not missing, (code, missing)
    return entry


class ShiftSignoffTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_store()

    def test_narrative_flow_16_then_24_and_p41_once(self) -> None:
        make_concrete("P41", 12)
        make_concrete("P42", 8)
        make_concrete("P43", 4)

        orig = "NIGHT-ORIG"
        first = signoff.submit_batch({
            "batch_no": orig, "shift": "夜班", "shift_date": "2026-12-01",
            "foreman": "周领班", "fault": "interrupt",
            "items": [
                {"code": "P41", "quantity": 12},
                {"code": "P42", "quantity": 8},
                {"code": "P43", "quantity": 4},
            ],
        })
        self.assertTrue(first["ok"])
        self.assertTrue(first["interrupted"])
        self.assertEqual(first["batch"]["response_state"], "响应中断")

        # 中断后重送同一原批：幂等回放，不新增回执。
        retry = signoff.retry_batch(orig)
        self.assertTrue(retry["replayed"])
        p41_before = signoff.list_receipts(record_code="P41")
        self.assertEqual(len(p41_before), 1)
        self.assertEqual(p41_before[0]["volume"], 12)
        p41_rc = p41_before[0]["receipt_no"]

        # 领班更正 P42：8 -> 本班 6，2 方转下一班。
        corrected = signoff.correct_item(orig, {
            "ref": "P42", "quantity": 6, "checked_quantity": 8,
            "transfer_quantity": 2, "transfer_shift": "下一班",
        })
        self.assertTrue(corrected["ok"], corrected.get("message"))

        # P41、P43 办结后凭回执提交日志 = 16 方。
        completion = signoff.submit_completion({
            "shift": "夜班", "shift_date": "2026-12-01",
            "record_codes": ["P41", "P43"],
        })
        self.assertTrue(completion["ok"], completion.get("message"))
        self.assertEqual(completion["completion"]["volume"], 16)
        self.assertEqual(completion["completion"]["receipt_count"], 2)
        log_id = completion["log_entry"]["id"]
        submitted = DailyLogService().run_action(log_id, "提交日志")
        self.assertIsNotNone(submitted[0])
        self.assertEqual(submitted[0]["status"], "已确认")

        # 下一班从自己的批次认领 P42 的 2 方。
        nxt = signoff.submit_batch({
            "batch_no": "NEXT-P42", "shift": "下一班", "shift_date": "2026-12-01",
            "items": [{"code": "P42", "quantity": 2}],
        })
        self.assertTrue(nxt["ok"], nxt.get("message"))
        self.assertEqual(nxt["batch"]["items"][0]["state"], "已签收")

        overview = signoff.overview()
        ledgers = {r["code"]: r for r in overview["records"]}
        self.assertEqual(
            {(a["shift"], a["quantity"]) for a in ledgers["P42"]["allocations"]},
            {("夜班", 6.0), ("下一班", 2.0)},
        )
        night_vol = sum(
            r["volume"] for r in signoff.list_receipts(shift="夜班")
            if r["record_code"] in ("P41", "P42", "P43")
        )
        next_vol = sum(
            r["volume"] for r in signoff.list_receipts(shift="下一班")
            if r["record_code"] in ("P41", "P42", "P43")
        )
        self.assertEqual((night_vol, next_vol), (22, 2))
        self.assertLessEqual(night_vol + next_vol, 24)

        # 最终再次重送原批查 P41：12 方只有一条回执。
        again = signoff.submit_batch({
            "batch_no": orig, "shift": "夜班",
            "items": [{"code": "P41", "quantity": 12}],
        })
        self.assertTrue(again["replayed"])
        p41_after = signoff.list_receipts(record_code="P41")
        self.assertEqual(len(p41_after), 1)
        self.assertEqual(p41_after[0]["volume"], 12)
        self.assertEqual(p41_after[0]["receipt_no"], p41_rc)

        transfer = next(t for t in signoff._doc_or_empty()["transfers"]
                        if t["record_code"] == "P42")
        self.assertEqual(transfer["state"], "已认领")
        self.assertEqual(transfer["claim_receipt_no"],
                         nxt["batch"]["items"][0]["receipt_no"])

    def test_withdrawn_record_cannot_count(self) -> None:
        p40 = make_concrete("P40", 5)
        ConcreteService().run_action(p40["id"], "撤回记录")
        result = signoff.submit_batch({
            "batch_no": "B-W", "shift": "夜班",
            "items": [{"code": "P40", "quantity": 5}],
        })
        item = result["batch"]["items"][0]
        self.assertEqual(item["state"], "已撤回")
        self.assertIsNone(item["receipt_no"])
        self.assertEqual(signoff.list_receipts(record_code="P40"), [])

    def test_concurrent_same_segment_one_winner(self) -> None:
        make_concrete("P44", 6)
        barrier = threading.Barrier(2)
        outcomes: dict[str, dict] = {}

        def submit(batch_no: str, shift: str) -> None:
            barrier.wait()
            outcomes[batch_no] = signoff.submit_batch({
                "batch_no": batch_no, "shift": shift,
                "items": [{"code": "P44", "quantity": 6}],
            })

        threads = [
            threading.Thread(target=submit, args=("RACE-N", "夜班")),
            threading.Thread(target=submit, args=("RACE-D", "白班")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        states = [body["batch"]["items"][0]["state"] for body in outcomes.values()]
        self.assertEqual(states.count("已签收"), 1, states)
        self.assertEqual(states.count("冲突"), 1, states)
        receipts = signoff.list_receipts(record_code="P44")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["volume"], 6)
        loser = next(body["batch"]["items"][0] for body in outcomes.values()
                     if body["batch"]["items"][0]["state"] == "冲突")
        self.assertTrue(loser["other_allocations"])
        self.assertEqual(loser["other_allocations"][0]["quantity"], 6)

    def test_router_accepts_alias_payload_shapes(self) -> None:
        from app.routers.signoff import BatchSubmitIn, _normalize_batch_data

        payload = BatchSubmitIn(
            shift_name="夜班",
            batch_id="ALIAS-1",
            records=[{"code": "P46", "volume": 3, "record_id": 12}],
        )
        data = _normalize_batch_data(payload)
        self.assertEqual(data["shift"], "夜班")
        self.assertEqual(data["batch_no"], "ALIAS-1")
        self.assertEqual(data["items"][0]["quantity"], 3)
        self.assertEqual(data["items"][0]["id"], 12)

    def test_chinese_summary_keys(self) -> None:
        make_concrete("P46", 3)
        result = signoff.submit_batch({
            "batch_no": "B-P46", "shift": "夜班",
            "items": [{"code": "P46", "quantity": 3}],
        })
        self.assertTrue(result["ok"], result.get("message"))
        overview = signoff.overview()
        self.assertIn("已签收方量", overview["summary_cn"])
        self.assertGreaterEqual(overview["summary_cn"]["已签收方量"], 3)

    def test_completion_default_scope_is_shift_today(self) -> None:
        make_concrete("P51", 7)
        signoff.submit_batch({
            "batch_no": "B-P51", "shift": "夜班", "shift_date": "2026-12-01",
            "items": [{"code": "P51", "quantity": 7}],
        })
        completion = signoff.submit_completion({"shift": "夜班", "shift_date": "2026-12-01"})
        self.assertTrue(completion["ok"])
        self.assertEqual(completion["completion"]["volume"], 7)
        # 默认范围排除已提交回执，第二次没有新回执可提交。
        second = signoff.submit_completion({"shift": "夜班", "shift_date": "2026-12-01"})
        self.assertFalse(second["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
