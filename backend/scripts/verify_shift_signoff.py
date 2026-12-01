#!/usr/bin/env python3
"""夜班砼浇筑·班次批量签收 端到端验收脚本（仅用标准库）。

按任务叙述的顺序驱动真实 HTTP 接口，逐条核对：

1. 夜班勾选 P41=12、P42=8、P43=4 提交原批，响应中断（504/断连）后服务端仍已登记；
2. 领班更正 P42：本班 6 方，2 方划给下一班；
3. 先让 P41、P43 办结，凭两条回执提交作业日志实际完成量，应为 16 方；
4. P42 接班批次与原批重送交错，两班分摊 P42=6+2，P41~P43 两班合计恰好 24 方（不超过 24）；
5. 答复中断后重送同一原批查 P41，已登记的 12 方只有一条回执，绝不重复加；
6. 已撤回未签收的 P40 不计入；两班同时抢 P44 同一段 6 方，只记给一个实际施工班次；
7. 真实 TCP 断连模拟 + 原批重送幂等；批次/回执/汇总查询完整可查。

用法：
    backend/.venv/bin/python backend/scripts/verify_shift_signoff.py
    # 或对已运行的服务验收：
    python3 verify_shift_signoff.py --base-url http://127.0.0.1:8000
脚本默认在临时 SQLite 上自行启动一个 uvicorn（端口 8013），结束后清理。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_PORT = 8013
SHIFT_DATE = "2026-12-01"
ORIG_BATCH = "NIGHT-ORIG-P41-P42-P43"
NEXT_BATCH = "NEXT-SHIFT-P42-CLAIM"
DROP_BATCH = "NIGHT-DROP-P45"

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  ❌ {name} {('— ' + detail) if detail else ''}")


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def request(self, method: str, path: str, body=None, timeout: float = 15):
        # 查询串里的中文（如 ?shift=夜班）需要百分号编码；已编码的 % 保持原样。
        path = urllib.parse.quote(path, safe=":/?&=%")
        url = self.base + path
        data = None
        headers = {"Content-Type": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                payload = {"_raw": raw}
            return exc.code, payload
        except (urllib.error.URLError, OSError) as exc:
            return 0, {"_transport_error": str(exc)}

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=None):
        return self.request("POST", path, body if body is not None else {})


def wait_health(client: Client, timeout: float = 30) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, body = client.get("/api/health")
        if status == 200 and isinstance(body, dict) and body.get("ok"):
            return True
        time.sleep(0.4)
    return False


def wait_batch(client: Client, batch_no: str, timeout: float = 10):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        status, body = client.get(f"/api/concrete/signoff/batches/{urllib.parse.quote(batch_no)}")
        if status == 200 and body and body.get("batch"):
            return body["batch"]
        last = (status, body)
        time.sleep(0.25)
    print(f"  … 等待批次 {batch_no} 落库超时：{last}")
    return None


def ensure_concrete(client: Client, code: str, volume: int) -> dict:
    """复用已有同编号记录（对外部服务重跑友好），否则登记一条。"""
    status, body = client.get("/api/concrete?size=200")
    rows = body.get("items", []) if status == 200 else []
    for row in rows:
        if str(row.get("登记编号")) == code:
            print(f"  · 复用已有砼浇筑记录 {code} id={row['id']} 方量={row.get('浇筑方量')}")
            return row
    status, body = client.post("/api/concrete", {
        "values": {
            "浇筑部位": f"{code} 浇筑段（夜班验收）",
            "浇筑方量": volume,
            "配合比编号": f"C30-{code}",
            "养护方式": "覆盖洒水养护",
            "登记编号": code,
            "负责人": "夜班领班周建国",
            "附注": f"验收场景记录 {code}",
        }
    })
    if status != 200 or not body.get("ok"):
        raise RuntimeError(f"登记 {code} 失败：{status} {body}")
    print(f"  · 登记砼浇筑记录 {code}={volume} 方 id={body['entry']['id']}")
    return body["entry"]


def raw_socket_post_drop(base_url: str, path: str, body: dict) -> None:
    """发送完整请求后立即关闭连接、不读响应，模拟「请求已提交但当班没收到答复」。"""
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    head = (
        f"POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        f"Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
    ).encode("ascii")
    sock = socket.create_connection((host, port), timeout=5)
    try:
        sock.sendall(head + payload)
        time.sleep(0.15)  # 给服务端一点读完并处理的时间，客户端仍不读取响应
    finally:
        sock.close()


def spawn_server(port: int):
    venv_py = BACKEND_DIR / ".venv" / "bin" / "python"
    python = str(venv_py) if venv_py.exists() else sys.executable
    db_dir = Path(tempfile.mkdtemp(prefix="signoff-verify-"))
    db_path = db_dir / "workbench.sqlite3"
    log_path = db_dir / "uvicorn.log"
    env = os.environ.copy()
    env["WORKBENCH_DB"] = str(db_path)
    env["PYTHONUNBUFFERED"] = "1"
    log_f = open(log_path, "wb")  # noqa: SIM115 - 脚本生命周期内持有
    proc = subprocess.Popen(
        [python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(BACKEND_DIR), env=env, stdout=log_f, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, log_path


def main() -> int:
    parser = argparse.ArgumentParser(description="夜班砼班次签收端到端验收")
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL"),
                        help="已运行服务地址；不给则自行在临时库启动 uvicorn")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    proc = None
    log_path = None
    if args.base_url:
        base_url = args.base_url.rstrip("/")
        print(f"== 对已有服务验收：{base_url} ==")
    else:
        base_url = f"http://127.0.0.1:{args.port}"
        print(f"== 临时库启动后端：{base_url}（cwd={BACKEND_DIR}）==")
        proc, log_path = spawn_server(args.port)

    client = Client(base_url)
    try:
        if not wait_health(client):
            print("❌ 后端健康检查失败")
            if log_path:
                print(Path(log_path).read_text(errors="replace")[-3000:])
            return 2

        print("\n[0] 准备 P41/P42/P43 及辅助记录")
        p41 = ensure_concrete(client, "P41", 12)
        p42 = ensure_concrete(client, "P42", 8)
        p43 = ensure_concrete(client, "P43", 4)
        p40 = ensure_concrete(client, "P40", 5)
        p44 = ensure_concrete(client, "P44", 6)
        p45 = ensure_concrete(client, "P45", 5)

        # P40：已撤回（且未签收）。
        st, act = client.post(f"/api/concrete/{p40['id']}/actions", {"action": "撤回记录"})
        check("P40 先撤回", st == 200 and act.get("ok") and act["entry"]["status"] == "已撤回", str(act)[:200])

        print("\n[1] 夜班原批勾选 P41=12/P42=8/P43=4，提交即遭遇答复中断")
        orig_body = {
            "batch_no": ORIG_BATCH,
            "shift": "夜班",
            "shift_date": SHIFT_DATE,
            "foreman": "夜班领班周建国",
            "note": "夜班浇筑批量签收原批",
            "items": [
                {"code": "P41", "quantity": 12, "checked_quantity": 12},
                {"code": "P42", "quantity": 8, "checked_quantity": 8},
                {"code": "P43", "quantity": 4, "checked_quantity": 4},
            ],
            "fault": "interrupt",
        }
        st, interrupted = client.post("/api/concrete/signoff/batches", orig_body)
        check("中断请求返回 504 且标记 interrupted",
              st == 504 and isinstance(interrupted, dict) and interrupted.get("interrupted") is True,
              f"status={st} body={str(interrupted)[:200]}")

        orig = wait_batch(client, ORIG_BATCH)
        check("中断后原批在服务端可查（已持久化）", orig is not None)
        if orig is None:
            print("原批未落库，终止验收。服务器日志末尾：")
            if log_path is not None:
                print(Path(log_path).read_text(errors="replace")[-4000:])
            return 2
        items = {i["record_code"]: i for i in orig.get("items", [])}
        check("原批含 3 个条目", len(items) == 3, str(list(items)))
        check("P41 已登记 12 方、回执已生成",
              items.get("P41", {}).get("state") == "已签收"
              and items["P41"]["granted_quantity"] == 12
              and bool(items["P41"].get("receipt_no")), str(items.get("P41")))
        check("P42 中断前按勾选量登记 8 方",
              items.get("P42", {}).get("granted_quantity") == 8, str(items.get("P42")))
        check("P43 已登记 4 方",
              items.get("P43", {}).get("state") == "已签收"
              and items["P43"]["granted_quantity"] == 4, str(items.get("P43")))
        p41_receipt_no = items["P41"]["receipt_no"]

        print("\n[2] 确认中领班更正 P42：本班 6 方，2 方交给下一班")
        st, cor = client.post(f"/api/concrete/signoff/batches/{ORIG_BATCH}/correct", {
            "ref": "P42", "quantity": 6, "checked_quantity": 8,
            "transfer_quantity": 2, "transfer_shift": "下一班",
            "note": "P42 实际本班完成 6 方，余 2 方交下一班认领",
        })
        check("更正接口成功", st == 200 and cor.get("ok") is True, f"{st} {str(cor)[:200]}")
        orig = wait_batch(client, ORIG_BATCH)
        items = {i["record_code"]: i for i in orig["items"]}
        i42 = items["P42"]
        check("P42 本班分量更正为 6", i42["granted_quantity"] == 6, str(i42))
        check("P42 转班 2 方指向「下一班」",
              i42.get("transfer_quantity") == 2 and i42.get("transfer_shift") == "下一班", str(i42))
        st, rc_body = client.get(f"/api/concrete/signoff/receipts?record_code=P42")
        p42_rc = next((r for r in rc_body["items"] if r["batch_no"] == ORIG_BATCH), None)
        check("P42 回执量更正为 6 且保留更正审计",
              p42_rc is not None and p42_rc["volume"] == 6
              and p42_rc.get("original_volume") == 8 and len(p42_rc.get("adjustments", [])) >= 1,
              str(p42_rc))

        print("\n[3] 先让 P41、P43 办结，凭回执提交作业日志，应得 16 方")
        st, g41 = client.get(f"/api/concrete/{p41['id']}")
        check("P41 记录办结（已确认）", st == 200 and g41.get("status") == "已确认", g41.get("status"))
        st, g43 = client.get(f"/api/concrete/{p43['id']}")
        check("P43 记录办结（已确认）", st == 200 and g43.get("status") == "已确认", g43.get("status"))
        st, g42 = client.get(f"/api/concrete/{p42['id']}")
        check("P42 部分签收后保持待确认（未提前办结）", g42.get("status") == "待确认", g42.get("status"))

        st, comp = client.post("/api/concrete/signoff/shift-completions", {
            "shift": "夜班", "shift_date": SHIFT_DATE,
            "record_codes": ["P41", "P43"], "foreman": "夜班领班周建国",
            "note": "P41、P43 已办结，凭回执提交本班实际完成量",
        })
        check("作业日志完成量提交成功", st == 200 and comp.get("ok") is True, f"{st} {str(comp)[:200]}")
        completion = comp.get("completion") or {}
        log_entry = comp.get("log_entry") or {}
        check("提交日志应得 16 方（12+4）",
              completion.get("volume") == 16 and completion.get("receipt_count") == 2,
              f"volume={completion.get('volume')} count={completion.get('receipt_count')}")
        content = log_entry.get("作业内容", "")
        check("日志逐条写明 P41=12、P43=4 与回执号",
              "P41" in content and "12" in content and "P43" in content and "4" in content
              and p41_receipt_no in content and "RC-" in content, content[:200])
        st, logs = client.get("/api/daily_log?size=200")
        log_row = next((r for r in logs.get("items", []) if r.get("id") == log_entry.get("id")), None)
        check("作业日志列表可查到回写条目且结构化方量=16",
              log_row is not None and (log_row.get("signoff") or {}).get("volume") == 16,
              str(log_row.get("signoff") if log_row else None))
        st, submitted = client.post(f"/api/daily_log/{log_entry['id']}/actions", {"action": "提交日志"})
        check("领班在作业日志执行「提交日志」后状态为已确认",
              st == 200 and submitted.get("ok") and submitted["entry"]["status"] == "已确认",
              str(submitted)[:200])

        snap = client.get("/api/concrete/signoff")[1]
        night_todo = next((r for r in snap.get("daily_log_todos", [])
                           if (r.get("signoff") or {}).get("todo_key", "").endswith(f"夜班:{SHIFT_DATE}")), None)
        check("签收结果已回写作业日志待办（夜班逐条回执聚合）",
              night_todo is not None and (night_todo.get("signoff") or {}).get("receipt_count") == 3
              and (night_todo.get("signoff") or {}).get("volume") == 22,
              str((night_todo or {}).get("signoff")))

        print("\n[4] P42 接班批次与原批重送交错，核对两班合计 ≤ 24 方")
        barrier = threading.Barrier(2)
        race_out: dict[str, tuple[int, dict]] = {}

        def next_claim():
            barrier.wait()
            race_out["next"] = client.post("/api/concrete/signoff/batches", {
                "batch_no": NEXT_BATCH, "shift": "下一班", "shift_date": SHIFT_DATE,
                "foreman": "接班领班李涛",
                "items": [{"code": "P42", "quantity": 2}],
            })

        def retry_orig():
            barrier.wait()
            race_out["retry"] = client.post(f"/api/concrete/signoff/batches/{ORIG_BATCH}/retry", {})

        t1 = threading.Thread(target=next_claim)
        t2 = threading.Thread(target=retry_orig)
        t1.start(); t2.start(); t1.join(timeout=20); t2.join(timeout=20)
        nst, nbody = race_out.get("next", (0, {}))
        rst, rbody = race_out.get("retry", (0, {}))
        check("下一班自有批次认领 P42 的 2 方成功",
              nst == 200 and nbody.get("ok") and nbody["batch"]["items"][0]["state"] == "已签收"
              and nbody["batch"]["items"][0]["granted_quantity"] == 2, str(nbody)[:200])
        next_p42_receipt = nbody["batch"]["items"][0].get("receipt_no")
        check("交错中的原批重送幂等回放",
              rst == 200 and rbody.get("replayed") is True
              and any(i["record_code"] == "P41" and i.get("receipt_no") == p41_receipt_no
                      for i in rbody["batch"]["items"]), str(rbody)[:200])

        ov = client.get("/api/concrete/signoff/overview")[1]
        rec42 = next(r for r in ov["records"] if r["code"] == "P42")
        alloc = {(a["shift"], a["quantity"]): a for a in rec42["allocations"]}
        check("P42 分摊为 夜班 6 + 下一班 2（本班已有签收仍归本班）",
              ("夜班", 6.0) in alloc and ("下一班", 2.0) in alloc
              and len(rec42["allocations"]) == 2 and rec42["signed_quantity"] == 8,
              str(rec42["allocations"]))
        # 重新拉取快照确认 2 方划转已被下一班认领勾销。
        snap2 = client.get("/api/concrete/signoff")[1]
        transfer = next((t for t in snap2.get("transfers", []) if t.get("record_code") == "P42"), None)
        next_p42_receipt = nbody["batch"]["items"][0].get("receipt_no")
        check("2 方转班额度被下一班认领并勾销",
              transfer is not None and transfer["state"] == "已认领"
              and transfer.get("claim_receipt_no") == next_p42_receipt, str(transfer))

        receipts_p123 = client.get("/api/concrete/signoff/receipts")[1]["items"]
        night_vol = sum(r["volume"] for r in receipts_p123
                        if r["shift"] == "夜班" and r["record_code"] in ("P41", "P42", "P43"))
        next_vol = sum(r["volume"] for r in receipts_p123
                       if r["shift"] == "下一班" and r["record_code"] in ("P41", "P42", "P43"))
        p123_total = sum(r["volume"] for r in receipts_p123 if r["record_code"] in ("P41", "P42", "P43"))
        check("夜班 P41+P42+P43 实际=22（12+6+4）", night_vol == 22, f"night={night_vol}")
        check("下一班 P42=2", next_vol == 2, f"next={next_vol}")
        check("两个班加起来 = 24 且不超过申报总量 24",
              night_vol + next_vol == 24 and p123_total == 24 and night_vol + next_vol <= 24,
              f"night={night_vol} next={next_vol} total={p123_total}")

        print("\n[5] 答复中断后重送原批查 P41：已登记的 12 方不能再加一次")
        st, retry = client.post(f"/api/concrete/signoff/batches/{ORIG_BATCH}/retry", {})
        check("原批 retry 返回 replayed", st == 200 and retry.get("replayed") is True, str(retry)[:160])
        st, p41rc = client.get("/api/concrete/signoff/receipts?record_code=P41")
        p41_receipts = p41rc["items"]
        check("P41 全局只有一条回执且仍是 12 方、回执号不变",
              len(p41_receipts) == 1 and p41_receipts[0]["volume"] == 12
              and p41_receipts[0]["receipt_no"] == p41_receipt_no, str(p41_receipts))
        st, replay_same = client.post("/api/concrete/signoff/batches", orig_body)  # 带 fault 也应只回放
        check("用原批号再次提交（含中断标记）仍幂等",
              st == 200 and replay_same.get("replayed") is True, f"status={st}")
        st, p41rc2 = client.get("/api/concrete/signoff/receipts?record_code=P41")
        check("重送后 P41 回执仍只有一条 12 方",
              len(p41rc2["items"]) == 1 and p41rc2["items"][0]["volume"] == 12, str(p41rc2["items"]))
        bd = client.get(f"/api/concrete/signoff/batches/{ORIG_BATCH}")[1]["batch"]
        bd_p41 = next(i for i in bd["items"] if i["record_code"] == "P41")
        check("批次详情中 P41 仍指向原回执", bd_p41.get("receipt_no") == p41_receipt_no
              and bd_p41["granted_quantity"] == 12, str(bd_p41))
        check("批次汇总可查已签 22 / 转班 2",
              bd["totals"]["signed_quantity"] == 22 and bd["totals"]["transfer_quantity"] == 2,
              str(bd["totals"]))

        print("\n[6] 已撤回未签收记录不能计入当班完成量")
        st, wb = client.post("/api/concrete/signoff/batches", {
            "batch_no": "NIGHT-BATCH-P40-WITHDRAWN", "shift": "夜班", "shift_date": SHIFT_DATE,
            "items": [{"code": "P40", "quantity": 5}],
        })
        witem = wb["batch"]["items"][0]
        check("P40 批次条目被拒绝（已撤回）", witem["state"] == "已撤回" and not witem.get("receipt_no"), str(witem))
        st, p40rc = client.get("/api/concrete/signoff/receipts?record_code=P40")
        check("P40 没有任何回执", p40rc["total"] == 0, str(p40rc["items"]))

        print("\n[7] 两班同时提交同一段 P44=6 方，只能记给一个实际施工班次")
        barrier2 = threading.Barrier(2)
        race44: dict[str, tuple[int, dict]] = {}

        def race44_submit(key: str, shift: str):
            barrier2.wait()
            race44[key] = client.post("/api/concrete/signoff/batches", {
                "batch_no": key, "shift": shift,
                "items": [{"code": "P44", "quantity": 6}],
            })

        threads = [
            threading.Thread(target=race44_submit, args=("RACE-P44-NIGHT", "夜班")),
            threading.Thread(target=race44_submit, args=("RACE-P44-DAY", "白班")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        outcomes = []
        for key, (stt, body) in race44.items():
            item = body["batch"]["items"][0]
            outcomes.append((key, item["state"], item["granted_quantity"], item))
        winners = [o for o in outcomes if o[1] == "已签收"]
        losers = [o for o in outcomes if o[1] == "冲突"]
        check("并发结果恰为一个班次签收、另一个冲突",
              len(winners) == 1 and winners[0][2] == 6 and len(losers) == 1,
              str([(o[0], o[1], o[2]) for o in outcomes]))
        st, p44rc = client.get("/api/concrete/signoff/receipts?record_code=P44")
        check("P44 台账只登记 6 方（未因并发双记）",
              len(p44rc["items"]) == 1 and p44rc["items"][0]["volume"] == 6, str(p44rc["items"]))
        if losers:
            loser_item = losers[0][3]
            check("冲突条目可查「实际归入其他班」的分配",
                  bool(loser_item.get("other_allocations"))
                  and loser_item["other_allocations"][0]["quantity"] == 6,
                  str(loser_item.get("other_allocations")))

        print("\n[8] 真实 TCP 断连模拟：P45 请求已提交、客户端没收到答复，重送原批幂等")
        raw_socket_post_drop(base_url, "/api/concrete/signoff/batches", {
            "batch_no": DROP_BATCH, "shift": "夜班", "shift_date": SHIFT_DATE,
            "items": [{"code": "P45", "quantity": 5}],
        })
        drop_batch = wait_batch(client, DROP_BATCH, timeout=10)
        check("断连后服务端仍完成 P45 登记",
              drop_batch is not None and drop_batch["items"][0]["state"] == "已签收"
              and drop_batch["items"][0]["granted_quantity"] == 5,
              str(drop_batch and drop_batch["items"]))
        st, drop_retry = client.post("/api/concrete/signoff/batches", {
            "batch_no": DROP_BATCH, "shift": "夜班", "shift_date": SHIFT_DATE,
            "items": [{"code": "P45", "quantity": 5}],
        })
        check("断连原批重送标记 replayed", st == 200 and drop_retry.get("replayed") is True, str(drop_retry)[:160])
        st, p45rc = client.get("/api/concrete/signoff/receipts?record_code=P45")
        check("P45 只有一条 5 方回执", len(p45rc["items"]) == 1 and p45rc["items"][0]["volume"] == 5,
              str(p45rc["items"]))

        print("\n[9] 综合查询能力与中文汇总键")
        ov = client.get("/api/concrete/signoff/overview")[1]
        cn = ov.get("summary_cn", {})
        check("overview 提供已签/欠签/转班/冲突中文汇总",
              all(k in cn for k in ("已签收方量", "仍欠签方量", "待认领转班方量", "归入其他班或冲突方量")),
              str(cn))
        check("汇总中 P41~P43 已签总量 24", cn.get("已签收方量", 0) >= 24, str(cn))
        st, batches = client.get("/api/concrete/signoff/batches?shift=夜班")
        check("按班次可查批次列表", st == 200 and any(b["batch_no"] == ORIG_BATCH for b in batches["items"]),
              f"total={batches.get('total')}")
        st, comps = client.get("/api/concrete/signoff/completions")
        check("完成量提交记录可查且含 16 方那条",
              st == 200 and any(c["volume"] == 16 and c["completion_no"] == completion["completion_no"]
                                 for c in comps["items"]), str(comps.get("total")))

    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            print(f"\n服务器日志：{log_path}")

    print(f"\n================ 验收结果：{PASS} 通过 / {FAIL} 失败 ================")
    if FAIL:
        print("失败项：")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("夜班砼班次签收全流程断言全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
