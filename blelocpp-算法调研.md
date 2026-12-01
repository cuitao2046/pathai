# blelocpp 蓝牙信标定位算法调研

- 仓库：<https://github.com/hulop/blelocpp>
- 调研对象：`master`（commit `72b4bd3b32afc7fd1ce0ca01443348c31cd187ad`）
- 关联项目：NavCog3（iOS 端通过 `HLPLocationManager` 调用本库）、`hulop/BLELocalization`（同源 Java 参考实现）

---

## 1. 结论

blelocpp 是 NavCog3 的定位内核（C++），算法链条为：

**指纹训练（GP-LDPL 无线地图） → 粒子滤波在线定位（PDR/随机游走运动模型 + 建筑地图约束） → 定位状态机（粗定位 → 平滑 → 跟踪）**

与 Java 参考实现相比，blelocpp 补齐了工程化关键能力：

1. 定位状态机与多帧平滑，输出稳定后才转入跟踪；
2. 观测混合（kidnapping recovery）与权重监控，可在环境突变后自动重定位；
3. ESS 自适应重采样、网格重采样；
4. 观测相关楼层更新 + 气压计强制楼层更新；
5. 跨层似然放大、延迟观测预测、逐粒子 RSSI 偏置与航向偏置估计。

---

## 2. 代码地图

| 模块 | 文件 | 职责 |
| --- | --- | --- |
| 入口/编排 | `ble-cpp/src/localizer/BasicLocalizer.cpp` | 接收传感器/信标、定位状态机、平滑、参数装配 |
| 滤波核心 | `ble-cpp/src/impl/StreamParticleFilter.cpp` | 预测、加权、ESS、重采样、楼层更新、状态监控 |
| 观测模型 | `ble-cpp/src/model/GaussianProcessLDPLMultiModel.cpp` | LDPL 均值 + GP 残差 + 逐信标似然 |
| GP | `ble-cpp/src/model/GaussianProcess.hpp` | 核矩阵、预测、交叉验证选超参 |
| 运动模型 | `ble-cpp/src/model/PoseRandomWalker.cpp` | 标准 PDR |
| 运动模型 | `ble-cpp/src/model/WeakPoseRandomWalker.cpp` | 弱姿态 PDR（连续时间噪声） |
| 建筑约束 | `ble-cpp/src/model/SystemModelInBuilding.cpp` | 楼梯/电梯/扶梯/墙体/楼层跳变 |
| 重采样 | `ble-cpp/src/filter/GridResampler.cpp` | 系统/分层网格重采样 |
| 初始化 | `ble-cpp/src/impl/StatusInitializerImpl.cpp`、`mc/MetropolisSampler.hpp` | 指纹点采样 / MCMC 观测相关初始化 |
| 传感器 | `sensor/PedometerWalkingState.cpp`、`sensor/OrientationMeterAverage.cpp` | 走路检测、航向圆周平均 |
| 训练/评测 | `tools/BasicLocalizer` | `-m model.json -t test.log -o result.csv` |

---

## 3. 状态与参数

### 3.1 状态向量

`ble-cpp/src/core/State.hpp`：

```text
State = Pose(x, y, z, floor) + orientation + velocity + normalVelocity
        + orientationBias + rssiBias + weight
        + timestamp + history(环形缓冲)
```

- `orientationBias`：设备航向与地图航向的偏差，逐粒子估计；
- `rssiBias`：设备/持握导致的 RSSI 系统偏差，逐粒子估计，并在观测模型中被扣除；
- `weight`：粒子权重；
- `history`：供 `tDelay` 延迟预测使用。

### 3.2 关键参数

`ble-cpp/src/localizer/BasicLocalizer.hpp` 中的 `BasicLocalizerParameters`：

| 参数 | 默认值 | 含义 |
| --- | --- | --- |
| `nStates` | 1000 | 粒子数 |
| `localizeMode` | `ONESHOT` | 单次定位；跟踪需设为 `RANDOM_WALK_ACC_ATT`、`WEAK_POSE_RANDOM_WALKER` 等 |
| `nSmooth` | 10 | 定位阶段平滑窗口 |
| `nSmoothTracking` | 1 | 跟踪阶段平滑窗口 |
| `alphaWeaken` | 0.3 | 似然软化系数 |
| `effectiveSampleSizeThreshold` | 1000 | ESS 重采样阈值 |
| `nStrongest` | 10 | 只取最强 N 个信标 |
| `meanVelocity` | 1.0 m/s | 平均步速 |
| `stdVelocity` | 0.3 m/s | 步速先验标准差 |
| `diffusionVelocity` | 0.1 | 速度随机游走扩散 |
| `minVelocity` / `maxVelocity` | 0.1 / 1.5 m/s | 速度截断区间 |
| `stdRssiBias` | 2.0 dB | RSSI 偏置噪声 |
| `diffusionRssiBias` | 0.2 dB | RSSI 偏置随机游走 |
| `stdOrientation` | 3° | 航向测量噪声 |
| `stdOrientationBias` | 10° | 航向偏置噪声 |
| `angularVelocityLimit` | 30°/s | 转弯降速阈值 |
| `maxIncidenceAngle` | 45° | 撞墙入射角上限 |
| `weightDecayHalfLife` | 5 | 撞墙权重衰减半衰期 |
| `nBurnIn` | 1000 | Metropolis 初始化 burn-in 步数 |
| `burnInRadius2D` | 10 m | Metropolis 转移半径 |
| `mixProba` | 0 | 观测混合概率 |
| `rejectDistance` | 5 m | 混合样本接受距离 |
| `tDelay` | -1（不启用） | 延迟观测预测（单位约 1 s） |

> 默认 `localizeMode = ONESHOT`：不做跟踪，每次收到信标都重新全局初始化，仅做平滑输出。

---

## 4. 观测模型（核心）

### 4.1 LDPL 均值 + 每信标参数

`GaussianProcessLDPLMultiModel::ITUModelFunction`：

```text
d = max( sqrt(dx² + dy² + distanceOffset²), ε )
μ_ITU(x,b) = θ_b0·(-10·log10 d) + θ_b1 - floorLoss
floorLoss = 0                    , 同层
          = θ_b2·|Δfloor| + θ_b3 , 跨层
μ = max(μ_ITU, minRssi)
```

- 每个信标独立一套参数 `θ_b = (n_b, A_b, fa_b, fb_b)`；
- 训练时用岭回归把 `θ_b` 向全局均值收缩（λ 可配置），避免单信标样本过少导致过拟合；
- `distanceOffset` 是常数垂直偏移（默认 0.1 m 量级），不代表真实层高；跨层衰减由 `fa/fb` 线性项建模。

### 4.2 GP 残差

```text
核:     k(x,x') = σf² · exp( -Σ_i (xi-xi')² / (2·li²) )
训练:   dY = RSSI - μ_ITU(X)
预测:   μ(x,b) = μ_ITU(x,b) + k*ᵀ (K + σn²I)⁻¹ dY_b
```

- 核长度尺度 `[2, 2, 2, 0.01]`（x/y/z/floor），楼层方向近似独立；
- 超参由 `GaussianProcess::fitCV` 交叉验证选择：`σf ∈ {1,2,3,5}`、`l ∈ {1,2,3,4,5,7,9}`、`l_floor = 0.01`、`σn ∈ {1}`；
- **注意**：在线似然使用的不是 GP 后验方差，而是训练统计的“逐信标残差 RMS”，因此方差与粒子位置无关。

### 4.3 似然

`GaussianProcessLDPLMultiModel::computeLogLikelihood`：

```text
logLL(x) = Σ_b logN( rssi_b - rssiBias(x) ; μ(x,b), σ_b · [跨层放大系数] )
```

实现细节：

| 机制 | 行为 |
| --- | --- |
| 未知信标 | 默认忽略；开启 `fillsUnknownBeaconRssi` 后，按 `N(minRssi, σ_unknown)` 计似然（惩罚“本该收不到却收到强信号”的位置） |
| 跨层 | `coeffDiffFloorStdev` 放大跨层信标的标准差，降低跨层误匹配 |
| 最差似然截断 | `applyLowestLogLikelihood` 对跨层似然设下限，避免过度惩罚 |
| 噪声分布 | 可切换正态分布 / t 分布（`normalFunction(NORMAL/TDIST)`） |
| 延迟预测 | `tDelay > 1` 时取状态历史中约 1 s 前的状态，对预测均值做平均，抵消扫描延迟 |
| 逐信标 σ | `σ_b = sqrt(mean((rssi - μ)²))`，可用 Gamma 先验收缩 |
| 信标筛选 | `RegisteredBeaconFilter` → `StrongestBeaconFilter(nStrongest)` |

### 4.4 训练流程

`GaussianProcessLDPLMultiModelTrainer::train()`：

1. 连续采样段求均值（降噪、对齐时间）；
2. 逐信标拟合 LDPL 参数（最小二乘 + λ 正则，迭代重加权处理 `minRssi` 截断）；
3. 计算残差 `dY`，GP `fitCV` 选核超参并求 `invKy`；
4. 用原始（未平均）样本统计每信标残差标准差；
5. 序列化为模型文件（cereal JSON / 二进制）。

---

## 5. 运动模型

### 5.1 PoseRandomWalker（标准 PDR）

`ble-cpp/src/model/PoseRandomWalker.cpp`：

```text
dt = (t - t_prev) / 1000

# 状态扰动（行走或允许静止更新时）
orientationBias += N(0, diffusionOrientationBias · dt)
rssiBias        ~ TruncN(rssiBias, diffusionRssiBias · dt, [-10, 10])
normalVelocity  ~ TruncN(nV, diffusionVelocity · dt, [minV, maxV])

# 航向
orientation = normalize(yaw - orientationBias + N(0, stdOrientation · dt))

# 转弯降速
turnRate = sqrt(1 - min(1, (Δθ / angularLimit)²))

# 速度与位置
v = nV · velocityRate · turnRate          (nSteps > 0)
v += relativeVelocity                     (扶梯等场景)
x += v · cos(orientation) · dt
y += v · sin(orientation) · dt
```

要点：

- 速度单位 m/s，按秒积分，**与采样频率无关**；
- 行走检测由计步器 `nSteps > 0` 驱动，静止时不前进；
- `velocityRate` 由建筑模型按“普通地面 / 楼梯 / 电梯 / 扶梯”动态设置；
- 撞墙时通过 `moveWithAngle` 沿墙滑动，并可能按 `weightDecayRate` 衰减权重。

### 5.2 WeakPoseRandomWalker（弱姿态 PDR）

`ble-cpp/src/model/WeakPoseRandomWalker.cpp`：

```text
x += poseRwr · v · cos(θ) · dt + rwr · σ · N(0,1) · sqrt(dt)
y += poseRwr · v · sin(θ) · dt + rwr · σ · N(0,1) · sqrt(dt)
```

- 噪声按 `sqrt(dt)` 缩放（布朗运动近似），比 PoseRandomWalker 更符合连续时间；
- 每次重采样后（`wasFiltered`）才对 `orientationBias / rssiBias / normalVelocity` 做长期扰动，避免重复加噪；
- `probabilityOrientationBiasJump` 允许航向偏置跳变，`probabilityBackwardMove` 允许倒走；
- `poseRandomWalkRate` / `randomWalkRate` 控制“定向运动”与“随机游走”的混合比例。

### 5.3 建筑约束

`ble-cpp/src/model/SystemModelInBuilding.cpp`：

| 场景 | 行为 |
| --- | --- |
| 普通地面 | 调用底层 PDR；新位置穿墙时尝试沿墙滑动；仍失败则原地并衰减权重 |
| 楼梯 | 按 `pUp/pDown/pStay` 上下层，边界层重归一化，且必须落在合法楼梯区域 |
| 电梯 | 以 `pStay` 留层，否则在合法楼层中随机跳到电梯区域 |
| 扶梯 | 上下行 + 固定相对速度 `relativeVelocityEscalator`，强制移动 |
| 楼层跳变 | 以 `probabilityFloorJump` 跳到任意可通行楼层（默认 0，仅用于恢复） |

速度系数示例：地面 1.0、楼梯/电梯 0.5、扶梯 0.5 + 0.4 m/s 相对速度。

---

## 6. 滤波主循环

### 6.1 输入节奏

- `putAcceleration`：计步器更新；仅当 `accelerationIsUpdated && attitudeIsUpdated` 才触发一次**预测**；
- `putAttitude`：航向滤波更新；
- `putBeacons`：触发**观测更新**（并可能触发楼层更新）。

### 6.2 putBeacons 流程

```text
1. 信标清洗: RSSI ∈ (minRssi, maxRssi)
           → RegisteredBeaconFilter → StrongestBeaconFilter(nStrongest)
2. 楼层更新（可选）
3. checkIfDoFiltering: 若粒子 2D/z/floor 离散度都低于下限 → 跳过加权（省算力）
4. 观测混合（每 3 s 或 mixProba > 0）:
   用 Metropolis 生成候选，若远离当前粒子分布则替换
5. 逐粒子 logLL（可延迟预测）
6. 状态监控: 比较“当前粒子最大 logLL”与“混合样本最大 logLL”
7. α-weaken: logLL *= alphaWeaken
8. w ∝ exp(logLL - max) × 先验权重 → 归一化
9. ESS = 1 / Σw²；ESS ≤ 阈值 → 重采样；否则保留
10. 重采样后等权
```

### 6.3 重采样

`ble-cpp/src/filter/GridResampler.cpp`：系统重采样 / 分层重采样，标准累积权重 + 网格点实现。

> 默认 `effectiveSampleSizeThreshold = nStates`，而 ESS 最大就是 `nStates`，因此默认**几乎每次观测都会重采样**。若希望“只在退化时重采样”，需把阈值调到 `nStates/2` 左右。

### 6.4 状态监控（绑架检测）

```text
w = exp(maxLL_current) / (exp(maxLL_current) + exp(maxLL_mix))
if w < 1e-5 (STABLE)           → UNSTABLE
连续 unstableLoop(5) 次仍低    → UNKNOWN → 触发全局重定位
```

这套机制可在“环境突变 / 手机换手 / 被引导离开”时自动恢复。

---

## 7. 楼层处理

两层机制：

1. **观测相关楼层更新**（每次收到信标）
   - `COUNT` 模式：以观测信标楼层的众数作为代表楼层，粒子若不在观测楼层集合中则改层（需可通行）；
   - `WEIGHT` 模式（默认）：对每个候选楼层用观测模型算 logLL，再按权重为每个粒子随机抽楼层。
2. **气压计强制楼层更新**
   - 维护高度变化队列，平均高度变化超过 `heightChangedCriterion` 才允许触发；
   - 高度变化期间 `disableStatusChangeOnHeightChanging` 冻结状态切换，避免电梯/楼梯途中误判；
   - 过渡区域粒子降权（`weightTransitionArea`），并可把普通粒子混合到最近过渡区域（`mixtureProbaTransArea`）。

---

## 8. 定位状态机与平滑（BasicLocalizer）

```text
UNKNOWN --std2D<8--> LOCATING --std2D<5 且平滑窗口满--> STABLE
   ↑                    |                              |
   └----std2D>10--------┴-----------std2D>10-----------┘
```

- `std2D = pow(compute2DVariance(states), 1/4)`，是粒子 2D 离散度的度量；
- 定位阶段：每次信标都 `resetStatus`（全局重定位），并把最近 `nSmooth` 次粒子合并后取均值输出；
- 同时估计 `rssiBias` 均值（`estimatedRssiBias`），供上层读取；
- 若配置 `headingConfidenceForOrientationInit`，用“设备航向 / 已跟踪粒子的 orientationBias”重设粒子朝向，污染比例 = 1 - 置信度；
- 收敛到 STABLE 后：以平滑均值为中心、以粒子标准差为尺度 `resetStatus(mean, stdev)` 重置滤波器，之后进入**跟踪模式**（`putBeacons` 只做滤波更新）；
- 跟踪阶段平滑窗口降为 `nSmoothTracking`（默认 1），避免输出滞后。

其他行为：

- `putAcceleration` 只在 `STABLE / UNSTABLE` 时转发给滤波器，其他状态不做 PDR；
- 支持偏航漂移校正（`yawDriftAdjuster`）与 `SMOOTH_RSSI`（多帧 RSSI 平均）两种前端处理；
- `SMOOTH_RSSI` 会把最近 `nSmooth` 帧同一信标的 RSSI 取平均。

---

## 9. 初始化

两套初始化：

1. **指纹点采样**（`StatusInitializerImpl::initializeStates`）
   - 从 `DataStore` 的采样位置中过滤可通行点；
   - 随机抽样 + 位置扰动（`stdX / stdY`）；
   - 随机朝向 0~2π、随机速度、随机 `orientationBias`、随机 `rssiBias`，等权。
2. **Metropolis 观测相关初始化**（`mc/MetropolisSampler`）
   - 从信标位置或采样位置出发，做 `nBurnIn = 1000` 步 MCMC；
   - 在 `radius2D = 10 m` 内转移，接受率由观测似然决定；
   - 输出高似然样本作为初始粒子（`withOrdering = true` 取 top-N）；
   - 这是 blelocpp 相比 Java 版“随机抽样初始化”最关键的增强，直接影响首次定位成功率。

---

## 10. 训练与模型文件

`tools/BasicLocalizer` 提供命令行：

```bash
./BasicLocalizer.exec -m MODEL_FILE.json -t TEST_FILE.log -o OUTPUT.csv
```

- 模型文件是 `GaussianProcessLDPLMultiModel` 的 cereal 序列化结果，包含：
  - `BLEBeacons`（位置、楼层、功率）；
  - 每信标 LDPL 参数；
  - GP 训练输入 `X`、核参数、`invKy`（或稀疏权重）；
  - 每信标 RSSI 标准差、未知信标标准差；
  - 楼层/建筑/参数对象。
- 训练入口为 `GaussianProcessLDPLMultiModelTrainer::train()`，读取 `DataStore` 中的指纹样本，流程同 §4.4。
- 测试日志格式（仅数据字段参与计算）：

```text
yyyy-MM-dd HH:mm:ss.SSSZZZ TAG[pid:tid] DATA_FIELD
Acc,<x>,<y>,<z>,<timestamp>
Motion,<attitude>,<yaw>,<pitch>,<roll>,<timestamp>
Beacon,<id>,<rssi>,<timestamp>
```

---

## 11. 实现层面容易忽略的点

| 点 | 说明 |
| --- | --- |
| 似然只覆盖“已注册且最强”的信标 | `RegisteredBeaconFilter` + `StrongestBeaconFilter(nStrongest = 10)`；未注册信标默认不参与 |
| RSSI 偏置是逐粒子状态 | 观测前执行 `rssi - rssiBias`，模型可自动适配不同手机 |
| σ 不是 GP 后验方差 | 使用训练残差 RMS（逐信标），跨层再乘系数；计算便宜，但不随离训练点距离增大 |
| `tDelay` 依赖状态历史 | 需保证 `State::history_capacity` 足够；`tDelay < 0` 表示不启用 |
| ESS 默认阈值等于粒子数 | 默认“每次都重采样”；自适应需显式调低阈值 |
| `PosteriorResampler` 实际未接入 | `BasicLocalizer` 没有引用 `OrientationPosteriorResampler`，属于可选组件 |
| 楼层更新依赖气压计 | 无 `altimeter` 时 `checkTryFloorUpdate` 恒为 true（每次都做观测相关楼层更新） |
| 撞墙不是硬拒绝 | 先尝试沿墙滑动，失败则原地 + 权重衰减，保留粒子多样性 |
| `ONESHOT` 是默认模式 | 不跟踪、不用 PDR；生产模型需切到 `RANDOM_WALK_ACC_ATT` 或 `WEAK_POSE_RANDOM_WALKER` |

---

## 12. 与 Java 参考实现的差异

| 维度 | BLELocalization（Java） | blelocpp（C++） |
| --- | --- | --- |
| 观测方差 | GP 后验方差（可随位置变化） | 训练残差 RMS（位置无关）+ 跨层放大 |
| 初始化 | 指纹点随机抽样 | Metropolis/MCMC + burn-in |
| 重采样 | 每次系统 / 分层 | ESS 阈值控制 + 网格重采样 |
| 恢复能力 | 无 | 观测混合 + 权重监控（UNSTABLE → UNKNOWN） |
| 运动模型 | 随机游走 / 简化 PDR | PDR + 弱姿态 PDR + 建筑速度系数 + 撞墙滑动 |
| 楼层 | 图像颜色 + 概率上下楼 | 观测相关楼层更新 + 气压计强制更新 + 过渡区混合 |
| 输出 | 粒子均值 | 状态机 + 多帧平滑 + rssiBias 估计 |
| 工程化 | Web API（已计划废弃） | 可序列化模型、CLI 回放、iOS framework |

---

## 13. 参考链接

- 仓库主页：<https://github.com/hulop/blelocpp>
- 核心编排：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/localizer/BasicLocalizer.cpp>
- 粒子滤波：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/impl/StreamParticleFilter.cpp>
- 观测模型：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/model/GaussianProcessLDPLMultiModel.cpp>
- GP：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/model/GaussianProcess.hpp>
- 运动模型：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/model/PoseRandomWalker.cpp>
- 弱姿态运动模型：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/model/WeakPoseRandomWalker.cpp>
- 建筑约束：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/model/SystemModelInBuilding.cpp>
- 重采样：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/filter/GridResampler.cpp>
- 初始化：<https://github.com/hulop/blelocpp/blob/master/ble-cpp/src/impl/StatusInitializerImpl.cpp>
- CLI 工具：<https://github.com/hulop/blelocpp/tree/master/tools/BasicLocalizer>
