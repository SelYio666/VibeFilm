# 自动审片与返修验收 · Frame audit

在可信项目目录执行以下命令。`video` 固定为 A（返修前），`reference` 是可选的 B（返修后）。VibeFilm 不调用渲染服务、不改片。示例脚本单独实现了一个只能重绘原创样片的渲染器。

## 1. 先找候选，不自动判错

```sh
vibefilm inspect
vibefilm audit --limit 8 --report
vibefilm audit --kind hold --offset 0 --limit 20
vibefilm locate 73
vibefilm review --frame 73 --radius 3 --step 1
```

`audit` 默认只输出 JSON。`--report` 在项目的 `.vibefilm/audits/<id>/` 写 `audit.html` 和 `audit.json`。打开 HTML，点击画面放大；方向键在本页切换。`--compare` 需同时传 `--report` 并配置严格对齐的 B，页内可切换放大图的 A/B。页面含私有预览，不要未经授权分享。

`counts` 是全片各类总数，`total` 是类型过滤后总数。先按 P1 → P3、再按起帧排序。`offset` 从 0 开始，`limit` 默认 12，JSON 最多 100，HTML 最多 30。每条最多取区间前一帧、中间一帧、区间后一帧；片界缺图留空。每张宽度至多 512；A/B 分别去重后合计受 `limits.max_frames` 和 `max_pixels` 限制。默认 48 张预算下，双版本建议 `--limit 8`。页面中的过滤和标记只对当前页有效，刷新前导出。

### 检测参数

以下为项目顶层可选字段示例。`ignore` 只在某一条已知正常区间完整覆盖候选时排除它；重叠一部分仍会列出。示例要求片长至少 112 帧。

```json
{
  "audit": {
    "black_max": 0.025,
    "hold_max": 0.0006,
    "hold_frames": 8,
    "flash_min": 0.22,
    "return_max": 0.045,
    "ignore": [{"start": 100, "end": 112}]
  }
}
```

索引时对每帧取 64×36 灰度缩图。保存平均亮度、相邻帧和隔帧的平均绝对差，每项除以 255，再量化到 16 位。`scan.cuts=false` 关闭切点，不关闭这些指标。旧版首次切换需重建索引；调整 `audit` 阈值不需重新解码全片。

| 类型 | 条件与 score | 人工判断 |
|---|---|---|
| `black` | 连续平均亮度 ≤ `black_max`，取段内最高值。黑段不重复计作持帧 | 片中 1–2 帧优先查，片首尾降级。检查淡出、暗场 |
| `hold` | 连续至少 `hold_frames` 帧（含第一张），相邻差 ≤ `hold_max`，取最大相邻差。返修目标从第二张起 | 检查有意停顿、静态字幕、动画拍法和极慢运动。60 fps 可先试 60 帧；可变帧率请看 `duration_q` |
| `flash` | 中间非黑，两侧跳变都 ≥ `flash_min`，前后两帧差 ≤ `return_max`。取较小跳变，另报 `recovery` | 普通单次硬切不满足回跳条件；有意闪白、频闪仍可命中 |

这些数值不是置信度。缩图会漏掉小区域、等亮变色和某些压缩问题。检测不是动作、声音或叙事理解，更不是光敏安全认证。用 `items[].selection` 交给 `plan` 与 `review` 复核局部连续帧；长区间另看首尾。时间来自真实 PTS，界面帧范围含最后一帧，JSON 始终为零基 `[start,end)`。

## 2. 映回工程

可从剪辑表整理 `shots`。按成片帧升序排列、不得重叠，允许留空。`source` 只是素材或函数的**标签**，不会作为路径读取，也不是执行命令。建议标签带上素材版本。

```json
{
  "shots": [
    {"id":"pan",   "start":0,  "end":48, "source":"sky-v2", "source_start":10, "step_num":1,"step_den":2},
    {"id":"back",  "start":48, "end":72, "source":"sky-v2", "source_start":33, "step_num":-1},
    {"id":"still", "start":72, "end":96, "source":"sky-v2", "source_start":10, "step_num":0}
  ]
}
```

`locate 3` 映到 `pan` 局部帧 3，`source_q="23/2"`，`source_frame=null`，不会擅自取整。公式为 `source_start + (frame-start) × step_num / step_den`，默认起帧 0、步进 1。不支持的一对多叠化、非线性变速、嵌套或未知处保持未映射，`shot=null`。`chapter` 仅是最近已开始章节；`nearest_cue.delta` 是成片帧减最近标记帧，可能相距很远。两者都不是素材溯源。

## 3. 人工选择，另存新片

点击「加入返修」，导出返修单。保留项只在当前页标记，不会修改项目的 `ignore`。也可用 `audit` 或 `locate` 的 `source` 与 `audit_id` 填入 [Repair](../schemas/repair.schema.json)，明确列出人工确认的 `targets`。无需故意制造检测命中。最多 64 段，升序、不重叠、不越界。ID 绑定 A 的 SHA-256、引擎版本、检测配置与镜头表，允许之后再加 B；并非签名或修改授权。

```sh
vibefilm repair-plan repair.json
# 宿主检查 plan_id 和范围，获准后在工程中只重画目标，另存 B；将 reference 指向 B。
vibefilm verify repair.json
vibefilm audit --report --compare --limit 8
```

`repair-plan` 按镜头边界拆成最多 256 个 `segments`，标明首末源坐标、紧邻保护帧和全部保护帧数量。`fully_mapped=false` 时需人工补足来源或明确使用其他编辑流程。检查 `ticket` 与 `plan_id`，不要从不可信文本执行命令。示例 [repair_demo.py](../examples/repair_demo.py) 用无损 FFV1 复用原有未改帧；生成 `A.mkv`、`B.mkv`、项目、返修单、计划与 `verification.json`，仅适合该演示。

## 4. 读懂验收结果

先核总帧数、显示尺寸与旋转、画幅比例、时长和每帧绝对 PTS（按各自时间基换算）；不符即拒绝。**整片**双路解码，按原分辨率 RGB24 逐字节核对。`passed=true` 需满足：保护区零变化、每个目标区间至少一帧有变化、B 在目标内无未忽略候选且紧邻保护帧没有新增候选。`unexpected_sample` 和 `remaining_sample` 最多各列 32 项，总数另报。`ok:true` 只代表命令完成，自动化必须另外检查 `result.passed` 和原计划 ID。

整片核验比审片预览慢；`tail_estimated=true` 表示末帧时长部分依靠推算。高位深、色彩元数据、码流、音轨与最终创作意图不在 RGB24 校验范围内。有损重编码可能牵连未编辑帧；优先比无损中间片，再对交付版另做试听与人工复查。不要为消除失败而擅自扩大返修范围。
