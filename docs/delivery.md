# 音画审片包与保声返修 · 0.6

要让另一位剪辑师或模型看同一帧，用 `packet`。要让局部换画后的中间片携带一条明确选择的声音，用 `patch.audio_track`。两者独立：可以只导出片段，不开返修单；审片意见不会触发修改。

## 做一个可回传的包

在已安装 VibeFilm 的仓库根目录运行 `python examples/flow_demo.py demo/delivery --voiced`。切换到 `demo/delivery`，其中的 `packet.json` 可直接使用：

```json
{
  "version": 1,
  "selection": {"frame": 19, "radius": 12},
  "tracks": ["mix"],
  "question": "画面中断持续了几帧？同一时间的声音是否也中断？请分开给出证据。"
}
```

```sh
vibefilm packet packet.json
vibefilm packet packet.json --execute PLAN_ID
vibefilm packet-notes packet-notes.json
```

1. 第一条会读片和解码选中的声音。检查 `frames`、`clipped`、`tracks`、`audio_window`、问题和成本。第二条需用第一条返回的 **审片包计划 ID**，不是整个 Flow 的 ID。若相同的包已存在，会校验后复用。第三条只在拿到反馈文件后运行。
2. 打开返回的 `artifacts["packet.html"]`。点击轨号切换，点击波形定位，左右键逐张移动，支持 1×、0.5×、0.25× 和整窗循环。波形做了非线性缩放，只供定位；慢放会改变听感。播放由浏览器尽力同步，核对精确边界用清单而非动画刷新次数。选择批注所属轨道，在关闭或刷新页面前导出 JSON。
3. 需要交给模型时，先确认有权分享问题、图片和声音。仅手工交出检查过的 `evidence.zip`，或解压后附上其中的 `prompt.txt`、`manifest.json`、`notes.json`、帧图和 WAV。不要发工程目录、工作台、`local.json` 或检查点。支持的文件和容量由对方决定。模型不支持声音就不能给听感结论。
4. 返回文件只收 [PacketNotes](../schemas/packetnotes.schema.json) 对象，不收 ZIP、代码或说明文字。保留模板中的 `packet_id`，把 `notes` 改成例如 `[{"frame":19,"track":"T1","text":"复听这一帧附近的连续性"}]`。同帧至多一条，可省略 `track` 或附标准归一化 `region`。`packet-notes` 核对本地原包、项目、帧和别名，回传原轨道 ID、成片时码及该帧在成片时间轴上的采样区间。**批注是待核实的意见，不是执行许可。** 普通审片页的 `handoff` 另用原来的 Notes 格式。

示例中 #7–31 共 25 帧，25 fps。#19 起于 0.760 秒：包内 48 kHz WAV 对应 `[23040,24960)`，回传到成片时间轴为 `[36480,38400)`。采样时刻以每声道计，不是左右交错的数组下标。存在轨道延迟时，成片坐标不等于外部 WAV 文件偏移。

## 限制和隐私

- [Packet](../schemas/packet.schema.json) 复用 [Selection](configuration.md)，画面只取 A。保留预设的尺寸、图片编码和取样设置，关闭对照与自动带入声音。`tracks` 必填：`[]` 表示只要画面；至多两个不同的已配置轨道 ID，按顺序变成 `T1`、`T2`。`question` 最长 600 字符。
- **抽样不等于声音也抽样。** 有声包包含首张画面起点到末张画面终点的连续 PCM16，可能包含中间没有图片的对白。不延伸到抽样没有选中的头尾。受项目 `max_audio_seconds`、帧和像素预算限制，存在未覆盖部分就拒绝。每条轨道可有自己的采样率。清单的 `time_q`、`end_q` 是相对首幅画面的精确秒数；`samples` 为包内各 WAV 的左闭右开坐标。
- `max_bytes` 限制 ZIP 实际大小，默认 12,000,000，范围 1,024–24,000,000。预检可检查 PCM 下限，图片编码后才知道实际大小；超限不发布，不自动删轨或改变抽样。包含 Base64 媒体的独立 HTML 不计入此上限。预检不代表授权。
- 包内不自动带入工程标题、文件路径、字幕表、轨道标签、镜头名、参考片或完整源文件哈希。**不是匿名化工具**：画面水印、字幕、声音和问题本身可能暴露信息。引擎不联网、不调用模型。保留 `.vibefilm/packets/<id>/` 和匹配版本才能回传；校验和不是数字签名，仅使用可信的本地工程和缓存。
- Agent 可用 `film_packet_plan` → `film_packet_export` → `film_packet_notes`，或给 Flow 添加 `{"id":"check","op":"packet","request":审片包对象}`。API 参数见[配置表](configuration.md)。Flow 预检会计入画面和 PCM 预算，执行写入本地，**不等待外部回复**；需要先看意见再继续时，用 `--steps` 主动停在此步。

## 换画后保留声音

沿用 [Flow](flow.md) 的 `frame_patches`、末步 `patch` 和本机 `--allow-patch`。在工程 `tracks` 内配置 `{"id":"mix","stream":0}` 或 `{"id":"master","wav":"master.wav"}`。在 **patch 步骤**（不在返修单内）加 `"audio_track":"mix"` 或 `"audio_track":"master"`。工作台也能选。原本无声的输入仍可不选；有声输入不选则预检拒绝。跨版本请重新生成票据。

- 只输出选中的一条轨，不混音、不自动选择、多轨不全保留。按项目已有锚点和延迟解释，画面范围必须完整覆盖。只取画面时间范围，前后多出的声音会截去，不用补零掩盖缺口。保声限 60 秒、单声道或双声道、8–96 kHz。外部 WAV 必须为 PCM16。`max_audio_bytes` 仍生效。
- 画面仍须满足原适配器限制：2–10000 帧、首 PTS 为零、方形像素、无旋转、恒定帧时长（24、25、29.97、30、50 fps 均可）、总像素不超过 10 亿。输出是独立 FFV1 + PCM16 Matroska 中间片，不是 MP4 发布版，不保留原 AAC 码流、其他轨、字幕及完整元数据。
- 原图像验收通过还不够。另存前重开临时片，核对轨道数、格式、采样率、声道、时间戳（容器精度半毫秒）、实际解码总样本数和整段 PCM16 SHA-256。看最终 `status`、`passed` 以及 `steps[-1].facts.audio` 的 `passed`、`checked_samples` 和两个摘要。错一个采样也不发布。若结构或覆盖不合约则报错。普通 `verify` 仍只验画面，`sound-verify` 仍是另一种允许局部改声的检查。

**这不是听感认证。** 声音和所选轨一致，不表示已消除原背景音乐。检查残留时，应把选定交付版与真实对照分轨放入同一短窗试听，再决定是否需要重新分离或回混。
