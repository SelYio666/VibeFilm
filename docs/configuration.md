# 配置与协议 · v1

音轨、局部框选、热图和批注证据见 [Studio](studio.md)。[自动审片与返修验收](audit.md)说明检测阈值、镜头映射、返修单与全片核对。[时间线与声音](sound.md)说明 `timeline`、`sound`、试听和音频验收。项目与纯文本批注沿用 `version: 1`；新选项按需启用。旧引擎会拒绝新增字段。

## 一个可改的项目

`vibefilm.json` 是 UTF-8 JSON。必填 `version` 与 `video`，其余按需开启。下面假定两个视频和字幕都在本地；没有的文件应删除对应字段和依赖它的 profile。

```json
{
  "version": 1,
  "title": "试剪 02",
  "video": "render/a.mp4",
  "reference": "render/b.mp4",
  "subtitles": "lines.srt",
  "allow_preview": false,
  "cues": [{"id": "touch", "frame": 24}, {"id": "line-01", "time": "00:02.125", "title": "转身"}],
  "defaults": {"radius": 4, "step": 1, "width": 800, "language": "zh"},
  "profiles": {
    "overview": {"radius": 60, "step": 12, "width": 480},
    "detail": {"radius": 2, "format": "png", "width": 1920},
    "sync": {"compare": "time", "offset_ms": 42},
    "pair": {"compare": "frame", "columns": 3},
    "data": {"viewer": false, "sheet": false}
  },
  "scan": {"cuts": true, "threshold": 0.2, "min_gap": 10, "hash_on_read": false},
  "limits": {"max_frames": 48, "max_pixels": 64000000, "max_index_frames": 300000}
}
```

路径基于配置文件所在目录，分隔符 `/`。只接受项目内本地 MP4/M4V/MOV/MKV/WebM；实际可解码性取决于 PyAV 所带编解码器。取第一条非封面视频流，支持恒定几何、正交旋转和常规显示宽高比。无有效显示时间戳、时间戳不严格递增、分辨率中途改变或容器帧数与解码不符时拒绝猜测。请先另存可解码副本，保留原母版。

`validate` 只校验配置结构；`inspect` 才读素材、SRT、时间线和手工点。配置和批注 JSON 各限 4 MB。配置字段未知时拒绝。结构见 [schemas](../schemas/)，跨字段互斥、文件状态、预算等以引擎为准。CLI `schema project|selection|notes|batch|repair|soundticket|flow|packet|packetnotes|renderrequest|rendermanifest` 在 `result` 中返回结构。

## 怎么选帧

`plan` 与 `review` 接受相同 selection：

| 选择器（只能选一行） | 含义 |
|---|---|
| `{"frame":24}` | 从 0 开始的显示顺序帧号，不是压缩包顺序 |
| `{"time":"06:06.125"}` | 从首幅视频画面算起的相对时刻，字符串秒数、MM:SS 或 HH:MM:SS，可带 1–9 位小数，不支持 SMPTE 帧字段和 drop-frame |
| `{"cue":"line-01"}` | 手工点或 `srt-1` 等字幕起点；先查 `markers cues --query 转身` |
| `{"chapter":0}` / `{"cut":0}` | 第一个容器章节 / 第一个候选切点，两者不是同一概念 |
| `{"start":12,"end":36,"step":2}` | 左闭右开；焦点为 12，最后一张 34。不得另传 radius |

点选可指定 `profile`、`radius`、`step`；范围可指定 `profile`、`step`。覆盖顺序：内置默认 → 项目 defaults → 一个命名 profile → 本次 radius/step。中心两边按照 step 的整数倍取到 radius，始终含中心；触及片边只截断，不补造帧。`radius:0` 只取一张。`chunks --size 24 --overlap 2` 输出 `[0,24)`、`[22,46)` …，最后一组到片尾为止；只给分组方案，不导出图片，回传 `items[].selection` 即可取帧。`--offset` 是第几组或第几条结果，`--limit` 每页 1–100，二者默认 0 和 30。

字幕为 UTF-8 SRT，允许 BOM、序号、多行和逗号/点毫秒；仅解析标准时间行，空行分隔。最多 4 MB / 5000 条；按文件块顺序分配 `srt-1` 起的 ID，不用原序号。每条仅索引前 120 字符；`query` 为 ID 或标题的大小写不敏感子串，不是语义搜索。超出片尾的字幕返回 `frame:null`；调整过字幕顺序请重新取点。不要把长期镜头 ID 绑定到自动序号。

## 可调项与默认值

| 组 | 约束及单位 |
|---|---|
| 选帧 | `radius=3`（0–150 帧），`step=1`（1–100000 帧）。`init` 写入半径 4 的起步模板 |
| 图像 | `width=800`（120–3840，不超过旋转后的源宽），`format=jpg` 或 `png`，`quality=90`（40–100，仅 JPEG）。PNG 仍可能经过色彩转换和缩放，不保证与编码像素等同 |
| 报告 | `sheet=true`、`columns=4`（1–8）、`viewer=true`、`language=zh` 或 `en`。禁用两份报告仍会导出帧图、CSV 与 manifest |
| 对照 | `compare=off/frame/time`，非 off 需 reference。frame 按相同帧号；time 在 A 的帧起点加 `offset_ms`（默认 0，正值取更晚的 B），落在 B 的哪个显示区间就取哪帧。越界拒绝，不冻结末帧、不自动校准 |
| 试听 | `listen=false`。最多 6 条轨道，`limits.max_audio_seconds=12`（1–30 秒）。`plan` 报告 tracks 和 audio_bytes，音频按各轨原采样率输出 |
| 声音坐标 | `sample_rate=48000`（8000–384000），`sample=round(相对时间×采样率)`。不计音轨起始偏移、编码延迟、剪辑变速和静音补齐，不等于源音频解码下标 |
| 扫描 | `cuts=true`，相邻帧 64×36 灰度平均绝对差除以 255，`threshold=0.2`，`min_gap=10` 帧内保留较强者。闪光/摇镜可能误报，暗场/渐变可能漏报；`hash_on_read=true` 每次打开重新核源哈希 |
| 预算 | `max_frames=48` 限主片选帧数（最高 300）；`max_pixels=64000000` 计 A 和去重后的 B 帧图，不含解码、拼图、内嵌图等额外内存；`max_index_frames=300000` 按每条视频计。不是 CPU、磁盘或内存隔离 |

## 时间、批注与状态

- `t[n]=(pts[n]-pts[0])×time_base`。采用 `t[n] ≤ t < t[n+1]`。最后一帧优先用帧时长，再考虑流的末端，再不行才用前一间隔估算并标 `tail_estimated`。`time_q` 与 `end_q` 为有理数秒；`time` 四舍到毫秒仅供显示，**不要把它再解析来找原帧**。章节起点距下一帧不超过 0.5 ms 时对齐下一帧，普通时间查询无此补偿。
- CLI 正常命令返回 UTF-8 JSON `{"ok":true,"result":...}`；运行期校验错误返回 `ok:false`、`error` 与退出码 1。参数语法错误走 argparse 和 stderr；`serve` 的 stdout 仅用于 MCP。`-p` 放在子命令之前。`--selection -` 从 stdin 接受至多 64 KiB JSON，不能和 selector 参数混用。
- 首次扫描写入 `.vibefilm/index/`，同工程按文件状态和设置复用。`plan` 可建索引，不写选帧。输出路径相对项目目录：`.vibefilm/reviews/<run_id>/`。重复导出校验内容和文件列表中预期项的哈希，损坏时先人工移走该次结果再重跑。缓存与 manifest 不是签名或权限系统。新版本引擎或配置变动可能使旧批注不能回放；保留原配置、引擎版本和审片目录。
- `handoff` 核对 `version/source/run_id`、帧号范围和重复帧。每帧一条、最多 2048 字符。输出是标注帧附近的下一轮选帧建议，不是可执行补丁。纯画面范围任务会转为点选，有声任务则保留原窗口和轨道，使用 `items[].frame` 跳到批注帧；要逐帧放大稀疏样本，显式覆盖 `step:1` 并缩小 `radius`。
- 批量：参见 [review.batch.json](../examples/review.batch.json)。1–16 个有名称的任务，默认总上限 96 张帧图、9600 万像素；还受每个任务上限约束。`batch FILE` 先计划，核对后 `batch FILE --execute PLAN_ID`。ID 只防参数漂移，不代替用户授权。每组单独提交，中断后用相同参数重跑可复用之前完成的组，不提供跨组事务。

## 可续跑的工作流与增量渲染

[Flow](flow.md) 是独立的 JSON 文件，1–12 个步骤。项目可选设置 `frame_patches`，限定离线手工 PNG 帧序列的输入目录；也可选设置 `render`（[增量渲染指南](render.md)），为每个镜头声明已注册的渲染器适配器 ID、强类型 `params`、项目内显式文件依赖 `dependencies`、`dependencies_complete` 及 `output_context`。`render.max_frames` 与 `render.max_pixels` 只能收紧，不得放宽项目 `limits`。`flow --desk` 创建第一份工作台；`flow FILE`、`render-plan FILE` 仅做只读预检，不执行渲染或合成。阶段一 `render` 产出哈希绑定的不可变 `render_set`，阶段二 `patch` 可通过 `render_set` 独立预检并由 `--allow-patch` 单独授权。

## MCP 和 Python

将 [mcp.json](../examples/mcp.json) 中解释器和项目替换为宿主可访问的绝对路径；Windows 可用 `D:/demo/.venv/Scripts/python.exe` 形式。不同客户端可能只需其中的 command 与 args。未安装 MCP 时在源码根目录 `python -m pip install ".[mcp]"`。如果长片初次建索引超过宿主超时，可先用 CLI `inspect`。

| 工具 | 输入 | 输出 |
|---|---|---|
| `film_inspect` | `{}` | 帧数、时间、轨道、版本哈希、预设、限制 |
| `film_markers` | `{"kind":"cues","query":"关键词"}` 或 chapters/cuts | 分页列表，仅 cues 支持 query |
| `film_chunks` | `{"size":24,"overlap":2,"offset":0,"limit":5}` | 连续分块的选择器 |
| `film_audit` | `{"kind":"all","offset":0,"limit":8,"report":true,"compare":false}` | 候选、定位选择器、可选本地报告路径，不返回图片 |
| `film_shots` | `{"offset":0,"limit":30}` | 镜头映射、来源和未映射帧数 |
| `film_sound_audit` | `{"track":"original","against":"repaired","start":0,"end":96,"report":true}` | 候选、覆盖、估计时差和可选离线页路径，不回传音频 |
| `film_sound_verify` | `{"ticket":声音返修单的整个JSON对象,"against":"repaired"}` | 窗口内目标变化、剩余候选与越界样本；查看 `passed` |
| `film_packet_plan` | `{"request":审片包对象}` | 预检 A 帧清单、音频范围、别名映射及预算 |
| `film_packet_export` | `{"request":原对象,"plan_id":"…"}` | 生成本地 ZIP 和试听页，返回摘要与相对路径，不传媒体 |
| `film_packet_notes` | `{"notes":审片包批注对象}` | 校验包、帧及轨道别名，返回原时间轴上的复查位置 |
| `film_flow_plan` | `{"job":流程对象}` | 预检、计划 ID、资源估计与最近检查点 |
| `film_flow_run` | `{"job":流程对象,"plan_id":"…","steps":1,"retry":false}` | 按顺序执行新步骤，默认一步；遇到 render 或 patch 停下等待本机独立授权 |
| `film_renderers` | `{}` | 列出已注册渲染器适配器、版本、能力及状态（`implemented` / `interface_reserved`） |
| `film_render_plan` | `{"request":渲染请求对象}` | 只读镜头级增量渲染计划、源帧坐标、缓存命中/缺失/损坏、阻塞与预算；不执行渲染 |
| `film_render_manifest` | `{"request":渲染请求对象}` | 非执行式交接：导出并返回独立外部渲染任务清单 JSON；不执行任意程序 |
| `film_render_status` | `{"plan_id":"…"}` | 查询已保存渲染任务状态、回执与 `artifact_set_id`，供跨会话恢复 |
| `film_locate` | `{"frame":73}` | 章节、最近标记、镜头和精确源坐标，缺失处为 null |
| `film_repair_plan` | `{"ticket":返修单的整个JSON对象}` | 只读返修范围、镜头段与保护帧 |
| `film_verify` | 与 repair_plan 相同 | 全片比对另存的 B；另查 `passed`、未预期变化和剩余候选 |
| `film_plan` | `{"selection":{"time":"1.2","radius":3}}` | 帧范围、焦点、像素数、run_id |
| `film_review` | 与 plan 相同 | 本地相对路径、焦点、缓存状态，不自动传图 |
| `film_preview` | `{"frame":24}` | 若项目允许，返回一张不超过 960×960 的主片 JPEG |
| `film_handoff` | `{"notes":批注文件的整个JSON对象}` | 通过核验的文字与复查坐标 |

Python 直接使用 `from vibefilm.workflow import Workflow`。`Workflow(path, renderers=None)` 读取一份配置快照并可注入可信宿主构建的 `RendererRegistry`；项目变化后重新创建对象。方法为 `summary()`、`shot_map(offset=0,limit=30)`、`sound_audit(track,start=0,end=None,against=None,report=False)`、`sound_verify(ticket,against)`、`audit(offset=0,limit=12,kind="all",report=False,compare=False)`、`locate(frame)`、`repair_plan(ticket)`、`verify(ticket)`、`renderers()`、`render_plan(request,repair_cache=None)`、`render_manifest(request,repair_cache=None)`、`render_run(request,expected_plan=None,*,allow_render=False,retry=False,repair_cache=None)`、`render_ingest(request,expected_plan,source_dir,*,allow_render=False,retry=False,repair_cache=None)`、`render_status(plan_id)`、`markers()`、`chunks()`、`plan(selection)`、`review(selection)`、`handoff(notes)`、`batch(job,expected_plan=None)`、`packet(request,expected_plan=None)`、`packet_notes(notes)` 和 `flow(job,expected_plan=None,*,steps=None,retry=False,allow_patch=False,allow_render=False,desk=False)`。`flow`、`packet`、`packet_notes` 及全部 `render_*` 方法每次都重读磁盘项目。MCP 不接受额外文件路径或任意命令，不授权渲染或替换帧。示例见 [agent.py](../examples/agent.py) 与 [render_demo.py](../examples/render_demo.py)。
