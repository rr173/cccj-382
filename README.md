# 插画出版合作社 · 多币种发行清算后端

一个仅使用 Python 标准库（`http.server` + SQLite + `fractions.Fraction`）实现的本地 HTTP
清算服务，覆盖：

- 单一订单币种收款与逐件原币分消费；
- 交付批次冻结合同合作方比例（正有理数且总和为 `1`）；
- 同一件编号全局唯一、不可重复认领，收款总额原子防超收；
- 原币精确份额、冻结汇率换算、凭证内最大余数取整与件编号平局规则；
- 凭证差额单独留存、不拨付、不结转；
- 结算前取消、结算后迟到退款、已签凭证不可变；
- 未拨付退款直接扣减本件应付；
- 拨付按件编号升序结清，冲债视同结清；
- 已结清件退款时恢复原冲债债权顺序，并把现金实拨反向登记为同收款方、同币种可抵后账债权；
- 债权 FIFO、禁止跨币种抵销、未来应付不足保留余额；
- 拨付撤回与并发串行化、幂等键、HTTP 与整数分测试。
- **银行批量拨付与回执入账**：财务提交带唯一编号的批次，受理即按件号顺序占用应付并视为已交银行；
  同一批次可多次回报，实付按当初占用顺序逐件落账，未付部分仅对仍有效件恢复应付；退件与回执
  任意先后到达结果一致；服务重启后继续处理未决指令并识别已入账回报（见后文专章）。
- **预售履约**：仓库与版次资料、版次→唯一作品合同；到货登记与调拨两阶段（在途不属于任何仓）；
  预售单关联已有收款与合同、整单全额留额度（缺货也留足），同一收款可支持多单并与直接交付共享额度；
  受理次序优先的确定性重排方案（数量字典序最优 + 仓库偏好字典序平局），支持早单改派仓库（甲走西、乙走东）；
  装箱锁定（只能装当前安排给该单该仓的数量）、发货前拆箱、发货提交全局件编号并按发货时合同比例
  正式登记现有交付账；取消只释放未发额度与箱内库存；已发画册退件沿用现有清算业务；
  到货/调拨/装箱/拆箱/发货/取消全部业务 ID 幂等、可重启查询与请求重送。

## 运行

要求 Python 3.11+，无第三方依赖。

```bash
# 从 /workspace 目录
./scripts/run_tests.sh

# 启动 HTTP 服务（默认 127.0.0.1:8080，数据库 data/clearing.db）
./scripts/run_server.sh

# 或直接使用模块
python3 -m clearing_coop.http_server --host 127.0.0.1 --port 8080 --db data/clearing.db
```

健康检查：

```bash
curl -s http://127.0.0.1:8080/health
```

加载内置夹具（先启动服务）：

```bash
PORT=8099 DB=/tmp/clearing-demo.db ./scripts/run_server.sh
python3 scripts/load_fixture.py \
  --url http://127.0.0.1:8099 \
  --fixture fixtures/publishing_fixture.json
```

## 金额与有理数表示

- 所有 `amount_cents`、`piece_no`、拨付金额、债权金额均为整数“分”。
- 比例和汇率使用精确有理数：
  - `"1/3"`、`"0.25"` 等字符串按精确十进制/分数解析；
  - 或 `{"numerator": 1, "denominator": 3}`。
- 结算请求中的 `rates` 表示**每 1 个原币最小单位兑换多少目标币最小单位**的精确有理数。
  例如 `CNY -> USD` 的 `{"numerator": 7, "denominator": 50}` 表示 1 分人民币按
  `7/50` 换算为 `0.14` 美分；若两种货币均为两位小数，这与常用主币汇率数值一致。
- 原币份额和换算目标值始终保存 `numerator/denominator`，不使用浮点金额参与清算。

## HTTP API

所有请求/响应均为 JSON。写接口支持请求体字段或 `Idempotency-Key` 请求头携带
`idempotency_key`；相同键和相同请求体重放首次结果，不同请求体返回
`409 IDEMPOTENCY_KEY_CONFLICT`。

常用兼容别名：`POST /api/transactions`（收款录入）、`GET /api/transactions/{id}`、
`POST /api/settle`、`POST|GET /api/disbursements`、`POST /api/returns`
（有 `piece_no` 走指定件退件，否则按 `receipt_id` 自动选最新件）、
`POST /api/payouts/{id}/cancel`，以及 `GET /api/reconcile/voucher/{id}`、
`GET /api/reconcile/piece/{piece_no}`、`GET /api/reconcile/receipt/{receipt_id}`；
银行批量拨付使用 `POST /api/bank/batches`、`GET /api/bank/batches[/{id}]`、
`POST|GET /api/bank/batches/{id}/receipts`、`GET /api/bank/instructions/{id}`、`GET /api/bank/summary`。
`GET /` 或 `GET /api` 返回路由索引。

### 基础资料与交易录入

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/partners` | 登记合作方：`{partner_id, name?}` |
| `POST` | `/api/contracts` | 创建作品合同及当前合作方比例 |
| `PUT` | `/api/contracts/{contract_id}` | 修改当前合同比例；已交付批次的快照不变 |
| `GET` | `/api/partners`、`/api/contracts` | 列表 |
| `POST` | `/api/receipts`（别名 `/api/transactions`） | 录入一笔收款，只能有一个 `currency` |
| `GET` | `/api/receipts`、`/api/receipts/{receipt_id}` | 收款及已消费/可用分 |
| `GET` | `/api/receipts/{receipt_id}/reconciliation` | 收款侧独立对账：逐件编号、原币分、状态 |
| `POST` | `/api/deliveries` | 登记一批交付及逐件编号/原币分 |
| `GET` | `/api/deliveries`、`/api/deliveries/{delivery_id}` | 交付批次和冻结比例快照 |

合同比例示例：

```json
{
  "contract_id": "C1",
  "work_title": "插画集",
  "ratios": [
    {"partner_id": "P_A", "ratio": "1/2"},
    {"partner_id": "P_B", "ratio": {"numerator": 1, "denominator": 3}},
    {"partner_id": "P_C", "ratio": "1/6"}
  ]
}
```

服务端验证所有比例严格为正且 `Fraction` 求和恰为 `1`。登记交付时会把当时合同比例
复制到 `delivery_ratios`；之后修改合同不会影响历史批次和结算。

交付示例：

```json
{
  "delivery_id": "D1",
  "receipt_id": "R1",
  "contract_id": "C1",
  "delivered_at": "2026-01-15T09:00:00Z",
  "items": [
    {"piece_no": 9001, "amount_cents": 10000},
    {"piece_no": 9002, "amount_cents": 20000}
  ]
}
```

同一批次会在一个 `BEGIN IMMEDIATE` 事务内检查：

- `piece_no` 为全局正整数且未被任何批次认领；
- 批次内编号不重复；
- 每个相关收款的“已登记消费 + 本批请求消费”不超过收款金额。

任一检查失败，整批回滚，不会留下部分件或部分消费。

### 结算与取整

`POST /api/settlements`：

```json
{
  "voucher_id": "V2026-01-USD",
  "period_id": "2026-01",
  "target_currency": "USD",
  "frozen_at": "2026-02-01T00:00:00Z",
  "piece_nos": [9001, 9002],
  "rates": {"CNY": {"numerator": 7, "denominator": 50}}
}
```

- 不传 `piece_nos` 时，选择所有状态为 `delivered` 的件；可用 `until` 限定交付时间。
- `piece_nos` 可显式指定本期件；已结算、已取消或已退款的件返回 `409 PIECE_NOT_ELIGIBLE`。
- 每种原币都必须提供冻结汇率；汇率写入 `voucher_rates`，后续修改汇率不重折历史凭证。
- 一个凭证对应一个目标币；凭证行粒度为“凭证 × 全局件编号 × 合作方”。

对每一行精确目标值 `x_i`：

1. `floor_i = floor(x_i)`；
2. `F = floor(sum_i x_i)`；
3. 应多发整分数量 `D = F - sum_i floor_i`；
4. 按分数余数 `x_i - floor_i` 从大到小排序；余数相同按 `piece_no` 升序；
   若同一件的多个合作方份额余数仍相同，再按交付快照中的合作方位置、`partner_id`
   确定性排序；
5. 前 `D` 行各加 `1` 分，得到 `allocated_cents`；
6. `difference = sum_i x_i - F` 作为凭证差额精确有理数保存。

因此：

```text
sum(allocated_cents) = floor(sum(exact target values))
```

凭证差额小于一个目标币最小单位，只在凭证对账中列示，不形成应付、不进入下期、不参与拨付。
响应中的 `checks` 会独立重算比例和、精确份额、取整席位、平局顺序、分配总额和凭证差额。

### 对账

```bash
curl -s http://127.0.0.1:8080/api/reconciliation/vouchers/V2026-01-USD
curl -s http://127.0.0.1:8080/api/reconciliation/pieces/9002
curl -s http://127.0.0.1:8080/api/receipts/R1/reconciliation
curl -s 'http://127.0.0.1:8080/api/partners/P_A/ledger?currency=USD'
```

凭证对账返回每行的：合同比例、原币件额、原币精确份额、冻结汇率、目标精确值、
向下取整值、余数、排序名次、是否获得取整分、最终整数分、当前剩余应付、
拨付/冲债应用、反向记录和平衡检查。

原始件对账从件出发返回：所属收款及币种、交付批次、冻结比例快照、结算凭证行、
退款/取消时间线、反向记录与债权效果，并重新验证该件的份额划分和反向平衡。

### 退件 / 迟到退款

```bash
# 按收款自动选择：最新交付且尚未取消的件；
# 同一 delivered_at 时刻按 piece_no 降序。
curl -X POST http://127.0.0.1:8080/api/refunds \
  -H 'Content-Type: application/json' \
  -d '{"receipt_id":"R1","return_id":"RET1","reason":"late refund"}'

# 也可直接对指定件退件/取消
curl -X POST http://127.0.0.1:8080/api/pieces/9002/refund \
  -H 'Content-Type: application/json' -d '{"return_id":"RET9002"}'
```

状态分支：

- 件仍为 `delivered`：登记 `pre_settlement` 退回/取消，件变为 `cancelled_pre`，
  不进入之后的结算；不修改任何凭证。
- 件已在已签凭证中：件变为 `refunded`，凭证和原结算行的 `allocated_cents` 永不修改。
  对该件每个合作方行，按当时分配的目标币整数分生成 `reversal_records`。

退款时按以下顺序分解反向金额：

1. 先冲该件该合作方行当前仍未结清的 `remaining_cents`，记为
   `payable_deduction`；
2. 对已经通过 `claim_offset` 冲债结清的应用，把原债权**同一记录**恢复原剩余额，
   保留其原始 `created_seq`（即原先 FIFO 顺序）；
3. 对已经通过现金拨付结清的应用，按当时实际现金分配分数新增一笔
   `source_type=cash_reversal`、同 `partner_id`、同币种的 `claims`；
4. 所有效果金额之和等于反向记录整数分总额。

### 拨付、冲债与撤回

登记现金拨付：

```json
{
  "payout_id": "PAY1",
  "partner_id": "P_A",
  "currency": "USD",
  "voucher_id": "V2026-01-USD",
  "amount_cents": 2100,
  "apply_claims_first": false
}
```

拨付金额必须为正且不超过该合作方/币种（可选凭证过滤后）的当前剩余应付。现金按
`piece_no ASC, position ASC` 依次分配到结算行；同一拨付可拆成多笔
`settlement_applications(method=cash)`。

冲债：

```bash
curl -X POST http://127.0.0.1:8080/api/claims/apply \
  -H 'Content-Type: application/json' \
  -d '{"partner_id":"P_A","currency":"USD","amount_cents":1000}'
```

- 不传 `amount_cents` 则应用全部可用债权；传入则最多使用该金额。
- 债权只在相同 `partner_id` + 相同 `currency` 内使用，绝不跨币种。
- 每一步都选择 `created_seq ASC, claim_id ASC` 的最早剩余债权。
- 应付行同样按件编号升序结清；`claim_offset` 与现金拨付都把行剩余额降到零。
- 若债权不足，应付保留剩余余额；若应付不足，债权保留剩余额。

撤回拨付：

```bash
curl -X POST http://127.0.0.1:8080/api/payouts/PAY1/withdraw \
  -H 'Content-Type: application/json' -d '{"reason":"simulated withdrawal"}'
```

撤回会反转该拨付仍有效的现金应用，并把对应结算行剩余应付恢复。同一拨付重复撤回
只产生一条 `payout_withdrawals`，后续请求返回已有结果和 `replayed_withdrawal=true`。
若该拨付的应用已经被后续退件流程用于恢复/新增债权，则返回
`409 PAYOUT_UNWOUND_BY_REFUND`，避免两套反向互相覆盖。

## 银行批量拨付与回执入账（Bank Batch Disbursement）

财务定期把一批画册分成款交给银行处理。银行可能隔几天才通知哪些款实际打出，这期间合作方还会
收到其他款，客户也可能退件。本服务用本地 HTTP 模拟银行：**由调用方提交银行结果，不连接真实银行。**

### 领域模型

| 对象 | 说明 |
| --- | --- |
| 批次 `bank_batches` | `batch_id` 唯一；受理时持久化请求与响应快照 |
| 指令 `bank_instructions` | 每条含 `line_no`、`partner_id`、`currency`、`proposed_cents`；状态 `accepted → paid / rejected` |
| 占用 `bank_allocations` | 指令按件号顺序占用的每个结算行、占用顺序 `occupation_seq`、占用分与最终落账结果 |
| 回执 `bank_receipts` / `bank_receipt_lines` | 一次回报及其逐行最终结果、银行流水号、是否实际生效 |

“应付 / 银行处理中 / 实付”三栏随受理与回执实时变化：

```text
应付       = settlement_lines.remaining_cents 之和（可直接再拨付/冲债）
处理中     = 状态 accepted 的指令中仍在等待最终结果的占用分之和
已实付     = 已终局指令的 final_paid_cents 之和
```

### 受理规则

`POST /api/bank/batches`：

```json
{
  "batch_id": "B-2026-07",
  "instructions": [
    {"line_no": 1, "partner_id": "P_A", "currency": "USD", "proposed_cents": 400},
    {"line_no": 2, "partner_id": "P_B", "currency": "USD", "proposed_cents": 600}
  ]
}
```

- 指令在同一 `BEGIN IMMEDIATE` 事务内**严格按请求中的行顺序**处理；
- 每行按现有拨付规则 `piece_no ASC, position ASC, line_id ASC` 占用**该合作方 + 该币种**的可付余额，
  返回可交给银行的指令和逐件金额（`allocations[].piece_no / amount_cents / occupation_seq`）；
- 任一行额度不足，整批回滚并返回 `409 BANK_INSUFFICIENT_PAYABLE`，不留下部分占用；
- **受理即视为已交银行**：被占用的分立即从 `remaining_cents` 扣除，不能再被其他批次、原有
  `POST /api/payouts` 或 `POST /api/claims/apply` 使用；本地没有任何撤回接口能释放它
  （银行指令不是 payout，`/api/payouts/{id}/withdraw` 对它是 404）；
- 同一 `batch_id` 原样重送返回原指令（`replayed: true`），内容不同返回 `409 BANK_BATCH_CONFLICT`。

### 回执规则

`POST /api/bank/batches/{batch_id}/receipts`（别名 `/results`、`/confirm`）：

```json
{
  "receipt_id": "BR-1",
  "lines": [
    {"line_no": 1, "final_paid_cents": 350, "bank_ref": "SER-1001"},
    {"line_no": 2, "final_paid_cents": 0}
  ]
}
```

- 同一批次可分多次回报；`final_paid_cents` 为最终实付分，`0` 表示拒付且无须 `bank_ref`；
- 实付不得超过拟付；正数实付必须带非空 `bank_ref`；
- 实付按该指令最初的 `occupation_seq` 依次落账，**中间发生退件也不能把该件对应的实付改拨给别件**；
- 未付部分仅对**仍有效**的件恢复为可付（`remaining_cents` 增加）；已退件件的未付部分归为退件扣减，
  永不恢复为应付；
- 同一行的最终结果只生效一次：重复上报**完全一致**的结果成功且 `outcome=ignored`；相互矛盾的终局、
  同一次回报内或跨回报重复使用同一 `bank_ref` 的不同付款、未知指令行，**整份回报拒绝**（事务回滚）；
- 同一 `receipt_id` 原样重送返回首次结果（`replayed: true`），内容不同返回 `409 BANK_RECEIPT_CONFLICT`；
- 银行确认的实付是 `bank_paid` 结算应用，只能用退件流程处理，不能被原有拨付撤回接口反转。

### 退件与银行处理中

退件仍走现有 `POST /api/returns` / `/api/refunds`：

- 立即停付该件尚未交银行的应付（就是原有的 `payable_deduction`）；
- 已交银行、仍在处理中的部分**继续等待回执**：既不恢复为应付，也不立即生成债权；
- 财务可在退件明细看到未决分数：退件记录的 `bank_pending_cents`（`GET /api/returns`）以及
  `GET /api/reconciliation/pieces/{no}` 的 `bank_pending_cents` 与逐条 `bank_allocations`；
- 之后该件回执入账时（无论退件与回报谁先到）：确认实付的部分**在那次回执入账时才**新增同合作方、
  同币种可抵债权（`source_type=bank_reversal`）；确认未付的部分记为退件扣减
  （`reversal_deducted_cents` + `bank_hold_deduction` 效果），永不恢复为可用应付；
- 已经实付、之后才退件的部分按原规则记为可抵债权（`bank_paid` 结算应用反向为 `bank_reversal` 债权）；
- 既有冲债恢复原顺序的规则照常生效；已签凭证的原始分配永不改。

### 对账

- 批次侧：`GET /api/bank/batches/{id}` 逐指令给出拟付、终局实付、流水号、逐件占用与落账结果，
  以及该批次的全部回报；`GET /api/bank/batches/{id}/receipts` 单列回报。
- 原件侧：`GET /api/reconciliation/pieces/{no}` 与凭证对账的每行新增 `bank_allocations`；
  凭证台账恒等式新增“银行处理中”项：

```text
allocated_cents = remaining_cents
                + Σ 仍有效的现金/冲债/银行实付应用
                + reversal_deducted_cents       # 含银行未付扣减
                + Σ 已被退件 unwind 的结算应用
                + Σ 仍在等待的银行占用           # bank_in_flight_cents
```

- 财务汇总：`GET /api/bank/summary?partner_id=&currency=` 与
  `GET /api/partners/{id}/ledger?currency=` 的 `bank_in_flight_cents` / `bank_confirmed_paid_cents`。

### 顺序、并发与重启

- 批次受理、银行回报、旧拨付/冲债、退件全部由同一把 `RLock` + `BEGIN IMMEDIATE` 串行化，
  因此“回报与退件同时到达”等价于某个完整受理次序，最终金额与依次受理两笔完全一致
  （测试 `test_concurrent_receipt_and_return_linearize` /
  `test_return_then_receipt_and_receipt_then_return_converge`）。
- 批次、指令、占用、回报全部落库；**服务重启后**未决指令仍为 `accepted` 且继续等待回执，
  已入账回报可被识别为重复（`outcome=ignored`）或矛盾（拒绝），不会二次生效。

### 财务操作示例

```bash
# 1) 交银行：受理即占用应付
curl -s -X POST localhost:8080/api/bank/batches -H 'Content-Type: application/json' -d '{
  "batch_id":"B-2026-07",
  "instructions":[
    {"line_no":1,"partner_id":"P_A","currency":"USD","proposed_cents":400},
    {"line_no":2,"partner_id":"P_B","currency":"USD","proposed_cents":600}
  ]}' | python3 -m json.tool

# 2) 随时分清三栏
curl -s localhost:8080/api/bank/summary | python3 -m json.tool

# 3) 银行第一次回报（部分实付）
curl -s -X POST localhost:8080/api/bank/batches/B-2026-07/receipts   -H 'Content-Type: application/json'   -d '{"receipt_id":"BR-1","lines":[{"line_no":1,"final_paid_cents":350,"bank_ref":"SER-1001"}]}'

# 4) 客户退件（照旧入口），明细可见未决分数
curl -s -X POST localhost:8080/api/returns -H 'Content-Type: application/json'   -d '{"piece_no":4102,"return_id":"RET-BANK"}'

# 5) 银行第二次回报（终局、拒付零）
curl -s -X POST localhost:8080/api/bank/batches/B-2026-07/receipts   -H 'Content-Type: application/json'   -d '{"receipt_id":"BR-2","lines":[{"line_no":2,"final_paid_cents":0}]}'

# 6) 从批次回报与原件两边核对
curl -s localhost:8080/api/bank/batches/B-2026-07 | python3 -m json.tool
curl -s localhost:8080/api/reconciliation/pieces/4102 | python3 -m json.tool
curl -s localhost:8080/api/reconciliation/vouchers/V_BANK | python3 -m json.tool
```

可复跑的完整演示（进程内启动服务、含退件与两次回报、带断言）：

```bash
python3 scripts/bank_demo.py
python3 scripts/bank_demo.py --url http://127.0.0.1:8080
```

## 预售履约（Pre-sale Fulfillment）

在现有清算服务之上提供多仓预售履约：仓库能看到当前可以装哪些订单，发货时才把真正发出的画册
登记进既有交付账（`deliveries` + `pieces`），之后的结算、拨付、退件全部复用原业务。

### 领域模型与额度规则

- **仓库 `warehouses`**：`warehouse_id` 稳定标识，`POST /api/warehouses` 登记。
- **版次 `editions`**：用 `edition_id`（版次编号）区分库存；每个版次通过 `contract_id`
  **只对应一个作品合同**，重复登记同一映射返回回放，绑定不同合同返回
  `409 EDITION_CONTRACT_MISMATCH`。
- **库存 `warehouse_stock(warehouse, edition).available_qty`**：该仓该版次**未装箱可用**册数。
  - 到货登记直接增加目的仓可用量；
  - 调拨发出时立即从源仓扣减，调拨单处于 `in_transit`，**在途数量不属于任何仓的可用量**；
    到达确认才计入目的仓；
  - 装箱立即把册数从可用量移入箱锁定；拆箱/取消把箱内册数放回该仓可用量。
- **预售单 `presale_orders`**：关联一笔已有 `receipt_id` 与版次（合同由版次确定，也可显式传
  `contract_id` 校验一致），登记 `quantity`（订购册数）、`unit_amount_cents`（每册原币分）、
  `warehouse_ids`（**按偏好从高到低排序的可发仓库**，不可重复、必须已登记）。
- **额度占用（与现有收款账统一）**。任一时点，一笔收款可用于“新预售留额 + 直接交付消费”的额度为：

  ```text
  可用额度 = receipt.amount_cents
           − Σ pieces.amount_cents        # 历史交付消费（含预售发货登记的件、含已退件件）
           − Σ presale_orders.reserved_cents  # 有效预售单尚未转成交付的占用
  ```

  - 受理预售时为整单 `quantity × unit_amount_cents` 留足额度；**即使库存为零（必然缺货）也必须留足**，
    不足返回 `409 PRESALE_CAPACITY_EXCEEDED` 并带完整明细，整单不写入。
  - 同一收款可受理多单；现有 `POST /api/deliveries` 的整批容量检查同样扣除预售占用
    （超额仍为 `409 RECEIPT_OVERACCEPT`，明细新增 `presale_reserved_cents`）。
  - 装箱不改变金额占用；**确认发货**时，箱内每册按该单 `unit_amount_cents` 写入 `pieces`
    （一笔发货生成一个 `deliveries` 批次，比例快照取**发货当时**的合同比例），同时把该单
    `reserved_cents` 等额转为交付消费（`reserved −= 发货册数×单价`，`shipped_qty += 册数`）。
  - **取消**只释放尚未发出的部分：`reserved_cents` 清零（已发货部分早已转成 `pieces` 消费），
    所有 `packed` 箱作废并把箱内库存退回仓库；已 `shipped` 的箱与交付账原样保留。
  - 已发画册之后走现有 `POST /api/pieces/{no}/refund`（结算前取消 / 结算后退件），
    **不会**自动补库存、不会恢复预售额度。

### 重排方案（确定性，可重启复算）

每次到货、调拨、装箱、拆箱或取消改变可用量后，查询时都按当前事实对所有有效预售的
**未装箱需求**重新计算方案（方案不落库、由持久事实确定性推导；重启后结果一致）。

1. **数量优先（受理次序字典序）**：预售单按受理 `created_seq` 升序，逐单最大化其可满足册数；
   较早订单已经能满足的数量绝不为后单减少，但它的**仓库指派可以改派**。实现为带可行性
   最大流的字典序优化（已用 5000 组随机场景与暴力枚举对拍验证）。
2. **偏好平局**：数量向量确定后，若仍有多个仓库指派方案，按“受理次序 → 该单所填仓库偏好顺序”
   逐单元格字典序最大化（即早单优先把更多册数分给它更偏好的仓库），每个单元格取仍存在完整
   可行补全的最大值。

规范示例（测试 `test_canonical_jia_yi_reassignment_matches_spec_example`）：

```text
甲先订 1 册，仓库偏好 [东, 西]；乙后订 1 册，只可东仓；东仓、西仓各 1 册。
数量向量为 (甲=1, 乙=1)；唯一能同时满足的指派是 甲→西仓、乙→东仓。
```

接口对每张有效预售返回：`remaining_demand_qty`（剩余需求 = 订购 − 已发）、
`packed_qty`（已装）、`shipped_qty`（已发）、`unpacked_demand_qty`、
`planned_unpacked_qty`（本次方案为未装箱部分安排的册数）、`shortage_qty`（缺货 =
未装箱需求 − 方案安排），以及逐仓 `available_qty`（当前可用）、`planned_qty`（本单在该仓的
方案量）、`packed_qty`（该仓已装箱锁定量）。仓库视角的
`GET /api/warehouses/{id}/fulfillment` 直接列出“现在可以装哪些订单、各装多少、已有哪些箱”。

装箱校验：一次装箱锁定**一张预售单 + 一个仓库 + 一部分册数**，请求数量必须
`≤ 当前方案中该单在该仓的 planned_qty`，且仓库可用量充足；否则 `409 BOX_QTY_EXCEEDS_PLAN`
/ `409 STOCK_INSUFFICIENT`，不产生箱、不扣库存。已装箱册数对其他订单和调拨不可用
（调拨只能调 `available_qty` 中尚未装箱的库存）。

### 预售 HTTP API

所有写接口仍是 JSON，支持请求体 `idempotency_key` 或 `Idempotency-Key` 头做键级重放；
此外到货/调拨到达/建箱/发货/取消都以稳定业务 ID（`arrival_id`、`transfer_id`、`box_id`、
`cancel_id`）和状态机提供业务级幂等：重复确认返回首次结果并带 `replayed_*: true`，
不二次生效；已发货箱拆箱返回 `409 BOX_ALREADY_SHIPPED`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/warehouses` | 登记仓库 `{warehouse_id, name?}` |
| `GET` | `/api/warehouses`、`/api/warehouses/{id}` | 仓库列表 / 含库存、已装、在途 |
| `GET` | `/api/warehouses/{id}/fulfillment` | 该仓当前可装的订单与数量（仓库工作台） |
| `POST` | `/api/editions` | 登记版次→合同 `{edition_id, contract_id, title?}` |
| `GET` | `/api/editions`、`/api/editions/{id}` | 版次列表 / 详情（含合同比例） |
| `POST` | `/api/stock/arrivals`（或 `/api/warehouses/{wid}/arrivals`） | 登记到货 `{arrival_id, warehouse_id, edition_id, quantity}` |
| `POST` | `/api/stock/transfers`（别名 `/api/transfers`） | 调拨发出 `{transfer_id, edition_id, from_warehouse_id, to_warehouse_id, quantity}` |
| `POST` | `/api/stock/transfers/{id}/arrive`（及 `/api/transfers/{id}/arrive`、`.../arrival-confirm`） | 调拨到达确认，计入目的仓 |
| `GET` | `/api/stock` | 全部库存、到货记录、调拨单与在途总量 |
| `POST` | `/api/presales` | 受理预售单（整单留额 + 生成方案） |
| `GET` | `/api/presales`、`/api/presales/{id}` | 预售列表 / 单张完整追踪（方案、箱、已发件、原收款） |
| `GET` | `/api/fulfillment/plan?edition_id=` | 全局履约方案（逐单剩余需求/各仓可装/缺货/已装/已发） |
| `POST` | `/api/presales/{id}/boxes`（或 `POST /api/boxes`） | 装箱 `{box_id, warehouse_id, quantity}` |
| `POST` | `/api/boxes/{box_id}/unpack` | 发货前拆箱，册数放回该仓 |
| `POST` | `/api/boxes/{box_id}/ship`（或 `POST /api/shipments`，体含 `box_id`） | 确认发货 `{piece_nos: [全局件编号...], shipment_id?}` |
| `GET` | `/api/boxes/{box_id}` | 箱详情（含发货单与逐件记录） |
| `POST` | `/api/presales/{id}/cancel` | 取消预售 `{cancel_id?, reason?}`，释放未发额度与箱内库存 |

### 接口用法（curl 走一遍规范示例）

```bash
# 0) 基础资料：合作方 + 合同（比例和为 1）、两个仓库、一个版次、一笔收款
curl -s -X POST localhost:8080/api/partners -H 'Content-Type: application/json' \
  -d '{"partner_id":"P1","name":"合作社"}'
curl -s -X POST localhost:8080/api/contracts -H 'Content-Type: application/json' \
  -d '{"contract_id":"C1","ratios":[{"partner_id":"P1","ratio":"1"}]}'
curl -s -X POST localhost:8080/api/warehouses -H 'Content-Type: application/json' \
  -d '{"warehouse_id":"E","name":"东仓"}'
curl -s -X POST localhost:8080/api/warehouses -H 'Content-Type: application/json' \
  -d '{"warehouse_id":"W","name":"西仓"}'
curl -s -X POST localhost:8080/api/editions -H 'Content-Type: application/json' \
  -d '{"edition_id":"ED1","contract_id":"C1"}'
curl -s -X POST localhost:8080/api/receipts -H 'Content-Type: application/json' \
  -d '{"receipt_id":"R1","currency":"CNY","amount_cents":100000}'

# 1) 两仓各到货一册
curl -s -X POST localhost:8080/api/stock/arrivals -H 'Content-Type: application/json' \
  -d '{"arrival_id":"ARR_E","warehouse_id":"E","edition_id":"ED1","quantity":1}'
curl -s -X POST localhost:8080/api/stock/arrivals -H 'Content-Type: application/json' \
  -d '{"arrival_id":"ARR_W","warehouse_id":"W","edition_id":"ED1","quantity":1}'

# 2) 甲（偏好东、西）与乙（只能东）
curl -s -X POST localhost:8080/api/presales -H 'Content-Type: application/json' \
  -d '{"presale_id":"JIA","receipt_id":"R1","edition_id":"ED1","quantity":1,
       "unit_amount_cents":10000,"warehouse_ids":["E","W"]}'
curl -s -X POST localhost:8080/api/presales -H 'Content-Type: application/json' \
  -d '{"presale_id":"YI","receipt_id":"R1","edition_id":"ED1","quantity":1,
       "unit_amount_cents":10000,"warehouse_ids":["E"]}'

# 3) 看方案：甲 -> W，乙 -> E
curl -s localhost:8080/api/fulfillment/plan | python3 -m json.tool
curl -s localhost:8080/api/warehouses/E/fulfillment | python3 -m json.tool

# 4) 按方案装箱（数量不得超过方案量）
curl -s -X POST localhost:8080/api/presales/JIA/boxes -H 'Content-Type: application/json' \
  -d '{"box_id":"BOX_J","warehouse_id":"W","quantity":1}'
curl -s -X POST localhost:8080/api/presales/YI/boxes -H 'Content-Type: application/json' \
  -d '{"box_id":"BOX_Y","warehouse_id":"E","quantity":1}'

# 5) 确认发货：提交箱号与每册全局件编号 -> 正式登记交付
curl -s -X POST localhost:8080/api/boxes/BOX_J/ship -H 'Content-Type: application/json' \
  -d '{"piece_nos":[9001]}'
curl -s -X POST localhost:8080/api/boxes/BOX_Y/ship -H 'Content-Type: application/json' \
  -d '{"piece_nos":[9002]}'

# 6) 按预售单查箱、已发件与原收款；已发件进入既有对账/结算
curl -s localhost:8080/api/presales/JIA | python3 -m json.tool
curl -s localhost:8080/api/reconciliation/pieces/9001 | python3 -m json.tool
```

调拨两阶段与取消：

```bash
# 调拨：发出后在途，到达确认才入目的仓
curl -s -X POST localhost:8080/api/stock/transfers -H 'Content-Type: application/json' \
  -d '{"transfer_id":"TR1","edition_id":"ED1","from_warehouse_id":"E","to_warehouse_id":"W","quantity":2}'
curl -s -X POST localhost:8080/api/stock/transfers/TR1/arrive -H 'Content-Type: application/json' -d '{}'

# 发货前可拆箱；取消释放未发额度与箱内库存
curl -s -X POST localhost:8080/api/boxes/BOX_X/unpack -H 'Content-Type: application/json' -d '{}'
curl -s -X POST localhost:8080/api/presales/PS_X/cancel -H 'Content-Type: application/json' \
  -d '{"cancel_id":"CAN_X","reason":"缺货取消"}'
```

可运行的端到端演示（自动在进程内启动服务并断言甲/乙指派）：

```bash
python3 scripts/presale_demo.py                       # 进程内临时库
python3 scripts/presale_demo.py --url http://127.0.0.1:8080
```

数据驱动的完整场景夹具（45 步，含调拨、拆箱、取消回放、直接交付、结算与退件）：

```bash
PORT=8099 DB=/tmp/presale-demo.db ./scripts/run_server.sh
python3 scripts/load_fixture.py --url http://127.0.0.1:8099 \
  --fixture fixtures/presale_fixture.json
```

### 预售并发与原子性

- 所有服务调用仍由进程内 `RLock` 串行化，每个写操作在单个 SQLite `BEGIN IMMEDIATE`
  事务内完成；方案计算、容量检查、箱/库存/额度/交付登记在同一事务中决策与提交。
- 因此“调拨、装箱、直接交付、发货同时到达”的任意交错都等价于某个完整受理次序；
  编号冲突、件数不符、额度不足、超方案装箱等失败整体回滚，不会留下半箱出库、
  部分交付或悬空占用。
- `tests/test_presale.py` 含 31 个测试，其中 HTTP 并发用例覆盖：15 个并发预售抢同一收款额度
  （恰好 10 单成功）、12 个并发重复发货（仅一次交付）、20 个并发到货（库存精确求和）、
  6 个并发装箱抢 5 册方案量（恰好 5 箱成功）。

## 并发与顺序

- HTTP 层使用 `ThreadingHTTPServer`，监听队列扩大到 256。
- `ClearingService` 使用进程内 `RLock` 串行化所有服务调用；每个写事务使用
  SQLite `BEGIN IMMEDIATE`。
- 每个实体有全局递增 `created_seq`，所有操作写入 `operation_log`。
- 客户端重试使用 `Idempotency-Key` 或稳定的业务 ID；唯一约束和事务回滚保证
  不会重复消费、重复认领、重复拨付或重复回拨。
- `tests/test_http.py` 包含 20 个并发交付请求、60 个并发拨付/撤回竞争请求，
  以及 12 个并发重复撤回请求，并校验最终台账恒等式。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

共 79 个测试（原清算服务 18 个 + 预售履约 31 个 + 银行批量拨付与回执 28 个 + HTTP 2 个），覆盖：

- 最大余数、余数相同按件编号、凭证差额 `7/10`；
- 三方 `1/3` 精确原币份额与 `1/3` 碎分；
- 比例非法/总和不为一；
- 批量超收整批原子回滚、重复件编号；
- 合同比例更新不影响交付快照；
- 结算前取消与收款最新件选择（交付时间降序、同时间件号降序）；
- 未拨付退款扣减应付；
- 已拨付退款恢复原债权顺序、新增现金反向债权、FIFO、跨币种隔离、不足保留余额；
- 拨付按件号升序、超额原子拒绝、撤回幂等；
- HTTP 端到端、幂等键头、兼容路径别名、并发消费/拨付/撤回；
- 银行批量拨付：受理按行顺序/件号顺序占用、额度不足整批拒绝、处理中额度不可被其他批次/
  旧拨付/冲债使用、批次原样重送回放与改内容拒绝、本地不可撤回；
- 银行回执：部分实付仅恢复未付、零实付拒付、同一批次多次回报、重复相同结果幂等、
  矛盾终局/重复流水号/未知指令整份拒绝、实付不超拟付且正数须有流水号、回执重送幂等、
  已确认实付不可撤回；
- 银行处理中退件：未决分数可见、回执后实付新增 `bank_reversal` 债权、未付归退件扣减且不恢复、
  回执先到/退件先到结果一致、回报与退件并发线性化、重启后未决指令继续与已入账回报识别；
- 同合作方多批次分别持有不同件、银行实付与人工债权在同一行组合、旧版数据库自动升级保留数据；
- 预售：甲/乙东西仓改派规范示例、偏好平局、受理优先级缺货、方案随到货重排、版次→合同唯一；
- 整单额度留足（缺货也留）、同一收款多单与直接交付共享额度、发货把占用转成交付消费、
  取消只释放未发额度与箱内库存且重复取消幂等、部分发货后取消；
- 到货幂等、调拨两阶段在途不属于任一仓、到达重复确认、调拨不能动用已装箱库存；
- 装箱不得超过当前方案量、部分装箱收缩方案、拆箱回库并重排、已发货箱不可拆、重复建箱回放；
- 发货件数不符/重复件号/全局件号冲突整事务回滚、发货按发货时合同比例快照并接入结算、
  重复发货只生效一次；
- 已发预售件退件沿用现有结算/退件流程且不补库存不恢复额度；
- SQLite 文件重启后预售单/箱/发货/查询完整可复现，业务 ID 重放生效；
- HTTP 预售全流程与路由、`Idempotency-Key` 重放、并发预售额度/重复发货/并发到货/并发装箱线性化。

规划算法另用 5000 组随机小规模场景与暴力枚举对拍，数量字典序最优与偏好平局指派均完全一致。

## 代码结构

```text
clearing_coop/
  money.py          # 整数分校验、Fraction 解析与序列化、错误类型
  database.py       # SQLite schema/连接（含预售仓库/版次/库存/调拨/预售单/箱/发货表）
  service.py        # 领域服务、事务、取整、台账、退款/债权/并发控制；ClearingService(PresaleMixin)
  presale.py        # 预售履约：确定性规划器（最大流+字典序）、库存/调拨、预售单、箱、发货、取消
  bank.py           # 银行批量拨付、逐次回执入账、退件与银行处理中协调
  http_server.py    # 标准库 HTTP 路由与服务器（清算 + 预售 + 银行路由）
  __main__.py       # python -m clearing_coop
tests/
  test_clearing_service.py
  test_http.py
  test_presale.py   # 预售领域 + HTTP + 并发（31 个测试）
  test_bank.py      # 银行批量拨付 + 回执 + 退件/重启/并发/旧库升级（28 个测试）
fixtures/
  publishing_fixture.json
  presale_fixture.json
scripts/
  run_server.sh
  run_tests.sh
  load_fixture.py
  presale_demo.py   # 进程内可运行的甲乙规范场景演示（带断言）
  bank_demo.py      # 银行批次受理、两次回执、退件与对账演示（带断言）
```

## 业务不变量

1. 一笔收款只有一个 `currency`，所有消费件可经 `receipt_id` 查回。
2. 同一 `piece_no` 全局只存在一条认领/交付记录。
3. 任一时点：收款累计登记消费 ≤ 收款金额；失败批次不写入。
4. 每个交付快照的合作方比例为正有理数且和为 `1`。
5. 每件各合作方原币精确份额之和等于该件原币整数分。
6. 凭证分配整数总额等于精确目标总额向下取整；未分配碎分只记凭证差额。
7. 已签凭证的原始分配行不可变；退款只追加反向记录和台账效果。
8. 反向效果总额等于该件各合作方当时整数分配之和。
9. 债权抵销严格同收款方、同币种，FIFO 使用最早剩余债权。
10. 任意结算行满足台账恒等式：

```text
allocated_cents
  = remaining_cents
  + Σ(application.amount_cents - application.reversed_cents)  # 仍有效的现金/冲债/银行实付应用
  + reversal_deducted_cents                                     # 退款时直接扣减未结清应付（含银行未付）
  + Σ(reversed_cents WHERE unwind_kind='refund')               # 已被退件 unwind 的结算应用
  + Σ bank_allocations.amount_cents WHERE resolution='awaiting' # 仍在等银行回执的占用
```

`method='bank'` 的处理中占用既不是应付也不是实付，只计入恒等式最后一项；
`method='bank_paid'` 的实付与现金应用同权，可被退件反向为同合作方同币种债权。

拨付撤回造成的应用反转会先把金额恢复到 `remaining_cents`，随后若该件退款，这部分会
进入 `reversal_deducted_cents`，因此不会重复计算。退款恢复/新增债权的完整资金链另由
`reversal_records` 与 `reversal_effects` 审计；凭证对账的 `LINE_LEDGER_BALANCE`
检查会重算上述恒等式。

预售履约额外保证：

11. 每个版次 `edition_id` 只绑定一个 `contract_id`；同一版次的库存与发货交付都使用该合同，
    发货批次冻结发货当时的合同比例快照。
12. 任一时点对任意收款：`Σ pieces.amount_cents（该收款全部交付件）
    + Σ active presale_orders.reserved_cents ≤ receipts.amount_cents`；
    预售受理、直接交付、发货转换、取消释放都在同一事务内维持该不等式。
13. 预售单受理即按 `quantity × unit_amount_cents` 全额占用；发货 k 册使
    `reserved_cents` 减少 `k × unit` 且 `pieces` 消费增加同额；取消使未发单
    `reserved_cents` 归零，已发部分不回退。
14. 库存数量守恒（按版次）：

    ```text
    Σ stock_arrivals.quantity
      = Σ warehouse_stock.available_qty
      + Σ stock_transfers.quantity WHERE status='in_transit'
      + Σ presale_boxes.quantity WHERE status='packed'
      + Σ presale_boxes.quantity WHERE status='shipped'
    ```

    到货是唯一入库来源；调拨只在“源仓可用量 ↔ 在途 ↔ 目的仓可用量”之间移动，
    装箱把可用量移入 `packed` 箱，拆箱/取消把箱量退回可用量，发货把 `shipped` 箱转为
    已登记交付件（不再占仓库库存）；`unpacked`/`cancelled` 箱的册数已回到可用量。
15. 每个箱只能装箱/操作当前方案分配给“该预售单 × 该仓”且尚未装箱的数量；
    已 `shipped` 的箱不可拆回，重复发货/到货/取消只返回首次结果，不产生第二条效果。
16. 银行批次受理后，`Σ 处理中占用 + Σ bank_paid 实付 + remaining_cents +
    reversal_deducted_cents` 对每条结算行守恒；任一占用只会从 `awaiting` 变为
    `paid / partial_* / unpaid_*`，且仅在终局回执时改变一次。仍有效件的未付部分恢复为应付，
    已退件件的未付部分只记退件扣减；退件时仍在处理中的占用保持 `awaiting` 直到回执。
17. 批次、指令行、回执行均以稳定业务 ID 持久化；同 ID 原样重送返回首次结果，
    改内容拒绝；已入账的最终结果只能被完全相同的结果重复命中（`ignored`），
    任何矛盾终局整份回报拒绝。
18. 方案对未装箱需求给出的数量向量是受理次序下的字典序最优（早单已满足量不被后单削减），
    仓库指派在该数量向量下按“受理次序 + 偏好顺序”字典序最优；方案完全由持久事实推导，
    重启后对同一数据库复算结果相同。
