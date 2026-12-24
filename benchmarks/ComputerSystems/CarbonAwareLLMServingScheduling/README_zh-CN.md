# 碳排与 SLO 感知的 LLM 推理请求调度

本 benchmark 的中文导航文档。

## 目标

在地理分布式 LLM 推理部署中，为每个请求选择一个电网区域和可接受的释放时间。
策略需要降低 **运行碳排**，同时保留可观测的交互式服务质量：

- TTFT 预算为 3000 ms；
- TPOT 预算为 100 ms；
- 所有请求都在 drain deadline 前完成；
- 单个请求最多延迟 5 秒；
- GPU 数量、每卡 batch 上限和 KV cache 容量都是有限的。

候选策略只能看到脱敏观测，不能看到输出长度、真实未来碳强度、未来到达请求或场景元数据。

## 工程问题与论文支撑

该问题直接来自论文 **Dissecting the Carbon-SLO Tension in Geo-Distributed LLM
Serving**（<https://arxiv.org/abs/2610.14571>）。论文研究地理分布式 LLM 服务中的排队、
continuous batching、prefill/decode 与 KV admission，并在 TTFT/TPOT 目标下比较相对
RoundRobin 的碳排节省。其 Llama-3.1-8B 实验使用 3 秒 TTFT 和 100 ms TPOT 预算。

“把请求发给当前最绿的地区”并不一定好：绿色区域容量有限，集中路由会导致排队并拉高
TTFT；prefill batch 和 KV cache 压力也会抬高 TPOT。反过来，完全均匀分配会忽略区域
碳强度的差异。短时等待可以把工作移到更清洁的时间窗口，但会消耗延迟预算。本任务就是
研究空间路由、短时等待、批处理、KV cache 和 SLO 之间的联合权衡。

## Evaluator 真实性

本 evaluator 是对论文评测口径的有界适配，不是另创一套评分方法：

- **RoundRobin 参考策略：** 复现 Carbon-SLO 仓库中按区域排序轮询的指针行为。
- **碳排分数：** `100 * (C_RR - C_CAND) / C_RR`，即对 Carbon-SLO“同一
  workload 下相对 RoundRobin 的运行碳排节省”比较的 benchmark 归一化适配。
  论文报告该节省比较，但并未逐字定义本 benchmark 的标量分数。
- **延迟诊断：** 请求级 TTFT/TPOT violation fraction 与 TTFT p50/p90/p99，
  对齐 Carbon-SLO 的评测指标。
- **能耗与延迟系数：** 复制 Carbon-SLO 公开的 Llama-3.1-8B、TP=1 分析拟合产物。
- **Workload：** 派生自 BurstGPT `BurstGPT_1.csv`，遵循 CC BY 4.0。

Evaluator 只有 `RoundRobinPolicy` 一个参考策略，候选策略与它在完全相同的 episode
workload 上比较。

额外发布的 `baseline/lowest_carbon_region.py` 是当前最低碳区域 sanity baseline，
只用于对照，不参与评分参考。它把每个 pending 请求路由到观测中当前碳强度最低的区域，
平局时按 region id 字典序决定，并且不会替代 `RoundRobinPolicy`。

来源、固定 revision、哈希和保真度限制见 `references/PROVENANCE.md` 与
`references/provenance.json`。

## 提交契约

候选文件是 `scripts/init.py`，必须提供：

```python
def reset_policy() -> None:
    ...

def decide_actions(observation: dict) -> list[dict]:
    ...
```

对 `observation["requests"]` 中的每个请求，必须返回且只返回一个动作，字段也必须恰好为：

```python
{
    "request_id": "req_...",
    "region": "br_south",      # 或 us_pjm、us_miso、jp_tokyo
    "release_at_s": 12.5,      # arrived_at_s <= release_at_s <= latest_release_s
}
```

缺失、重复、格式错误、非法区域或超出等待窗口的动作都会使场景无效。

## 评测

评测包含 12 个 dev 场景和 8 个 holdout 场景。每个场景有固定的 BurstGPT 派生窗口、
确定性合成碳强度 tape、容量 profile 和 seed。请求 ID 是 episode 内生成的 opaque
值 `req_<16 位小写十六进制>`，不是 window index，也不编码 scenario、seed 或源行身份。
Holdout 命名和 opaque ID 只能降低便利性过拟合；固定公开 holdout 不是密码学秘密。
除非未来引入真正隐藏的 holdout，本 benchmark **不声称** 对 unseen workload 实例具备
泛化能力。

令 `C_RR` 和 `C_CAND` 分别为同一场景中 RoundRobin 与候选策略的运行碳排克数：

```text
score = 100 * (C_RR - C_CAND) / C_RR
```

RoundRobin 为 0 分；碳排降低 10% 为 10 分。只有 20 个场景全部有效时，combined score
才是场景分数的均值；否则为无效哨兵值 `-1e18`。

TTFT/TPOT 超预算属于请求级诊断指标，不会自动使场景失效，也不会被塞进自造的标量惩罚。
动作格式错误、请求未分配、drain deadline 未完成、worker 超时或协议错误才会使场景无效。

## 碳排口径

`operational_carbon_g` 包含 prefill/decode 活跃能耗、GPU 空闲能耗和 PUE，不包含独立
host 能耗、制造、隐含和报废阶段排放。它不是完整生命周期碳足迹，也不是 Carbon-SLO
全部碳核算范围的完整复现。

## 数据来源

- Carbon-SLO：<https://arxiv.org/abs/2610.14571>，
  <https://github.com/topcuburak/carbon-slo-at-geoscale>，revision
  `34428ee4829828ff9c593a7b403f4c337af82a36`，MIT。
- BurstGPT：<https://arxiv.org/abs/2401.17644>，
  <https://github.com/HPMLL/BurstGPT>，revision
  `d895a53bb7b8ec137d0d2fe203b335835a78c10a`，CC BY 4.0。
- Fixture 包含 20 个确定性的 4 小时窗口：删除失败行、时间戳量化到 0.5 秒、同一时间戳
  折叠、token 长度缩放 0.5。simulator 在构造 episode 时选取固定的 30 分钟到达切片。
- 碳强度 tape、RTT、PUE、容量 profile、源区域权重、决策周期和最大延迟都是合成场景假设。

## 环境准备

> **默认安全评测前置条件：** evaluator 需要 Linux 和可用的
> `bubblewrap`（`bwrap`）。缺少 Linux 或 `bubblewrap` 时，默认 evaluator 会
> fail closed，并以退出码 `2` 失败。`--unsafe-local` 仅用于开发，不提供等价隔离，
> 不能作为安全验证或正式 baseline 证据。

运行任何 evaluator 命令前，先检查 Linux 沙箱前置条件：

```bash
uname -a
command -v bwrap
bwrap --version
```

- Python 3.10 或更高版本。
- evaluator 仅使用 Python 标准库，不需要第三方包。
- 正常运行 evaluator 不需要 GPU、vLLM、Docker，也不需要下载 BurstGPT CSV。
- Unified benchmark ID：`ComputerSystems/CarbonAwareLLMServingScheduling`。

在仓库根目录准备并激活统一驱动环境：

```bash
bash init.sh
source .venvs/frontier-eval-driver/bin/activate
```

下方的直接 evaluator 命令不依赖这个驱动环境；如果环境已经激活，可跳过准备步骤。
只有 fixture 逐字节重建检查需要源 CSV。

## 本地运行

以下命令使用默认的 isolated evaluator。收集安全或 baseline 证据时不要添加
`--unsafe-local`。如果上面的检查显示 `bubblewrap` 缺失，在 Linux 上可执行
`sudo apt-get update && sudo apt-get install -y bubblewrap`（Debian/Ubuntu）。
仓库中的 Linux CI workflow 会执行相同的检查和命令。

在任务目录下：

```bash
python verification/validate_provenance.py
python verification/evaluator.py scripts/init.py
python verification/evaluator.py baseline/lowest_carbon_region.py
python -m unittest discover -s tests -v
```

用固定源 CSV 检查 fixture 是否可逐字节重建：

```bash
python scripts/prepare_workload_fixture.py --source-csv /path/to/BurstGPT_1.csv --check
```

在仓库根目录下：

```bash
python -m unittest discover -s benchmarks/ComputerSystems/CarbonAwareLLMServingScheduling/tests -v
python -m frontier_eval task=unified task.benchmark=ComputerSystems/CarbonAwareLLMServingScheduling algorithm.iterations=0
```

starter 就是 RoundRobin 参考策略，必须得到精确的 0 分。有效策略应在所有场景有效的
前提下把运行碳排降到同 workload 的 RoundRobin 以下。在修复后的 simulator 上，这个
非参考的最低碳区域 sanity baseline 在 commit
`3841947f03be2d5e940498bf76f009d470345fd1` 上的分数为
`26.110212335932783`（平均运行碳排 `229.1408997 g`，RoundRobin 为
`311.6403604 g`）。评审中旧的 `25.63` 早于 simulator 时间核算和 fractional
progress 修复。

## 隔离和限制

默认 worker 路径在支持 `bubblewrap` 的 Linux 上隔离候选的文件系统、进程和网络访问。
临时 workspace 只放入候选、worker 协议和启动所需 runtime，evaluator 资产不会暴露到该
namespace 中。worker 通过带认证的 `AF_UNIX` socket 与 evaluator 通信，候选 stdout
会被重定向。

当 Linux 或 `bubblewrap` 不可用时，安全模式会 fail closed。开发专用的
`--unsafe-local` 会在宿主文件系统上运行，不能作为候选隔离已验证的证据。托管评测仍需
提供外层容器和平台级控制。

模拟器是仅用 CPU 的分析模型，不启动真实 GPU 或 vLLM，也不复现 Carbon-SLO 的完整
16 数据中心拓扑和真实碳强度遥测。结果不能被描述为生产环境的实测节能。
