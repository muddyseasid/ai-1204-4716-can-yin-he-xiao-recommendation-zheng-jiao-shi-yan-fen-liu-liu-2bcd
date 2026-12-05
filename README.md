> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 餐饮核销推荐正交实验分流与流量互斥熔断引擎 (`coupon_ab_breaker`)

面向餐饮优惠券推荐场景的纯 Python 3.11 标准库正交实验分流与自动熔断引擎。核心业务链路将餐饮推荐实验流量请求路由至 10,000 桶正交分层拓扑，结合显式优先级人群定向与半开时间窗归因、实时样本比例失配（SRM）卡方探测、严格 Point-in-Time 的 Welford CUPED 方差缩减与 SNIPS 首屏位置去偏收益评估，在检测到 SRM 失配或核销退化时通过 SQLite WAL 状态写回立即触发熔断并将后续流量切回对照组，最终输出可复核的对账裁决单。

针对灰度逐步扩量场景，引擎内置 **M8 配比版本化扩量（`ramp_rollout`）**：每轮权重配比不可变留版本，调权即发布新版本并立即对新流量生效；老客因桶位边界移动而换组时生成带时点的换组回执与半开臂段，换组前的曝光/核销只归属旧臂；SRM 按各用户入组时的配比（分版本/分队列分层卡方）核对，合法扩量不再误熔断；调权后旧裁决单自动标记 `SUPERSEDED`，分流回执、换组回执、臂段与裁决单四方对账一致。

## 技术与架构特点

- **零第三方依赖**：仅依赖 Python 3.11 标准库（`sqlite3`、`hashlib`、`decimal`、`math`、`http.server`、`argparse`、`unittest`），支持 Apple Silicon (arm64) 与 x86_64 容器秒级启动。
- **8 个物理隔离业务子包**（严格 DAG，跨模块仅经 `__init__.py` / `contracts.py` / `service.py` 交互）：
  1. `layer_topology`：正交层配置、最大余额法 10,000 桶精确守恒切分与乐观锁版本控制。
  2. `ortho_hasher`：独立层盐值 SHA-256 确定性分桶路由、版本指纹缓存自动失效与跨层正交卡方独立性检验。
  3. `mutex_arbiter`：黑名单/白名单/灰名单/互斥域规则顺序无关优先级裁决与 `[start, end)` 半开归因窗口。
  4. `srm_watchdog`：Pearson 卡方拟合优度与纯标准库正则化不完全伽马 p 值计算、零转化/空曝光安全除零保护、多配比版本分层 SRM 合并。
  5. `cuped_estimator`：严格 `event_ts < experiment_start_ts` 的 Point-in-Time 协变量切片、Welford 单趟方差/协方差计算与 SNIPS 首屏展位倾向去偏。
  6. `breaker_controller`：`CLOSED / OPEN / HALF_OPEN` 熔断状态机、乐观锁防陈旧覆盖与 SQLite WAL 即时状态写回。
  7. `exp_verdict`：跨模块状态传播核验、分桶与回执对账及带 SHA-256 校验码的可复核裁决单；裁决单内嵌 M8 扩量对账。
  8. `ramp_rollout`：配比轮次不可变版本（`ratio_versions`）、入组队列（`user_cohorts`）、带时点的换组回执（`group_switch_receipts`）、半开臂段归因（`arm_segments`）、按入组配比的队列/版本分层 SRM、旧裁决失效与回执-裁决对账（TRAP-55..TRAP-58）。

## 快速运行

### 1. 运行完整单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与退化校验

```bash
# 健康正交分流 + SRM 失配熔断 + IPS 位置偏置假升反例
PYTHONPATH=src python3 -m coupon_ab_breaker.cli demo

# 零转化桶、空曝光分片、规则冲突与半开边界退化场景
PYTHONPATH=src python3 -m coupon_ab_breaker.cli degraded

# 灰度 10% -> 50% -> 80% 合法扩量：换组回执、入组配比 SRM、旧裁决失效与对账
PYTHONPATH=src python3 -m coupon_ab_breaker.cli ramp-demo

# 查看某层的配比版本 / 队列 SRM / 扩量对账（可配合 --db 指向持久化库）
PYTHONPATH=src python3 -m coupon_ab_breaker.cli ramp-versions --layer layer_ramp_dining
PYTHONPATH=src python3 -m coupon_ab_breaker.cli ramp-srm --layer layer_ramp_dining --source cohort
PYTHONPATH=src python3 -m coupon_ab_breaker.cli ramp-reconcile --layer layer_ramp_dining
```

`ramp-demo` 会同时输出“拿最新 80/20 配比套全部历史”的朴素 SRM（必然误报 `SRM_DETECTED`）与按配比版本分层的 SRM（`STRATIFIED_SRM_OK`，熔断保持 `CLOSED`）对照，以及全部换组回执与裁决单失效轨迹。

### 3. 启动纯标准库 HTTP API 服务

```bash
PYTHONPATH=src python3 -m coupon_ab_breaker.server --host 0.0.0.0 --port 8000
```

容器部署（默认映射宿主机 `18216 -> 8000`）：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18216/healthz
curl -s http://127.0.0.1:18216/routes
```

## 文档索引

- 架构与陷阱登记：[docs/DEPTH.md](docs/DEPTH.md)
- 数据契约与接口规范：[docs/SPEC.md](docs/SPEC.md)
- 默认策略配置：[configs/ab_policy.json](configs/ab_policy.json)
