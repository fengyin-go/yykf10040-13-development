# 施工作业日志台

施工员、监理和项目经理协同填报每日作业日志、核对工序验收、追踪材料进场与设备调度。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 作业日志 | `daily_log` | 日志 | 施工日期、施工部位、作业内容 |
| 材料进场 | `material_in` | 材料进场 | 材料名称、规格型号、进场数量 |
| 设备调度 | `equipment` | 设备 | 设备名称、设备型号、调度时间 |
| 工序验收 | `inspection` | 工序验收 | 工序名称、验收日期、验收结果 |
| 安全检查 | `safety` | 安全检查 | 检查日期、检查部位、隐患描述 |
| 班组登记 | `worker` | 班组 | 班组名称、值班日期、出勤人数 |
| 砼浇筑记录 | `concrete` | 砼浇筑 | 浇筑部位、浇筑方量、配合比编号 |
| 钢筋验收 | `rebar` | 钢筋验收 | 验收部位、规格等级、绑扎间距 |
| 模板拆除 | `formwork` | 模板拆除 | 拆除部位、浇筑日期、养护天数 |
| 检测报告 | `test_report` | 检测报告 | 报告编号、检测项目、检测结果 |
| 变更签证 | `change_order` | 变更签证 | 变更内容、变更原因、工程量增减 |
| 气象观测 | `weather_log` | 气象观测 | 观测时间、温度读数、风速等级 |
| 余料退场 | `material_out` | 余料退场 | 材料名称、退场数量、退场原因 |
| 节点计划 | `milestone` | 节点计划 | 节点名称、计划日期、实际日期 |
| 现场影像 | `photo_log` | 现场影像 | 拍摄日期、拍摄部位、影像描述 |
| 分包管理 | `subcontractor` | 分包管理 | 分包单位、承包范围、进场日期 |
| 工器具领用 | `tooling` | 工器具 | 工具名称、规格型号、领用数量 |
| 止水节点 | `water_stop` | 止水节点 | 节点部位、止水材料、施工日期 |
| 整改记录 | `rectify` | 整改记录 | 整改事项、责任班组、整改期限 |
| 竣工移交 | `completion` | 竣工移交 | 移交项目、移交日期、接收单位 |

## 砼浇筑·班次批量签收

砼浇筑模块在通用记录/动作之外，新增了一套「班次批量签收」领域能力（后端
`app/services/shift_signoff.py` + `app/routers/signoff.py`，前端
`frontend/src/views/ConcreteSignoffPanel.vue`，砼浇筑页右上角「班次批量签收」入口）。

业务闭环：

1. 领班在签收台勾选本班**实际完成**的浇筑记录（如夜班 P41=12 方、P42=8 方、P43=4 方），
   填写班次/日期/领班和**批次号**后批量提交；系统为「每条记录 × 每个班次」生成一条
   逐条可查的**浇筑签收回执**（回执号 `RC-日期-序号`）。
2. 确认中可直接在勾选表更正分量并把差额划给下一班（P42 8 方 → 本班 6 方、转出 2 方）；
   转班登记为「待认领」划转，下一班从**自己的批次**认领这 2 方后自动勾销，
   本班已签的 6 方仍归本班。
3. 批次请求响应中断时，客户端用**同一个批次号**重送：服务端按 `batch_no` 幂等回放，
   已登记回执（P41 的 12 方）不会重复计数；批次详情同时给出已签、欠签/余量、
   转班和「实际归入其他班」的分配。
4. 每个浇筑记录按申报方量做容量约束，所有批次在 `BEGIN IMMEDIATE` 事务内提交；
   两班并发抢同一段浇筑量时 SQLite 写锁串行化，只有先提交的实际施工班次登记成功，
   另一方得到带 `other_allocations` 的冲突结果。已撤回且未签收的记录禁止入批。
5. 每次签收/更正都会把该班次全部回执聚合回写一条 `daily_log` 作业日志**待办**
   （`signoff.kind=concrete_shift_todo`）；领班再凭回执调用完成量提交，生成逐条
   列示回执编号与方量的作业日志（`signoff.kind=concrete_shift_completion`，含
   `volume` 合计），随后可在作业日志模块执行「提交日志」确认。

主要接口（均返回 JSON；业务失败保持 `{ok:false,message}`，中断演练返回 504）：

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/concrete/signoff` | 签收台全量快照：记录台账、班次汇总、批次、回执、转班、回写 |
| `GET /api/concrete/signoff/overview` | 容量/已签/欠签/转班/冲突汇总（含中文汇总键） |
| `GET /api/concrete/signoff/records` | 每条浇筑记录的申报量、已签、剩余与各班分配 |
| `GET /api/concrete/signoff/receipts?record_code=P41&shift=夜班&batch_no=` | 逐条回执查询 |
| `GET /api/concrete/signoff/batches?shift=` / `GET .../batches/{batch_no}` | 批次列表 / 原批详情（含每条目状态与归班信息） |
| `POST /api/concrete/signoff/batches` | 提交批次，体如 `{batch_no, shift, shift_date, foreman, items:[{code:"P41", quantity:12}]}`；同号重送幂等 |
| `POST /api/concrete/signoff/batches/{batch_no}/retry`（`/resend` 别名） | 中断后重送原批 |
| `POST /api/concrete/signoff/batches/{batch_no}/correct` | 确认中更正条目分量/转班差额 |
| `POST /api/concrete/signoff/shift-completions` | 凭回执提交本班实际完成量并回写作业日志 |
| `GET /api/concrete/signoff/completions` | 完成量提交记录 |

接口兼容 `records/details/lines`、`volume/amount`、`record_id`、`shift_name`、
`batch_id/request_id/idempotency_key` 等同义字段，以及
`/api/concrete/signoff`、`/api/concrete/batch-signoff`、`/api/concrete/shift-signoff`、
`/api/signoff/batches`、`/api/daily_log/shift-completion` 等别名路径。
请求体带 `"fault":"interrupt"`（或头 `X-Signoff-Fault: interrupt`）可演练
「服务端已落库但应答中断」的 504 路径。

验收脚本（纯标准库，会在临时 SQLite 上自行启动 uvicorn，完整复现
P41/P42/P43 故事并断言 16 方、两班合计 24、P41 不重复、并发单赢、断连重送等 45 项）：

```bash
cd backend
.venv/bin/python scripts/verify_shift_signoff.py                 # 自动起临时服务
.venv/bin/python scripts/verify_shift_signoff.py --base-url http://127.0.0.1:8000
.venv/bin/python -m unittest discover -s tests -v              # 领域规则单测/并发测试
```

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
