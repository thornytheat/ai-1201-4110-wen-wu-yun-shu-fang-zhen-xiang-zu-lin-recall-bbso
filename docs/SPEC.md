# 文物运输防震箱租赁召回接口与数据

双路召回后先裁剪净空间，合并库房开放与停用区间，再排序费用和办理等待时间。

## 请求与回复

`POST /api/crates/availability` 传入 `query`、整数 Unix 秒 `at`、可选 `request_id`、`limit`、`revision`、`previous` 和 `options`。`depot` 选择查询区，示例用 `quayside`。`options.fragile_cargo_need` 可加边界条件。`freight_band_filter` 只能选择发布配置登记的来源。完整可运行请求在 `sample_data/request.json`。

输出结果包含判定时刻、发布版、当前生效版、状态、候选脱落原因与结果凭据。每个 `transit_crate` 都指向明确的行版本。业务测量字段可随记录携带 `shock_tolerance_g`、`inner_carton_cm`、`lining_grade_percent`、`warehouse_queue_minutes`。额外计算值 `attenuated_shock_g` 的单位是 `g`，并注明规则版本和参与计算的观察批次。

搜索尽量使用发布版与请求时刻确定的输入。相同请求标识携带不同内容或跨当前版本重放时返回 409。分页游标随目录版本失效。问答引用以 Unicode 字符位置切取原文。

## 发布与查询状态

持久化采用加锁、写入临时文件并同步后原子替换的 JSON。`base` 控制预期版本，`operation_id` 使写入可重试。`upsert` 写入完整行，`remove` 从目录中撤下，`ban` 是不可由回滚恢复的撤销。`settings` 是合并进版本配置的完整顶层字段集合。普通有效窗口统一使用左闭右开区间。`POST /api/rollbacks` 需要 `base`、`to` 与 `operation_id`，回滚生成新版本。

`GET /healthz` 返回就绪状态和版本。`GET /routes` 返回已启用接口。读取请求须用 `application/json`，变更通过环境变量配置的操作员凭据授权。成功为 200，校验错误包含 `error` 与 `message`，过期游标和状态冲突为 409。

## 留箱单（M8）

搜索接口的回执只给出通过校验的候选与排序，`stock_reserved` 恒为 `false`；真正的占位由留箱单台账完成。留箱台账保存在数据目录的 `hold-orders.json`（锁文件 `hold-orders.json.lock`），与目录状态文件分开，目录 `publish`/`rollback` 都不会改写它。时间一律为整数 Unix 秒，租期与占位区间统一左闭右开。

- `POST /api/hold-orders`：开留箱单。请求在可用性请求字段（`query`、`at`、`options`、`limit`、`revision`、`previous`）之外接受 `order_id`（幂等键，缺省生成）、`item_id`、`role`（`main`/`backup`）、`crate_id`（指定箱子；缺省时按搜索排序或 `candidate_crates` 依次选取第一只实际空位）、`rental_start`/`rental_end`（或 `rental_interval`，缺省以 `at` 起、按 `rental_days`/`duration_seconds` 推算）、`hold_until` 或 `hold_ttl_seconds`（留箱期限，缺省首单后 3600 秒）。成功返回留箱单：`order_id`、`crate_id`（实际留位）、`crate_designation`、`status`、`issued_at`、`hold_until`、`rental_start`、`rental_end`、`receipt` 与回放标记 `replayed`。
- 同一 `order_id` 重试（含超时后以更晚 `at` 重发）原样返回首次出单，`hold_until` 不变；重试显式改了箱子、展品、角色或租期则返回 409 `order-id-in-use`。
- 同一只箱上两张有效单的租期区间相交即互斥：显式指定冲突返回 409 `crate-already-held`（`details.conflicting_orders`）；自动选箱会跳过被占候选，全部不可用返回 409 `no-crate-available`。端点内的检查与写入在同一把进程锁和文件锁临界区完成，并发提交也不会重复占位。超过 `hold_until` 仍为 `issued` 的单视为失效，不再阻挡新单。
- `GET /api/hold-orders[?status=issued&at=<秒>]`：列出留箱单及 `effective_status`。`POST /api/hold-orders/release`（`order_id`、`at`、`reason`）释放留箱。
- `POST /api/hold-backups`：备箱裁定。入参 `order_id`（原主单）、`at`、`backup_crate_id` 或候选列表、`liner`（`status`：`pending`/`installed`/`verified`；`fit`：`unknown`/`fits`/`does-not-fit`）、`upcoming_orders`（下一单及其 `eligible_crate_ids` 与租期）、可选 `protect_unique_next_order`（默认 true）。返回 `decision`（`granted`/`denied`）、`code`（`main-liner-fit-verified`、`backup-crate-already-held`、`backup-unique-for-upcoming-order`、`backup-reserved`）、`purpose`（`insurance`/`replacement`）、`threat` 与 `backup_order`。只有 `granted` 才写入一张 `role=backup`、`parent_order_id` 指向原单的真实备箱单；`denied` 不产生占位。换衬核验通过 `POST /api/hold-orders/liner-check`（或 CLI `liner-check <请求.json>`，字段 `order_id`、`at`、`fit` 为 `fits`/`does-not-fit`、可选 `padding_cm`）登记：`fit=fits` 时自动释放关联备箱，`fit=does-not-fit` 时保留备箱转替换。
- HTTP 上所有留箱写接口与发布/回滚一致，需要操作员 Bearer 凭据；`GET /api/hold-orders` 与查询搜索一样允许读者令牌或匿名本地调用。CLI 入口为 `python3 -m crate_hire hold <请求.json>`、`backup <裁定.json>`、`hold-release <请求.json>`、`liner-check <请求.json>`、`holds [--status ...] [--at ...]`，本机调用者身份由 `--subject`/`--role` 指定。
