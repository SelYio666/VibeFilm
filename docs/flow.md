# Flow · 让下一次会话从上一次的断点继续

Flow 是一份有顺序的本地 JSON 任务单。它可以把画面扫描、逐帧复查、声音扫描、验收与局部替换串在一起。运行记录保存在工程目录中，浏览器只编辑草稿和显示一份快照。流程没有脚本、插件、URL、输出目录或命令行字段。

## 从工作台开始

已有 `vibefilm.json` 时，在工程目录运行 `vibefilm flow --desk`。打开 `result.desk` 对应的本地 HTML，切换到「编辑流程」，调整步骤、半径、输出预算或轨道。导出 `edit.flow.json`，把它放在工程目录，再执行：

```sh
vibefilm flow edit.flow.json
```

查看 `result.plan_id`、`result.cost` 和每一步的参数。只有确认无误并获准执行才使用下方命令，将 `PLAN_ID` 替换为返回的 24 位值。也可用 `vibefilm -p PATH/TO/vibefilm.json flow ...`，流程文件路径相对于当前工作目录，结果中的产物路径相对于工程目录。

```sh
vibefilm flow edit.flow.json --execute PLAN_ID --steps 1 --desk
vibefilm flow edit.flow.json
vibefilm flow edit.flow.json --execute PLAN_ID --desk
```

第一次仅执行一个新步骤并保存检查点。第二次预检、校验此前产物并显示进度。第三次继续剩余步骤，遇到错误、验收不通过或待授权的替换步骤就停下。`--desk` 可省，生成的快照内含有限的画面预览、片名、目标以及相对路径，分享前核查许可。快照不含音轨，不会实时刷新；试听请打开对应步骤的 `sound.html` 或 `packet.html`。`--desk` 最多取 32 张、宽度不超过 800，另受项目帧数和像素限制。缺失预览不表示原视频没有该帧。

## 一份可以手写的流程

```json
{
  "version": 1,
  "name": "检查入场动作",
  "steps": [
    {"id":"scan","op":"audit","limit":6,"report":true},
    {"id":"contact","op":"review","selection":{"frame":19,"radius":3,"step":1}}
  ]
}
```

步骤 ID 唯一，1–48 位，以英文字母或数字开头，余下允许英文、数字、短横线和下划线。共 1–12 步，固定顺序，无分支或任意命令。示例要求存在 #19 帧。生成完整的结构定义用 `vibefilm schema flow`，或参考 [Flow Schema](../schemas/flow.schema.json)。跨字段、实际帧范围、文件、预算和票据仍由引擎验证。

| `op` | 输入 | 行为 |
|---|---|---|
| `audit` | `kind`、`offset`、`limit`、`report`、`compare` | 统计画面候选。`limit` 默认 8、最多 30；`compare` 需报告和对齐参考片。候选不会自动获准修改。 |
| `review` | `selection` | 使用已有[选择器和项目预设](configuration.md)，导出画面与配置允许的音频。 |
| `sound` | `track`，可选 `against`、`start`、`end`、`report` | [声音扫描](sound.md)，帧区间左闭右开。默认不写试听页。 |
| `verify` | `ticket` | 对配置的 `reference` 做整片[画面验收](audit.md)。 |
| `sound_verify` | `ticket`、`against` | 对指定修订轨做窗口内 PCM16 验收。 |
| `packet` | `request` | [审片包对象](delivery.md)，显式选择 A 画面及 0–2 条音轨，导出 ZIP 和独立试听页。 |
| `render` | `ticket`，可选 `shots`、`repair_cache` | 只能放在最后（阶段一）。按镜头增量渲染目标帧并发布哈希绑定的不可变 `render_set`，需本机 `--allow-render` 授权。 |
| `patch` | `ticket`，可选 `audio_track`、`render_set`、`allow_stale_render_set` | 只能放在最后（阶段二或手工 PNG 路线）。合成并验证独立 FFV1 修订片，需本机 `--allow-patch` 独立授权。绑定 `render_set` 时默认严格核验声明依赖未变更，有声片源必须显式指定一条轨道。 |

`ticket` 是返修单 JSON 对象，不是文件名。先在原版报告上人工标记，再导入工作台：项目有 `reference` 时可加画面验收；有 `frame_patches` 时可加局部替换；有两条及以上声音轨时可加声音验收。网页只初筛输入。重新执行前仍要预检。修改草稿不会改变原记录，发布新工单请先确认片源版本与保护区。

## 什么时候能继续

| `status` | 下一步 |
|---|---|
| `planned` | 仅预检。检查用量和任务顺序。 |
| `paused` | 已在步骤边界暂停。复用原流程和计划 ID 继续。 |
| `running` | 可能仍在运行，也可能进程已中断。先检查写入进程，确认中断后才加 `--retry`。 |
| `failed` | 查看 `error.step` 与 `error.message`。排除故障后以相同 ID 加 `--retry`。 |
| `awaiting_render_approval` | 到达阶段一增量渲染，须由有权限的本机用户使用 `--allow-render` 确认。 |
| `awaiting_approval` | 到达局部替换，须由有权限的本机用户使用 `--allow-patch` 独立确认。 |
| `rejected` | 验收未通过，不执行后续步骤；查看回执，修订输入后重新预检。 |
| `completed` | 任务执行完毕。`passed: null` 代表没有验收结论，不代表质量合格。 |

CLI 的 `ok` 和返回码描述命令是否成功返回结果。自动化必须检查 `result.status`，有验收步骤时还应要求 `result.passed === true`。`passed: false` 表示验收拒绝；扫描候选和试听结论不是验收步骤。失败或暂停时即使早期检查已过，也不会标记整个计划通过。

- `plan_id` 绑定引擎、PyAV 和 Pillow 版本、项目配置、片源、时间线、字幕、流程、预检记录与本次相关输入。使用同名、同参数已完成的流程会读回结果，不重复执行。想保留原记录另开一次，可换一个流程名称。计划 ID 用来防止输入漂移，**不代表授权**。
- 聚合默认上限为 `max_images: 96`、`max_pixels: 96000000`、`max_audio_bytes: 32000000`。统计审片、报告和审片包的预览图、像素与未压缩 PCM 字节，以及修订片所选 PCM 字节，不含工作台、完整视频编码、磁盘容器开销或解码时间。即使只预检也可能建立索引、读取分轨、检查 PNG 或解码媒体。
- 进度在 `.vibefilm/flows/<plan_id>/state.json`，每步有 `step-NN.json` 回执。完成的步骤与产物做校验，变动或缺失时拒绝静默复用。单计划有本机写锁；同一工程仍建议只有一个写入者。断点在步骤之间，不是编码器内部。中途强杀可能留下未登记的临时文件，确认没有写入进程后再由人检查。保留原始资料和运行目录，勿手改状态文件。

## 接收外部渲染器的局部画面

先用 `repair-plan` 核对范围，在已有工程中只重画获准部分。项目设置 `"frame_patches":"patches"`，将每个目标对应的一张同尺寸 RGB PNG 放在该目录。按**成片零基帧号**命名，例如 `patches/00000019.png`。目录必须是工程内真实子目录，不能是链接或 `.vibefilm`。单帧不超过 32 MB。工具不调用任意脚本，不猜缺失帧，不自动生成画面。

默认只接收无音轨输入。0.6 起可在末步设置 `audio_track` 选择一条已配置的完整轨道，见[保声限制及验收](delivery.md)。两种模式都要求无旋转、方形像素、初始 PTS 为零、恒定帧率中间片，例如 24、25、29.97、30 或 50 fps。输入为 2–10000 帧，总像素至多 10 亿；目标 PNG 总量还受工程 `max_frames` 和 `max_pixels` 限制。原混音或带声成片请另行保留。**只重画目标帧，但会完整解码、编码和验证整条视频**。保护区比对完整 RGB24 与时间戳，不保证压缩码流、色彩元数据、字幕或未选择的音轨。

先检查 `awaiting_approval`、计划 ID、目标、保护范围、PNG 内容和存储空间。仅在明确获准后使用：

```sh
vibefilm flow edit.flow.json --execute PLAN_ID --allow-patch --desk
```

引擎先写临时 FFV1 修订片（帧时长为整毫秒时用 Matroska `.mkv`；24、29.97、30 fps 等用 MP4 `.mp4`，以保留精确时基；键名仍为 `revision.mkv`），验收通过才保留独立修订片，路径在最后一步 `artifacts["revision.mkv"]`。不写回 A，不改工程的 `reference`。样例 `python examples/flow_demo.py demo/flow` 自带已知测试答案，只给原创样例生成授权帧，不用于代替真实项目的确认。

## 嵌入 Agent

`film_flow_plan(job=流程对象)` 同时负责预检和恢复进度。获准后 `film_flow_run(job=原对象, plan_id=返回值, steps=1, retry=false)`；MCP 默认只做一个新步骤，不接收路径、`--desk`、`allow_render` 或 `allow_patch`。`render` 停在 `awaiting_render_approval`，`patch` 停在 `awaiting_approval`；单条 Flow 不能同时包含 `render` 和 `patch`，保证两阶段独立预检与双授权隔离。Python 使用 `Workflow(project, renderers=...).flow(job)` 及 `.flow(job, plan_id, steps=1)`；本机受信任调用方可分别明确传 `allow_render=True` 或 `allow_patch=True`。每次调用重新读取磁盘项目。仅用于可信的本地工程与缓存，校验和不是来源签名。
