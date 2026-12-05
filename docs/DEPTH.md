# 工程深度与模块隔离登记

- 项目：餐饮核销推荐正交实验分流与流量互斥熔断引擎（`coupon_ab_breaker`）
- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 形态：纯后端（CLI + ThreadingHTTPServer API）
- 持久化：SQLite WAL（`src/coupon_ab_breaker/core/exp_store.py`）
- 主业务流：餐饮推荐实验流量请求 → 正交分层分桶分配 → 规则优先级裁决 → SRM 与 CUPED/IPS 评估 → 自动熔断切回对照组 → 对账裁决单

## 功能模块

| 模块 | 职责 | 边界与输入输出 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 `layer_topology` | 正交层与互斥域配置管理、最大余额法 10,000 桶精确守恒切分、乐观锁版本控制 | 输入权重清单与期望版本号；输出连续互不重叠分桶配置与拓扑指纹哈希 | `src/coupon_ab_breaker/layer_topology/__init__.py` `src/coupon_ab_breaker/layer_topology/contracts.py` `src/coupon_ab_breaker/layer_topology/allocator.py` `src/coupon_ab_breaker/layer_topology/service.py` | `tests/test_layer_topology.py` |
| M2 `ortho_hasher` | 基于独立层盐值的 SHA-256 确定性正交分桶、版本变更缓存失效、跨层正交独立性卡方检验 | 输入用户与层标识；读取 SQLite WAL 拓扑与熔断状态，输出分桶路由与正交核验报告 | `src/coupon_ab_breaker/ortho_hasher/__init__.py` `src/coupon_ab_breaker/ortho_hasher/contracts.py` `src/coupon_ab_breaker/ortho_hasher/hash_router.py` `src/coupon_ab_breaker/ortho_hasher/service.py` | `tests/test_ortho_hasher.py` |
| M3 `mutex_arbiter` | 同层互斥与黑/白/灰名单规则顺序无关优先级裁决、半开时间窗归因校验、熔断态强制回退对照组 | 输入流量请求上下文与定向规则；输出持久化分流回执与归因裁定 | `src/coupon_ab_breaker/mutex_arbiter/__init__.py` `src/coupon_ab_breaker/mutex_arbiter/contracts.py` `src/coupon_ab_breaker/mutex_arbiter/arbiter.py` `src/coupon_ab_breaker/mutex_arbiter/service.py` | `tests/test_mutex_arbiter.py` |
| M4 `srm_watchdog` | 实验流量样本比例失配（SRM）卡方检验、纯标准库正则化不完全伽马 p 值、空流量与零转化除零保护 | 输入各组曝光与核销观测或实验期日志；输出卡方统计量、p 值及显式空态诊断码 | `src/coupon_ab_breaker/srm_watchdog/__init__.py` `src/coupon_ab_breaker/srm_watchdog/contracts.py` `src/coupon_ab_breaker/srm_watchdog/chi_square.py` `src/coupon_ab_breaker/srm_watchdog/service.py` | `tests/test_srm_watchdog.py` |
| M5 `cuped_estimator` | 严格 Point-in-Time 历史核销协变量截取、Welford 单趟在线方差/协方差 CUPED 缩减与 SNIPS 展位去偏 | 输入带时间戳的曝光核销日志与启动时刻；输出去偏前后收益、方差缩减比与检验 p 值 | `src/coupon_ab_breaker/cuped_estimator/__init__.py` `src/coupon_ab_breaker/cuped_estimator/contracts.py` `src/coupon_ab_breaker/cuped_estimator/estimator.py` `src/coupon_ab_breaker/cuped_estimator/service.py` | `tests/test_cuped_estimator.py` |
| M6 `breaker_controller` | `CLOSED/OPEN/HALF_OPEN` 熔断状态机、SRM 与核销/IPS 退化触发自动熔断、乐观锁写回 SQLite WAL | 输入 SRM 与 CUPED/IPS 报告或人工操作命令；写回最新熔断状态并通知路由层回切对照组 | `src/coupon_ab_breaker/breaker_controller/__init__.py` `src/coupon_ab_breaker/breaker_controller/contracts.py` `src/coupon_ab_breaker/breaker_controller/circuit.py` `src/coupon_ab_breaker/breaker_controller/service.py` | `tests/test_breaker_controller.py` |
| M7 `exp_verdict` | 跨模块状态传播核验、分桶守恒与熔断后回执对账、生成带 SHA-256 校验码的可复核发布/熔断裁决单 | 串联 M1..M6 输出；写入 `verdict_ledgers` 并暴露 CLI/HTTP 查询接口；内嵌 M8 扩量对账 | `src/coupon_ab_breaker/exp_verdict/__init__.py` `src/coupon_ab_breaker/exp_verdict/contracts.py` `src/coupon_ab_breaker/exp_verdict/reconciler.py` `src/coupon_ab_breaker/exp_verdict/service.py` | `tests/test_exp_verdict.py` |
| M8 `ramp_rollout` | 灰度逐步扩量的配比轮次不可变版本、入组队列钉版、桶位迁移换组回执与时点、半开臂段归因、按入组配比的分层 SRM、旧裁决失效与回执-裁决四方对账 | 输入扩量权重/时间点与流量上下文；输出 `RatioVersionSnapshot`/`GroupSwitchReceipt`/`CohortSRMReport`/`RampReconciliationReport`；M4 的 `evaluate_layer_from_store` 在多版本/换组时自动切换分层路径，M7 裁决折叠 M8 对账结论 | `src/coupon_ab_breaker/ramp_rollout/__init__.py` `src/coupon_ab_breaker/ramp_rollout/contracts.py` `src/coupon_ab_breaker/ramp_rollout/cohort.py` `src/coupon_ab_breaker/ramp_rollout/service.py` `src/coupon_ab_breaker/ramp_rollout/demo.py` | `tests/test_ramp_rollout.py` |

## 模块依赖图（严格 DAG）

- `core/exp_store.py` ← 所有模块共享的 SQLite WAL 持久化底座与策略加载器。
- `M1 layer_topology` → 仅依赖 `core`
- `M2 ortho_hasher` → `M1`（仅经 `contracts.py` / `service.py`）
- `M3 mutex_arbiter` → `M1`, `M2`（仅经 `contracts.py` / `service.py`）
- `M4 srm_watchdog` → `M1`（仅经 `contracts.py`；分层合并器 `stratified.py` 只依赖 M4 自身）
- `M5 cuped_estimator` → `M1`（仅经 `contracts.py`）
- `M6 breaker_controller` → `M1`, `M4`, `M5`（仅经 `contracts.py`）
- `M8 ramp_rollout` → `core`, `M1`, `M3`, `M4`（仅经 `contracts.py` / `service.py`；不被 M4 反向依赖）
- `M7 exp_verdict` → `M1..M6`, `M8`（仅经 `contracts.py` / `service.py`）
- `server.py` / `cli.py` → 全部模块的装配与传输层

## 陷阱登记

| 编号 | 陷阱描述 | 防护策略 | 处理位置 | 测试 |
| --- | --- | --- | --- | --- |
| TRAP-19 | 黑名单/白名单/灰名单/互斥域多条规则同时命中且输入顺序不固定导致结果漂移 | 按显式类型位次（BLACKLIST > WHITELIST > GRAYLIST > MUTEX_DOMAIN）、规则优先级降序与 `rule_id` 字典序确定性裁决 | `src/coupon_ab_breaker/mutex_arbiter/arbiter.py` | `tests/test_mutex_arbiter.py::TestMutexArbiter::test_trap19_rule_arbitration_is_invariant_to_all_rule_permutations` |
| TRAP-23 | 曝光到核销归因时间窗在边界时刻发生跨窗重复归因或遗漏 | 全链路规则有效期与核销归因窗严格采用半开区间 `[start, end)`，精确命中 `end` 时排除当前窗并唯一落入下一邻接窗 | `src/coupon_ab_breaker/mutex_arbiter/arbiter.py` | `tests/test_mutex_arbiter.py::TestMutexArbiter::test_trap23_half_open_attribution_window_excludes_exact_end_boundary` |
| TRAP-24 | 流量比例折算 10,000 桶配额时简单四舍五入导致总桶数漂移（如 9,999 或 10,001） | 基于 `Decimal` 精确算术实现最大余额法（Hamilton method），保证各组区间连续互不重叠且总桶数恒等于 10,000 | `src/coupon_ab_breaker/layer_topology/allocator.py` | `tests/test_layer_topology.py::TestLayerTopology::test_trap24_largest_remainder_exact_10000_conservation_three_way` |
| TRAP-26 | 并发修改实验分桶配置或熔断状态时陈旧提交静默覆盖最新变更 | 在 SQLite WAL 层与业务服务层强制校验 `expected_version`，版本号不匹配时抛出 `OptimisticLockError`（HTTP 409） | `src/coupon_ab_breaker/core/exp_store.py` `src/coupon_ab_breaker/layer_topology/service.py` `src/coupon_ab_breaker/breaker_controller/service.py` | `tests/test_layer_topology.py::TestLayerTopology::test_trap26_optimistic_lock_rejects_stale_version_update` `tests/test_breaker_controller.py::TestBreakerController::test_trap26_breaker_manual_transition_rejects_stale_version` |
| TRAP-32 | CUPED 协方差/方差计算在大偏移量下发生灾难性抵消或常数协变量零方差除零产生 NaN | 采用 Welford 单趟在线均值/方差/协方差归约，并在 `var_x <= 1e-15` 时安全回退 `theta=0.0` 与显式状态码 `ZERO_VARIANCE_FALLBACK` | `src/coupon_ab_breaker/cuped_estimator/estimator.py` | `tests/test_cuped_estimator.py::TestCupedEstimator::test_trap32_welford_handles_large_offset_without_catastrophic_cancellation` `tests/test_cuped_estimator.py::TestCupedEstimator::test_trap32_constant_covariate_zero_variance_falls_back_safely` |
| TRAP-42 | 实验前历史核销协变量混入实验启动后数据导致特征穿越（未来信息泄露） | 严格按时间戳 `event_ts < experiment_start_ts` 截取协变量（不轻信 `phase` 标记），篡改或追加实验后记录绝不改变协变量 | `src/coupon_ab_breaker/cuped_estimator/estimator.py` | `tests/test_cuped_estimator.py::TestCupedEstimator::test_trap42_pit_covariate_unaffected_by_mutating_post_start_records` |
| TRAP-43 | 零转化/全负样本桶、空曝光分片或 0% 配额泄露桶在核销率与卡方计算中触发 0/0 崩溃 | 对零曝光、零转化与零期望配额桶分别返回 `EMPTY_TRAFFIC`、`ZERO_CONVERSION`、`SRM_ZERO_QUOTA_LEAK` 等显式状态码，严禁静默 NaN | `src/coupon_ab_breaker/srm_watchdog/chi_square.py` | `tests/test_srm_watchdog.py::TestSRMWatchdog::test_trap43_empty_traffic_returns_explicit_empty_state_no_div_zero` `tests/test_srm_watchdog.py::TestSRMWatchdog::test_trap43_zero_conversion_buckets_report_explicit_code` |
| TRAP-50 | 实验组将高核销优惠券倾斜投放至首屏高曝光展位制造朴素均值假升 | 引入带倾向裁剪的自归一化逆倾向加权（SNIPS）位置去偏收益估计，剥离展位偏置并在真实收益负向时触发 `IPS_DEGRADATION_TRIP` 熔断 | `src/coupon_ab_breaker/cuped_estimator/estimator.py` `src/coupon_ab_breaker/breaker_controller/circuit.py` | `tests/test_cuped_estimator.py::TestCupedEstimator::test_trap50_ips_exposes_position_bias_false_lift_anti_naive` |
| TRAP-54 | 实验层盐值、分桶配额或熔断版本号变更后路由缓存未失效导致继续输出旧分流结果 | `VersionedRouteCache` 持续比对 SQLite WAL 中的 `(topology_hash, breaker_version)`，一旦指纹漂移立即清除该层旧缓存并重算 | `src/coupon_ab_breaker/ortho_hasher/hash_router.py` | `tests/test_ortho_hasher.py::TestOrthoHasher::test_trap54_salt_change_invalidates_stale_route_cache_automatically` `tests/test_ortho_hasher.py::TestOrthoHasher::test_trap54_breaker_state_change_invalidates_cache_and_forces_control` |
| TRAP-55 | 灰度合法扩量（如 90/10→50/50→20/80）后，SRM 拿最新配比套全部历史样本，早期队列必然“失配”导致误熔断 | 每轮配比写入不可变 `ratio_versions`；SRM 按用户入组队列版本或事件所属版本/臂段分层，各层用各自配比做卡方后合并 $\sum\chi^2$、$\sum df$；单版本层自动退回原路径 | `src/coupon_ab_breaker/srm_watchdog/service.py` `src/coupon_ab_breaker/srm_watchdog/stratified.py` `src/coupon_ab_breaker/ramp_rollout/service.py` | `tests/test_ramp_rollout.py::CohortAwareSRMTests::test_trap55_cohort_srm_checks_each_enrollment_cohort_against_own_ratio` `tests/test_ramp_rollout.py::CohortAwareSRMTests::test_trap55_event_srm_stratifies_by_ratio_era_without_cohort_rows` `tests/test_ramp_rollout.py::RampHttpAndCliTests::test_cli_ramp_demo_reproduces_false_trip_and_fixes_it` |
| TRAP-56 | 调权直接重排桶位，老客哈希桶不变但所属臂漂移，换组无回执、无时点；换组前曝光/核销被算进新臂造成分布漂移与收益失真 | 队列化分流以“回执桶 + 当前版本区间”重算哈希臂，臂变化即写 `group_switch_receipts`（含 `switch_ts` 与版本对），并维护半开 `arm_segments [start,end)`；事件按时间命中臂段归属，`event_ts==switch_ts` 归新臂；规则覆盖/熔断回退不计换组 | `src/coupon_ab_breaker/ramp_rollout/service.py` `src/coupon_ab_breaker/ramp_rollout/cohort.py` | `tests/test_ramp_rollout.py::GroupSwitchReceiptTests::test_trap56_switch_leaves_receipt_timestamp_and_half_open_segments` `tests/test_ramp_rollout.py::GroupSwitchReceiptTests::test_rule_override_and_breaker_fallback_do_not_create_ratio_switch` |
| TRAP-57 | 每轮配比不留历史，调权后旧裁决仍被当作有效结论继续发布 | `ratio_versions` 以 `(layer_id,version)` 为主键保存原始权重与精确桶快照；发布新版本即在同一持久化底座把旧 `verdict_ledgers.validity` 置 `SUPERSEDED` 并记录 `superseded_by_version`；过期 `expected_version` 仍走乐观锁 409 | `src/coupon_ab_breaker/core/exp_store.py` `src/coupon_ab_breaker/ramp_rollout/service.py` | `tests/test_ramp_rollout.py::RampVersioningTests::test_trap57_every_ratio_round_is_persisted_as_immutable_version` `tests/test_ramp_rollout.py::RampVersioningTests::test_trap57_publishing_new_ratio_invalidates_prior_verdicts` |
| TRAP-58 | 分流回执、换组回执与裁决结果各说各话：引用不存在的配比版本、换组无 backing receipt、回执序列中臂移动没有换组凭证，裁决单仍判健康 | `RampRolloutService.reconcile_ramp` 做四方对账（版本快照哈希、回执版本存在性、换组孤儿检查、臂段链连续性、按各版本快照重算回执哈希臂的移动-换组配对、裁决有效性计数）；对账失败折叠进 M7 `ReconciliationAudit`，裁决直接落 `AUDIT_RECONCILIATION_FAILED` | `src/coupon_ab_breaker/ramp_rollout/service.py` `src/coupon_ab_breaker/exp_verdict/reconciler.py` `src/coupon_ab_breaker/exp_verdict/service.py` | `tests/test_ramp_rollout.py::RampReconciliationTests::test_trap58_reconciliation_detects_unknown_version_orphan_and_missing_switch` `tests/test_ramp_rollout.py::RampHttpAndCliTests::test_http_ramp_routes_publish_assign_srm_reconcile` |
