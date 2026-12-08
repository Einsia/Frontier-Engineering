# 碳排与 SLO 感知的 LLM 推理请求调度任务

本文件是 `Task.md` 的中文版本，提交契约和评分规则以两者共同描述为准。

## 背景

多区域 LLM 推理服务可以把请求路由到碳强度不同的电网区域。只看当前最绿区域会产生真实工程风险：绿色地区容量有限，集中流量会带来排队、prefill 竞争和 KV cache 压力，进而破坏 TTFT/TPOT 尾延迟。

本任务在确定性、仅用 CPU 的模拟器中评测请求级调度策略。Workload 来自真实 LLM trace，性能系数来自公开分析拟合。

## 目标

每个决策 tick 为所有新到达的 pending 请求选择一个区域和释放时间。在满足约束的前提下最小化运行碳排。

- TTFT 预算 3000 ms；
- TPOT 预算 100 ms；
- 最大延迟 <= 5 秒；
- 所有请求在 drain deadline 前完成；
- 模拟器强制 GPU、batch 和 KV cache 容量约束。

TTFT/TPOT 超预算属于请求级诊断指标，不会自动使场景失效。

## 提交契约

在 `scripts/init.py` 中实现：

```python
def reset_policy() -> None:
    ...

def decide_actions(observation: dict) -> list[dict]:
    ...
```

每个请求恰好返回一个动作，动作只能包含三个字段：`request_id`、`region`、`release_at_s`。区域只能是 `br_south`、`us_pjm`、`us_miso`、`jp_tokyo`。释放时间必须有限，并满足 `arrived_at_s <= release_at_s <= latest_release_s`。

缺失、重复、格式错误、非法区域或超出等待窗口的动作会被拒绝。策略不得读取 trusted references、推断 hidden 场景身份或在 episode 之间保留状态。

## 观测

策略能看到当前时间、各区域当前及预测碳强度、区域容量和负载、KV cache 使用、RTT、pending 请求的 ID、到达时间、最晚释放时间、输入长度和源区域。

策略看不到输出长度、真实未来碳强度、未来到达请求和 hidden 场景参数。

## 评分

令 `C_RR` 和 `C_CAND` 分别为同一场景中 RoundRobin 与候选策略的运行碳排克数：

```text
score = 100 * (C_RR - C_CAND) / C_RR
```

该式与 Carbon-SLO 的“同一 workload 下相对 RoundRobin 的运行碳排节省”比较代数一致，但作为本
benchmark 的标量分数是归一化适配；论文报告碳排节省，并未逐字定义这个 0–100 分制。

RoundRobin 为 0 分；碳排降低 10% 为 10 分。只有 20 个场景全部有效时，combined score 才是
场景分数的均值；否则为 `-1e18`。

## 碳排口径

运行碳排包含活跃 prefill/decode 能耗、GPU 空闲能耗和 PUE，不包含独立 host 能耗、制造、
隐含和报废排放。它是 reduced-boundary adaptation，不是论文完整碳核算的复现，也不是完整
生命周期碳足迹。

## 数据来源

BurstGPT (`arXiv:2401.17644`, CC BY 4.0) 提供派生 workload；Carbon-SLO 提供公开分析拟合系数。碳强度 tape、RTT、容量、PUE 和源区域权重明确是合成假设。详细边界见 `references/design_notes.md`。

## 本地验证

```bash
python verification/evaluator.py scripts/init.py
python -m unittest discover -s benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/tests -v
```

starter 是 RoundRobin 参考策略，预期有效且分数为 0。
