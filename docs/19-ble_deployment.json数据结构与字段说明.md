# `result/ble_deployment.json` 数据结构与字段说明

> 文档版本：1.5 ｜ 对应数据版本：`schemaVersion 1.0`，**24 信标**（2026-11-29 调整：删除 `BK-01-003`，新增 `BK-Q-F1-029/030`；仅 F1、仅墙面；前序为 2026-11-17 的 27 枚规划）
> 生成方式：`gen_beacon_plan.py --mode route --wall-only` → `gen_trilateration_plan_routes.py` → `refine_beacon_placement.py --route-mask 6.0 --wall-only` → 交互页部署模式人工删减导出 → 冗余评估删减为 27 枚 → `inject_adjacent_rooms.py` 补齐房间语义 → 2026-11-29 人工调整为 24 枚。
> 校订记录：2026-09-21 按 `result/ble_deployment.json` 实测逐字段复核；2026-10-27 修正 `minor`"万位对应 major"的错误不变量；2026-11-01 新增 **§8 部署时写入 `installHeightM` 的操作指引**；2026-11-03 部署调整为全部信标贴墙、统一安装高度 **2.5 m**，解算升级为 **(x,y,z) 三维联合解算**；2026-11-17 按上传图纸红线重做单条测试路线（音乐教室→资源教室前西侧走廊尽头，80.54m），删除原两条路线，生成 **71 枚全墙面**精化方案；随后人工删减 26 枚至 45 枚；再按 -12 dBm（3 档）覆盖与几何冗余评估删减 18 枚，台账 **27 枚全墙面**（F1 27 / F2 0）；地图包 `2026-11-17.4` 已随后端重启生效（served=latest）；**2026-11-29 调整为 24 枚（F1 24 / F2 0），地图包 `2026-11-29.2` 为当前生效版本**。

## 1. 文件定位

`ble_deployment.json` 是**信标部署方案（位置规划）**，描述每枚 iBeacon 的部署位置与属性。**它不直接内嵌地图几何**（墙体/房间多边形在 `school_building_01_map_v9.geojson`），与地图的关联靠 **ID 引用 + 描述字段**：

> **当前状态（2026-11-29）：全部 24 枚信标均未上墙。**
> 本文件为**按测试路线生成、再经人工与冗余评估删减确认的部署点位规划**（精化 71 枚 → 人工 45 枚 → 冗余评估 27 枚 → 2026-11-29 调整为 24 枚），
> 属"规划态"而非"竣工台账"：`installDate` 全为空。
> 后续按这些点位**现场实际部署**，并逐枚配置参数（`major`/`minor` 照抄本文件，见 `docs/08` §3 第 3 步）。
> 现行 24 枚为 **Minew E5**，参数由 `beacon-provisioner` Windows 桌面程序从服务端台账读取后直接写入信标（见 `docs/27`）。
> 设备名短码（≤7 字符 `F{floor}-{minor后三位}`）与标签二维码（内容 = `beaconId`）在**发布阶段生成**，不回写本文件。
> 配置完成后应回填 `installDate` 与实测 `rssiAt1m`（仅用于后端参数标定，**不写入设备**），届时本文件才转为"竣工态"。

- 通过 `sourceNodeId` 关联到 geojson 的拓扑节点（`topology.nodes` 中的 TR/TD/TI 等）。
- 通过 `adjacentRooms` 关联到 geojson 的房间要素。
- 通过 `coordinates` 与 geojson 共用同一坐标系（米，原点在地图左下角，Y 向上为正）。

### 坐标系约定
- `coordinates: [x, y]`，单位**米**，与 `school_building_01_map_v9.geojson` 同源。
- `floor: 1 | 2` 为物理楼层，不进入坐标值，仅作分层标识。
- 标定常量（`parse_cad_pdf.py`）：`SCALE=0.0529 m/pt`、原点 `(2019.1, 1154.8) pt`、Y 翻转。

## 2. 顶层结构

| 字段 | 类型 | 含义 |
|---|---|---|
| `schemaVersion` | string | 数据格式版本，当前 `"1.0"` |
| `generatedBy` | string | 生成工具标识，当前 `"pathai-manual-deploy"`（2026-11-29 人工调整）；历史曾为 `"pathai-redundancy-prune"`（45 枚 → 27 枚冗余删减） |
| `generatedAt` | string | 生成时间戳（ISO 8601，UTC） |
| `beacons` | array\<Beacon\> | 信标对象数组（当前 24 枚） |
| `summary` | object | 统计汇总，见 §4 |

## 3. 单信标字段（Beacon 对象）

> 出现率：`27/27` 为全部信标均含该**键**；标注 `n/27` 的为仅部分信标含该键。注意：`sourceNodeId` 有 **7 枚为空**（质量补点/墙装漂移点无节点挂靠），消费方须容错。

### 3.1 标识与协议字段

| 字段 | 类型 | 必填 | 含义 / 取值 |
|---|---|---|---|
| `beaconId` | string | ✅ | 信标唯一编号。当前两种形态：`BK-01-xxx`（路线基础/方向/走廊填充，17 枚）、`BK-Q-F1-xxx`（放置质量补点，10 枚） |
| `uuid` | string | ✅ | iBeacon UUID，全楼统一 `B9407F30-F5F8-466E-AFF9-25556B57FE6D` |
| `major` | number | ✅ | iBeacon major：当前 **`major=1`（27/27，全 F1）**，满足 `major == floor`。仍以 `floor` 为楼层唯一权威（详见 `docs/18` TODO-9） |
| `minor` | number | ✅ | iBeacon minor（信标序号），当前区间 **10102~10172**（人工删减后留多处空号）。判楼层一律用 `floor`（详见 `docs/18` TODO-9） |
| `coordinates` | array\<number,2\> | ✅ | 平面坐标 `[x, y]`（米，同源 geojson 坐标系） |

### 3.2 部署位置与安装参数

| 字段 | 类型 | 必填 | 含义 / 取值 |
|---|---|---|---|
| `floor` | number | ✅ | 物理楼层：当前 `1`（24 枚）/ `2`（0 枚，测试路线不经过 F2） |
| `locationDesc` | string | ✅ | 位置人类可读描述，如 `1F 电梯口（II-01#EL）· 门套或呼梯板旁` |
| `mountType` | string | ✅ | 安装方式：**`wall`（壁装，27/27）**；本轮硬约束为仅墙面部署，不产生 `door_frame` / `column` / `ceiling_pendant` |
| `installHeight` | number | ✅ | 安装高度（米），统一 `2.5`。**所在楼层地面 → 信标壳体中心**的垂直距离；它是发布包 `installHeightM` 的唯一来源，作为信标 z 坐标参与三维解算（spec 0.3.3）。变更与写入操作见 **§8** |
| `txPower` | number | ✅ | 发射功率（dBm），**统一 `-12`（E5 3 档，覆盖半径约 15 m）**。注意：它**只描述广播档位，不参与测距**；距离解算使用 `RSSI@1m`（measured power，占位 -71 dBm，待现场标定） |
| `broadcastInterval` | number | ✅ | 广播间隔（ms），统一 `300` |
| `batteryModel` | string | ✅ | 电池型号，统一 `CR2477` |
| `expectedLifespan` | number | ✅ | 预期寿命（年），统一 `5` |
| `installDate` | string | 0/27 | 现场安装日期 `YYYY-MM-DD`；规划态全为空，安装后回填 |
| `direction` | string | 4/27 | 朝向描述（带方向性布点用），如 `东` |

### 3.3 语义与来源（L2 定位层布点角色）

> 这些字段表达的是**定位层（L1–L5 模型中的 L2）的布点角色**，不是 L5 应用语音语义。

| 字段 | 类型 | 必填 | 含义 / 取值 |
|---|---|---|---|
| `semanticTag` | string | ✅ | L2 布点大类：`trilateration_route_base`（路线基线，17）/ `placement_quality_fill`（放置质量补点，10） |
| `subType` | string | ✅ | 细分类型：`base`(13) / `dir`(4) / `fill`(0) / `quality_fill`(10) |
| `sourceNodeId` | string | 27/27（**其中 7 枚为 null**） | 挂靠的地图拓扑节点 ID（geojson `topology.nodes`），如 `F1-TI-0028`、`F1-TD-0020`。**null 表示无节点挂靠**（`BK-Q-*`、墙装漂移点与走廊填充点），消费方须容错 |
| `sourceNodeType` | string | 27/27 | 来源节点类型：`intersection`(16) / `doorway`(4) / `placement_quality`(6) / `manual_adjusted`(1) |
| `adjacentRooms` | array\<string\> | 27/27 | 相邻房间 ID 列表（R6 校验要求门口/交叉口信标必填）；本版已由 `inject_adjacent_rooms.py` 补齐 |
| `riskLevel` | number\|string | ✅ | 定位风险等级：`0.5`(17) / `low`(10)（数值越大风险越高） |

### 3.4 审计回溯字段（可选，微调/复核用）

| 字段 | 类型 | 必填 | 含义 |
|---|---|---|---|
| `originalPlannedCoordinates` | array\<number,2\> | 15/27 | 人工微调前的规划坐标（回溯用） |
| `originalSourceNodeId` | string | 11/27 | 微调前挂靠节点 ID |
| `originalSourceNodeType` | string | 11/27 | 微调前节点类型 |
| `originalLocationDesc` | string | 8/27 | 微调前位置描述 |

## 4. `summary` 统计汇总

```json
{
  "total": 24,
  "byFloor":   { "1": 24 },
  "bySemantic":{ "trilateration_route_base": 14,
                 "placement_quality_fill": 10 },
  "byMount":   { "wall": 24 }
}
```

> ⚠️ `summary.total` 必须与 `beacons.length` 一致。当前为 **24**（2026-11-29 台账：删 `BK-01-003`、增 `BK-Q-F1-029/030`）；§3 各字段的 27 分项统计为 11-17 版历史口径，未随台账同步。历史上曾出现扩容后 summary 未同步的数据质量缺陷，已通过回滚修正。

## 5. 与地图的关联方式（消费方须知）

1. **拓扑节点关联**：`sourceNodeId` 应能在 `school_building_01_map_v9.geojson` 的 `topology.nodes` 中找到对应 `id`；导航引擎据此把信标挂到房间中心(TR)/门(TD)/走廊交汇(TI)节点上。
2. **房间关联**：`adjacentRooms` 中的房间 ID 应能在 geojson 的房间要素中找到；用于"进入缓冲带→播报经过房间"等 L5 交互。
3. **坐标对齐**：`coordinates` 与 geojson 共用同一米制坐标系，可直接叠加渲染，无需额外变换。
4. **iBeacon 广播**：定位端（`fingerprint-collector` 小程序、`validate_beacon_deployment.py`）按 `uuid`+`major`+`minor` 扫描匹配，再据 `coordinates`/`floor` 做三点/指纹定位。

## 6. 版本与变更说明

| 版本 | commit | 信标数 | 说明 |
|---|---|---|---|
| 密度修复前基线 | `88c3549` | 61 | 人工部署 + adjacentRooms 注入（R6） |
| P0 密度修复 | `44c2658` | 98 | F1 按 5m 有效范围补点实现全覆盖、降 GDOP 退化 |
| **历史：2026-09-21 回滚** | `fix-rollback-ble-61` @ `533a006` | **61** | 按用户要求撤销 P0 补点，恢复 `88c3549` 状态 |
| **2026-11-17 路线重建** | 工作区（未提交） | **71** | 按红线单路线（音乐教室→资源教室前西侧走廊尽头）重建；仅墙面；F2 无路线不部署 |
| **2026-11-17 人工删减** | 工作区（未提交） | **45** | 在 71 枚精化方案上人工删减 26 枚；仍全墙面；源地图包 2026-11-17.2，管理后台发布为 2026-11-17.3 |
| **2026-11-17 冗余删减** | 工作区（未提交） | **27** | 按 -12 dBm（3 档）覆盖与几何冗余评估删减 18 枚（质量不劣化：tri_degen 18.41%→16.97%，GDOP max 5.77→2.98）；补齐 adjacentRooms；地图包 `2026-11-17.4` 已重启生效（served=latest） |
| **2026-11-28 实测修正** | 工作区（未提交） | **23** | 按现场实测墙面距离修正两枚坐标（BK-01-024 距 F1-W-0916 1.559 m → x `-47.510→-48.538`；BK-01-010 距 F1-W-1209 21.98 m → x `-63.440→-63.984`）；仅改 `coordinates`，地图包 `2026-11-28.2` 已重启生效（served=latest）。BK-01-024 修正后最近墙面 0.848 m，待现场复核挂载面 |
| **当前生效：2026-11-29 台账调整** | 工作区（未提交） | **24** | 删除 `BK-01-003`（minor 10103）；新增 `BK-Q-F1-029`（F1-W-0776，参考墙 F1-W-0224 右 21.231 m → `(-61.797, -19.377)`）与 `BK-Q-F1-030`（F1-W-0924，右 16.590 m → `(-58.997, -14.736)`）；地图包 `2026-11-29.2` 已重启生效（served=latest），校验 ERROR=0 / WARN=10 |

> 后续若重新启用 P0 密度方案，应同步更新 `summary` 与 `beacons`，并跑 `validate_beacon_deployment.py` 回归。

## 7. 相关工具与文档

- 生成/编辑：`src/rendering/render_interactive.py`（部署模式拖拽/点选 → 导出 `ble_deployment.json`）
- 校验：`src/tools/validate_beacon_deployment.py`（含 R6：门口/交叉口信标须有 `adjacentRooms`）
- 坐标修正：`src/tools/fix_beacon_coords.py`、`src/tools/improve_p0_coverage.py`
- 语义审计：`docs/17-信标部署语义审计报告.md`
- 字段增补背景：`docs/18-蓝牙信标语义优化TODO.md`（R6 要求注入 `adjacentRooms`）
- 指纹采集消费方：`fingerprint-collector/`（把信标作为分区采集的参考锚点候选）

## 8. 部署时写入 `installHeightM` 的操作指引

> 适用：spec 0.3.1 引入的斜距模型，0.3.3 起改为 **(x,y,z) 三维联合解算**（`location-0.3`）。所有命令均在**仓库根目录**执行。

### 8.1 口径（先读，避免改错层）

- **统一安装高度**：一栋楼只用一个值（当前 `2.5` m），不允许"部分信标用另一个值"当作常态。
- **测量定义**：所在**楼层地面** → 信标**壳体中心**的垂直距离；卷尺读数保留到 `0.1 m`，取值 `> 0`。
- **只有发布包里的 `installHeightM` 参与解算**；台账 `result/ble_deployment.json` 的 `installHeight` 是它的唯一来源。
- **信标 z = `installHeightM`**：解算时每枚信标作为三维锚点 `(x_i, y_i, installHeightM)`，手机 `(x, y, z)` 三个分量同时求解，距离按三维斜距建模。
- 手机高度 **1.2 m** 是代码常量（后端 `location_solver.py::PHONE_HEIGHT_M`、客户端 `config/env.ts::PHONE_HEIGHT_M`），自 spec 0.3.3 起作为 **z 的先验中心**（σ 0.5 m，同层信标共面使 z 无法仅靠测距确定），而不是固定值；它**不**随信标高度调整。z 不对外输出，API 只返回平面 x/y。
- 缺失或 `≤ 0` 的 `installHeightM` 属部署数据错误：该信标被解算忽略（计入 `ignoredBeaconIds`）；若因此有效信标 < 3，定位判 `lost`、导航暂停并播报原因与措施（不会回退 2D）。
- 管理后台（admin-web）的信标编辑**只能改 `locationDesc`**，`installHeightM` 在后台为只读展示，因此必须走下面 §8.4 的两条发布路径之一。

### 8.2 数据流

```
result/ble_deployment.json  ──installHeight──▶  backend/scripts/convert_map_v9.py::convert_beacons()
        （人工台账，唯一源头）                    （第 165 行：float(b["installHeight"])）
                                                        │
                                                        ▼
                   backend/maps_data/school-building-01/<mapVersion>.json  ──installHeightM──▶  后端解算
```

发布包**不可变**：任何内容变化都必须生成新的 `日期.序号` 版本，禁止原地重写。

### 8.3 步骤 1：现场实测与回填

1. 用放样卡定位每枚信标的地面投影点：`python src/tools/gen_beacon_install_cards.py`
   （产物 `result/beacon_install_cards.html`、`result/beacon_install_survey.csv`，`height_m` 列已预填设计值）。
2. 在回填表对应行记录**实测**高度。
3. 任一枚实测偏离设计值 → **先修正物理安装**再改数据；不得"以数据迁就误装"。

### 8.4 步骤 2：改台账

只改 `installHeight`，不要混入其它字段。逐枚手改或批量改：

```powershell
python -c "import json,pathlib; p=pathlib.Path('result/ble_deployment.json'); d=json.loads(p.read_text(encoding='utf-8')); H=2.5; [b.update({'installHeight': H}) for b in d['beacons']]; p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8'); print('updated', len(d['beacons']), 'beacons ->', H)"
```

> 该命令会按 `indent=2` 重写整个文件。若原文件排版不同，优先逐枚手改；批量改后必须用 `git diff` 确认无其它语义变化。

改完先看差异，确认只有 `installHeight` 变动：

```powershell
git diff --stat result/ble_deployment.json
git diff result/ble_deployment.json
```

> 若批量改后整文件被重排（缩进/键序变化），以 `git diff -w` 复核语义，必要时改回原排版后再提交，避免 diff 噪音掩盖真实改动。

### 8.5 步骤 3：校验台账

```powershell
python src/tools/validate_beacon_deployment.py
```

该脚本规则为 R1/R4/R5/R6/R7，**不检查高度**，因此再单独确认"齐全且统一"：

```powershell
python -c "import json; bs=json.load(open('result/ble_deployment.json',encoding='utf-8'))['beacons']; print('beacons',len(bs)); print('heights',{b.get('installHeight') for b in bs}); print('missing',[b['beaconId'] for b in bs if not isinstance(b.get('installHeight'),(int,float)) or b['installHeight']<=0])"
```

期望输出：`heights` 只有一个值、`missing` 为空列表。

### 8.6 步骤 4：发布新地图版本（二选一）

**新版本号** = 新日期 + 递增序号（示例 `2026-11-04.1`）。先确认当前 latest：

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/sites/school-building-01/map?version=latest" |
  Select-Object mapVersion, dataSha256
```

**路径 A：全量重建（仅当当前 latest 没有管理后台编辑）**

```powershell
python backend/scripts/convert_map_v9.py --verify-only --version 2026-11-04.1   # 只校验
python backend/scripts/convert_map_v9.py --version 2026-11-04.1                # 写文件
```

⚠️ `convert_map_v9.py` 以 **v9 GeoJSON 源**为基准全量重建，会**静默回滚**管理后台对 `places`（地名/别名等）的编辑
（参见 `docs/问题与踩坑日志.md` 2026-10-27「重跑 convert_map_v9 会静默丢弃管理后台的地图编辑」）。
若不确定，改用路径 B。

**路径 B：最小补丁（推荐；以 current latest 为基线只改高度）**

```powershell
@'
import json, pathlib
from datetime import datetime, timezone

site = "school-building-01"
base = pathlib.Path("backend/maps_data") / site / "2026-11-03.1.json"   # ← 改成当前 latest
new_version = "2026-11-04.1"
H = 2.5                                                                  # ← 统一安装高度（米）

d = json.loads(base.read_text(encoding="utf-8"))
for b in d["beacons"]:
    b["installHeightM"] = H
d["mapVersion"] = new_version
d["publishedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

out = base.with_name(new_version + ".json")
assert not out.exists(), "版本号已存在：禁止覆盖已发布版本"
out.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
print("written", out, len(d["beacons"]), "beacons, installHeightM =", H)
'@ | python -
```

直接覆盖 PowerShell 中的 `python -` 管道即可执行，不需要落临时脚本文件。

发布产物的高度自检（必须全部有值且值统一）：

```powershell
python -c "import json; d=json.load(open('backend/maps_data/school-building-01/2026-11-04.1.json',encoding='utf-8')); bs=d['beacons']; print(d['mapVersion'], len(bs), {b.get('installHeightM') for b in bs}); print('missing',[b['beaconId'] for b in bs if b.get('installHeightM') is None])"
```

### 8.7 步骤 5：让新版本生效并验证

1. **重启后端**（手工新增的包不会被加载，`MapRepository` 只在启动或后台 publish/rollback 时刷新）：

   ```powershell
   backend/.local/start-local.ps1
   ```

2. 核对 latest 已切换（**不能只看磁盘文件名**）：

   ```powershell
   Invoke-RestMethod "http://127.0.0.1:8000/api/v1/sites/school-building-01/map?version=latest" |
     Select-Object mapVersion, dataSha256
   ```

3. 客户端需**冷启动 / 重新进入小程序**才会切到新版本。
4. 真机定位验证：导航中 `quality` 应为 `reliable/degraded`。若进入 `recovering`，先确认是否有信标缺 `installHeightM`
   导致有效信标不足 3 枚（`ignoredBeaconIds` 会列出被忽略的信标）。

### 8.8 步骤 6：同步衍生产物

安装高度会出现在现场文档上，发布后必须重新生成，否则卡片仍印旧值：

```powershell
python src/tools/gen_beacon_install_cards.py     # 卡片/回填表的 height_m 取自发布包 installHeightM
python src/tools/gen_beacon_labels.py            # 标签页（含 beaconId 二维码）
```

并按 `docs/25-第二阶段真机联调检查清单.md` §2.1 抽查"现场实际安装高度与地图包一致"。

### 8.9 常见问题对照

| 现象 | 原因 | 处理 |
|---|---|---|
| `map?version=latest` 仍是旧版本 | 手工放包后未重启后端 | 重启 `backend/.local/start-local.ps1` |
| 客户端 416 / sha256 不符 | 同名重写了已发布版本 | 退回旧文件，改为生成新版本号 |
| 地名、别名莫名退回旧值 | 走了路径 A 全量重建，覆盖后台编辑 | 用 `git diff` 逐键比对非信标层，改走路径 B |
| 某枚信标不参与定位 | `installHeightM` 缺失或 ≤0 | 补台账 `installHeight` 并重新发布 |
| 有效信标 < 3、导航停在恢复态 | 高度缺失或同层信标不足 | 按提示原地稍候/移至覆盖区；持续发生则检查部署与包数据 |
| 新增信标高度不是 2.5 | `render_interactive.py` 的部署默认值 | 导出后手改台账，或检查 `src/rendering/render_interactive.py` L1211 默认值（现行 `2.5`） |
| 定位整体偏移、质量降级 | 台账高度与物理安装不符（个别信标实际不同） | 统一物理安装后重测重发；不得只改数据掩饰 |
