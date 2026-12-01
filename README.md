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
`GET /api/reconcile/piece/{piece_no}`、`GET /api/reconcile/receipt/{receipt_id}`。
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

共 18 个测试，覆盖：

- 最大余数、余数相同按件编号、凭证差额 `7/10`；
- 三方 `1/3` 精确原币份额与 `1/3` 碎分；
- 比例非法/总和不为一；
- 批量超收整批原子回滚、重复件编号；
- 合同比例更新不影响交付快照；
- 结算前取消与收款最新件选择（交付时间降序、同时间件号降序）；
- 未拨付退款扣减应付；
- 已拨付退款恢复原债权顺序、新增现金反向债权、FIFO、跨币种隔离、不足保留余额；
- 拨付按件号升序、超额原子拒绝、撤回幂等；
- HTTP 端到端、幂等键头、兼容路径别名、并发消费/拨付/撤回。

## 代码结构

```text
clearing_coop/
  money.py          # 整数分校验、Fraction 解析与序列化、错误类型
  database.py       # SQLite schema/连接
  service.py        # 领域服务、事务、取整、台账、退款/债权/并发控制
  http_server.py    # 标准库 HTTP 路由与服务器
  __main__.py       # python -m clearing_coop
tests/
  test_clearing_service.py
  test_http.py
fixtures/publishing_fixture.json
scripts/
  run_server.sh
  run_tests.sh
  load_fixture.py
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
  + Σ(application.amount_cents - application.reversed_cents)  # 仍有效的现金/冲债应用
  + reversal_deducted_cents                                     # 退款时直接扣减未结清应付
  + Σ(reversed_cents WHERE unwind_kind='refund')               # 已被退件 unwind 的结算应用
```

拨付撤回造成的应用反转会先把金额恢复到 `remaining_cents`，随后若该件退款，这部分会
进入 `reversal_deducted_cents`，因此不会重复计算。退款恢复/新增债权的完整资金链另由
`reversal_records` 与 `reversal_effects` 审计；凭证对账的 `LINE_LEDGER_BALANCE`
检查会重算上述恒等式。
