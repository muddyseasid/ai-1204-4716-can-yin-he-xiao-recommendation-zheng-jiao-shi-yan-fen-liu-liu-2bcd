# 数据契约、持久化模式与接口规范

## 1. SQLite WAL 持久化表结构

数据库位于 `COUPON_AB_DB_PATH`（默认 `./data/coupon_ab_breaker.sqlite3`），启用 `PRAGMA journal_mode = WAL` 与 `PRAGMA busy_timeout = 5000`。

| 表名 | 主键 | 核心字段 | 跨模块状态传播作用 |
| --- | --- | --- | --- |
| `layers` | `layer_id` | `salt`, `total_buckets`, `allocations_json`, `experiment_start_ts`, `version`, `topology_hash` | M1 乐观锁写入；M2/M3 读取 `topology_hash` 触发缓存失效；M4/M5 读取期望比例与启动时刻 |
| `breaker_states` | `layer_id` | `state`, `fallback_variant`, `reason_code`, `srm_p_value`, `uplift_delta`, `version`, `tripped_at` | M6 乐观锁写回 `OPEN/HALF_OPEN/CLOSED`；M2/M3 实时感知 `version` 与 `OPEN` 状态并切回对照组 |
| `targeting_rules` | `rule_id` | `layer_id`, `rule_type`, `priority`, `target_variant`, `match_field`, `match_values_json`, `window_start_ts`, `window_end_ts` | M3 按显式优先级和半开区间 `[window_start_ts, window_end_ts)` 裁决 |
| `redemption_events` | `event_id` | `layer_id`, `experiment_id`, `user_id`, `variant_id`, `event_ts`, `impression_ts`, `redeemed`, `gmv_cents`, `slot_position`, `propensity` | M4 读取 `event_ts >= start_ts` 校验 SRM；M5 按 `event_ts < start_ts` 严切 PIT 协变量并计算 SNIPS |
| `assignment_receipts` | `receipt_id` | `request_id`, `user_id`, `layer_id`, `variant_id`, `bucket_id`, `topology_version`, `breaker_state`, `breaker_version`, `forced_control_fallback` | M3 落盘分流凭证；M7 对账检查是否存在熔断后未回切对照组的违规回执 |
| `verdict_ledgers` | `verdict_id` | `layer_id`, `topology_version`, `breaker_version`, `decision`, `srm_status`, `cuped_uplift`, `ips_uplift`, `reconciliation_ok`, `payload_json`, `validity`, `superseded_by_version` | M7 持久化可复核裁决单与 SHA-256 `audit_checksum`；M8 调权发布后旧单置 `SUPERSEDED` 并记录 `superseded_by_version` |
| `ratio_versions` | `(layer_id, version)` | `experiment_id`, `ramp_round`, `change_kind`, `reason`, `salt`, `topology_hash`, `total_buckets`, `weights_json`, `allocations_json`, `effective_ts`, `published_at`, `parent_version`, `note` | M8 每轮配比不可变快照；M4 分层 SRM 按 `effective_ts`/版本核对历史样本 |
| `user_cohorts` | `cohort_id`（`UNIQUE(layer_id,user_id)`） | `layer_id`, `experiment_id`, `user_id`, `enrolled_at`, `enrollment_ratio_version`, `enrollment_variant`, `bucket_id`, `first_request_id` | M8 入组队列：钉住用户首次分流时的配比版本与哈希臂 |
| `group_switch_receipts` | `switch_id` | `receipt_id`, `request_id`, `user_id`, `from_variant`, `to_variant`, `from_ratio_version`, `to_ratio_version`, `bucket_id`, `switch_ts`, `switch_at`, `ratio_effective_ts`, `served_variant`, `breaker_state`, `breaker_version`, `forced_control_fallback`, `matched_rule_id`, `reason_code` | M8 老客因桶位边界移动换组的显式回执与时点；M7 对账校验其与 `assignment_receipts` 一一对应 |
| `user_arm_states` | `(layer_id, user_id)` | `current_variant`, `current_ratio_version`, `segment_start_ts`, `last_switch_id`, `last_receipt_id` | M8 用户当前配比臂状态机 |
| `arm_segments` | `segment_id` | `layer_id`, `user_id`, `variant_id`, `ratio_version`, `start_ts`, `end_ts`（`NULL` 表示开放段）, `source_switch_id` | M8 半开臂段 `[start_ts, end_ts)`；换组前事件归属旧段旧臂 |

`assignment_receipts` 另含迁移列 `assigned_ts INTEGER` 与 `request_ts INTEGER`（旧库启动时自动 `ALTER TABLE` 补列），用于按请求时点排序与臂段链核对。

## 2. 关键算法公式约定

1. **最大余额法（TRAP-24）**：对每个分组权重 $w_i$ 计算精确配额 $q_i = w_i \cdot B / \sum_j w_j$（$B = 10000$），先分配 $\lfloor q_i \rfloor$，剩余 $B - \sum_i \lfloor q_i \rfloor$ 个桶按余数 $q_i - \lfloor q_i \rfloor$ 降序、`(experiment_id, variant_id)` 升序逐一补齐。
2. **正交分桶哈希（M2）**：对每个正交层独立计算 $\text{bucket} = \text{uint64}(\text{SHA256}(\text{layer\_id} \mid \text{salt} \mid \text{user\_id})[0:8]) \bmod B$。
3. **SRM 卡方检验（M4）**：$\chi^2 = \sum_i (O_i - E_i)^2 / E_i$，p 值由正则化上不完全伽马函数 $Q(\text{df}/2, \chi^2/2)$ 精确求解；零曝光返回 `EMPTY_TRAFFIC`，零期望配额出现流量返回 `SRM_ZERO_QUOTA_LEAK`。
4. **Point-in-Time CUPED 与 SNIPS（M5）**：
   - 协变量 $X_u = \sum_{e \in u,\, t_e < t_{\text{start}}} m_e$，实验结果 $Y_u = \sum_{e \in u,\, t_e \ge t_{\text{start}}} m_e$。
   - Welford 单趟计算 $\hat{\theta} = \text{Cov}(X, Y) / \text{Var}(X)$（当 $\text{Var}(X) \le 10^{-15}$ 时退化为 $0$），调整值 $Y_{\text{cuped},u} = Y_u - \hat{\theta}(X_u - \bar{X})$。
   - SNIPS 展位去偏核销率：$\hat{\mu}_{\text{IPS}}(v) = \sum_{e \in v} w_e y_e / \sum_{e \in v} w_e$，其中 $w_e = \min(w_{\max}, 1 / \max(p_{\min}, p_e))$。
5. **配比版本与入组队列（M8，TRAP-55/57）**：每次调权经最大余额法产出新版本 `version = layers.version`，并在 `ratio_versions` 写入不可变快照（含原始权重、精确桶区间、`effective_ts`、`ramp_round`）。用户首次 `assign_cohort` 写入 `user_cohorts`，其 `enrollment_ratio_version` 终身钉住入组时配比。分层 SRM 对每个版本 $v$ 以该版本快照比例 $r_{v,k}$ 计算 $\chi^2_v$，合并统计量 $\chi^2_{\text{strat}} = \sum_v \chi^2_v$、$\mathrm{df} = \sum_v (\#\text{active arms}_v - 1)$，p 值仍由正则化不完全伽马求解；单版本层自动退化为原整体卡方路径。
6. **换组回执与半开臂段归因（M8，TRAP-56）**：每次队列化分流用回执 `bucket_id` 对照**当前版本**桶区间定位哈希臂；当与 `user_arm_states.current_variant` 不同时写入 `group_switch_receipts`（`switch_ts = TrafficContext.request_ts`），闭合旧 `arm_segments.end_ts = switch_ts` 并开启新段。事件归因严格按半开区间 `[start_ts, end_ts)` 命中：`event_ts == switch_ts` 归属新臂，`switch_ts - 1` 归属旧臂。规则覆盖与熔断回退只改回执 `variant_id`（服务臂），不产生配比换组。
7. **裁决失效与四方对账（M8，TRAP-57/58）**：发布新版本即 `UPDATE verdict_ledgers SET validity='SUPERSEDED', superseded_by_version=? WHERE topology_version < ? AND validity='VALID'`。`RampRolloutService.reconcile_ramp` 核对：当前层版本必有快照且哈希一致；每条回执的 `topology_version` 存在；每条换组回执有 backing receipt；臂段链首尾相接；按回执序列用各版本快照重算哈希臂，所有跨版本臂移动都存在对应换组回执；裁决单 `validity` 计数。任一不符则 M7 裁决 `decision=AUDIT_RECONCILIATION_FAILED`。

## 3. HTTP API 路由清单

| 方法 | 路径 | 说明 | 错误码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 探活与 SQLite WAL 日志模式检查 | — |
| `GET` | `/routes` | 返回完整 API 路由清单 | — |
| `GET` | `/api/layers` | 列出所有正交层及桶守恒/盐值冲突审计 | — |
| `POST` | `/api/layers` | 创建或按 `expected_version` 乐观锁更新正交层 | `400` 参数错误 / `409` 乐观锁冲突 |
| `POST` | `/api/rules` | 注册黑/白/灰名单与互斥域定向规则 | `400` 参数错误 |
| `POST` | `/api/assign` | 对餐饮推荐流量请求执行分流裁决并记录回执 | `400` 未知层或参数缺失 |
| `POST` | `/api/events` | 批量写入带时间戳与展位倾向的曝光核销日志 | `400` 参数错误 |
| `POST` | `/api/evaluate` | 执行 SRM 卡方检验与 PIT CUPED/IPS 收益评估 | `400` 未知层 |
| `GET` | `/api/breaker/<layer_id>` | 查询指定层的实时熔断状态快照 | — |
| `POST` | `/api/breaker/transition` | 带乐观锁版本号执行人工熔断/半开探针/恢复 | `400` 非法状态跃迁 / `409` 乐观锁冲突 |
| `POST` | `/api/verdict` | 触发熔断护栏执行、探针核验并签发对账裁决单 | `400` 未知层 |
| `GET` | `/api/verdicts` | 按层查询已持久化的可复核裁决单列表（含 `validity`） | — |
| `POST` | `/api/ramp/publish` | 发布新一轮配比（同 `/api/layers` 载荷加 `ramp_round/reason/effective_ts/now_ts`），落不可变版本并把旧裁决置 `SUPERSEDED` | `400` 参数错误 / `409` 乐观锁冲突 |
| `POST` | `/api/ramp/assign` | 队列化分流：写回执、入组队列，必要时写换组回执与臂段 | `400` 未知层或参数缺失 |
| `GET` | `/api/ramp/versions?layer_id=` | 列出全部配比版本快照（权重、桶区间、生效时点） | `400` 缺 `layer_id` |
| `GET` | `/api/ramp/cohorts?layer_id=` | 列出入组队列及其入组配比版本/入组臂 | `400` 缺 `layer_id` |
| `GET` | `/api/ramp/switches?layer_id=&user_id=` | 列出带时点的换组回执 | `400` 缺 `layer_id` |
| `POST` | `/api/ramp/srm` | `source=cohort`（默认）按入组队列分层核对；`source=events` 按版本/臂段分层核对 | `400` 参数错误 |
| `GET` | `/api/ramp/reconcile?layer_id=` | 配比版本/回执/换组/臂段/裁决四方对账报告 | `400` 缺 `layer_id` |
| `POST` | `/api/ramp/attribute` | 将事件投影到半开臂段并返回各 `(版本, 臂)` 曝光/核销/GMV 计数 | `400` 未知层 |

> `POST /api/assign` 自 M8 起同样经过 `RampRolloutService.assign_cohort`，响应在 `receipt/cache_stats` 之外新增 `cohort` 与 `switch` 字段；历史消费方只读取 `receipt` 的用法保持兼容。

## 4. CLI 子命令

- `python3 -m coupon_ab_breaker.cli demo`：加载健康正交分流、SRM 熔断与 IPS 展位偏置反例三组数据并输出 JSON 汇总。
- `python3 -m coupon_ab_breaker.cli degraded`：加载零转化、空曝光分片、规则冲突与半开边界数据验证安全退化。
- `python3 -m coupon_ab_breaker.cli ramp-demo`：构建 10% 灰度 → 50% 扩量 → 80% 全量三轮配比，输出朴素最新配比 SRM 误报与分层 SRM 对照、换组回执样本、臂段计数、裁决失效轨迹与对账报告。
- `python3 -m coupon_ab_breaker.cli ramp-versions --layer <id> [--db <path>]`：列出配比版本快照。
- `python3 -m coupon_ab_breaker.cli ramp-srm --layer <id> [--source cohort|events] [--db <path>]`：运行队列/版本分层 SRM。
- `python3 -m coupon_ab_breaker.cli ramp-reconcile --layer <id> [--db <path>]`：输出扩量四方对账报告。
- `python3 -m coupon_ab_breaker.cli assign --layer <id> --user <uid> [--db <path>] [--seed-scenario <json>]`：队列化分流（同样写队列/换组回执），标准输出仍为扁平 `AssignmentReceipt` JSON。
- `python3 -m coupon_ab_breaker.cli evaluate --layer <id> [--db <path>]`
- `python3 -m coupon_ab_breaker.cli trip-breaker --layer <id> --state OPEN --expected-version <v> [--db <path>]`
- `python3 -m coupon_ab_breaker.cli verdict --layer <id> [--db <path>]`
