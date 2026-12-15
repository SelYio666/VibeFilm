# 声音审片与剪辑时间线 · 0.4

**要确认哪段声音改了，用两条对齐的 WAV。要确认观众听到什么，另听最终交付文件。** 压缩编码、滤波和响度处理都可能改变目标外的样本。本工具不分离对白、修音或改写工程。

## 从一张返修单跑通

在仓库根目录按 [README](../README.md) 安装，再执行：

```sh
python examples/sound_demo.py demo/pulse
vibefilm -p demo/pulse/vibefilm.json shots --offset 0 --limit 10
vibefilm -p demo/pulse/vibefilm.json locate 60
vibefilm -p demo/pulse/vibefilm.json sound-audit original --against repaired --start 0 --end 96 --report
vibefilm -p demo/pulse/vibefilm.json sound-verify demo/pulse/ticket.json --against repaired
```

生成器只接受新目录或空目录。打开第一条输出的 `sound.html`，也可在工程目录下打开 `result.artifacts["sound.html"]`。点击候选，按空格播放，循环区间包含前后各 450 ms 的上下文。按 `A`、`B` 在同一播放位置换轨；点波形退出循环并定位；左右键按画面帧移动并暂停。波形是各声道绝对峰值的共同缩放，不是响度计。页面默认不播放，不联网；分享前确认可以分享所含声音与标签。

- **#24–29**：A 在 `[48000,60000)` 被置零，B 是未损坏的旋律。OTIO 对应「白昼」源帧 #204 起。
- **#60**：只有左声道连续两点被改写，差值峰落在采样 #120121。成片 #60 对应「入夜」源帧 #372。`time` 是事件时刻，`location.time` 是该帧起点。
- 全选 A 后导出返修单，替换命令中的 `ticket.json`。两段都勾选时有 178,000 个受保护采样时刻；若只勾第一段，B 在第二段的两个变化会被报告为越界。样片生成器提供 B，不是引擎自动修复。
- 另试 `sound-audit repaired --against late`。B 晚 125 ms，片头 6,000 点是**未覆盖**。改用 `--start 3` 可避开这一段。

## 配置自己的项目

```json
{
  "version": 1,
  "video": "master.mp4",
  "timeline": "cut.otio",
  "tracks": [
    {"id":"mix", "stream":0},
    {"id":"before", "wav":"stems/before.wav"},
    {"id":"after", "wav":"stems/after.wav"}
  ],
  "sound": {"quiet_db":-54, "quiet_ms":200, "jump":0.65},
  "limits": {"max_audio_seconds":12}
}
```

没有剪辑表可删掉 `timeline`，声音检测不依赖它。A/B 是所选 `tracks` 中的两个 ID，不是 `video` 与 `reference`；可只选 A。支持主片音频流或 PCM16 WAV，8–96 kHz 单声道或立体声，两轨比较须同采样率、同声道数。`at_frame` 和 `delay_ms` 见 [Studio](studio.md)。不为比对做重采样、响度匹配或自动挪动轨道。浏览器播放可能使用设备采样率，不影响后端验收。

以视频首个显示时间为零点。帧区间和样本区间都左闭右开。每个画面边界用 `round(相对 PTS × 该轨采样率)` 分别换算，不按平均帧率累加。内嵌音轨从头解码至窗口末端以保持解码器历史一致，长片后段可能较慢。反复复查可先把对齐的 WAV 放入工程。`sound-audit` 只扫描选定窗口，默认选全片，最多 60 秒且不超过 50,000 帧。长片分窗时保留重叠，至少覆盖低电平阈值时长，跨边界候选需合并复查。`--report` 另外受 `max_audio_seconds`（1–30 秒，默认 12）限制，明确要求导出时会写入带声音的 HTML；命令结果、MCP 返回及 `sound.json` 不含音频数据。

| 字段 | 解释 |
|---|---|
| `quiet` | 约 10 ms 分块、跨声道平均能量。连续块的 RMS 均不超过 `quiet_db`（−96 至 −12 dBFS）且持续至少 `quiet_ms`（20–30000 ms）。`value` 为其中最响块的 dBFS，显示下限 −120。不是对白判定。 |
| `jump` | 任一声道相邻采样的绝对差除以 32768，达到 `jump`（大于 0、至多 2）。间隔不超过 20 ms 的命中合并，记录右侧采样和最大差值，不跨未覆盖区。打击乐也可能触发。 |
| `gap` | 该处没有源样本，播放时补零，不当作低电平。整轨不与窗口相交时拒绝。`complete` 表示完整覆盖。 |
| `delay` | 约 1 ms RMS 包络，在约 ±250 ms 内找相关峰。`b_later_ms` 为正表示 B 较晚。覆盖不连续、共同部分不足 1 秒、相关过低、重复峰或峰值落在搜索边界时可能为 `null`，不能当作零误差或口型结论。 |

每轨统计全部命中，只返回最早 100 条；若 `truncated` 为真请缩小窗口。`items[].selection` 可交给 `plan`、`review` 查对应画面。

## 验收边界

[声音返修单](../schemas/soundticket.schema.json) 与画面返修单不可混用。页面只允许标记完整覆盖的 A 轨上的低电平或突变，重叠目标自动合并。自定义单可从结果复制 `version, source, track, sound_id, window`，补上 1–64 个按顺序排列、不重叠、位于窗口内的 `targets: [{"start":24,"end":30}]`。目标按整帧授权，循环试听的上下文不计入目标。若需检查拼接点，请让窗口在目标两侧都有余量。

`source` 绑定视频，`sound_id` 还绑定引擎、镜头映射、检测配置、窗口、A 轨来源、覆盖与实际解码 PCM。变更后要重新开单。`sound-verify` 要求两轨完整覆盖。按原采样率解码至有符号 PCM16，任一声道变化就计为一个变化的采样时刻。每段目标至少一处变化、目标外零变化、B 目标内无剩余候选且无涉及目标的边界突变，才返回 `passed: true`。`unexpected_sample`、`remaining_sample` 各列最早发现的最多 16 个例子，计数不限于示例。`whole_video: false` 时不对窗口外做保证，`true` 也只表示覆盖整条画面时间轴，不检查画面或其他音轨。命令 `ok` 为真并不意味着验收通过。实际听感仍须人听。

## OTIO 子集

只读项目内 `.otio` JSON，最多 4 MB。不加载 OTIO 插件，不打开媒体引用，不需要额外 SDK。`Timeline.1` → `Stack.1` → 单条 `Video` 类型的 `Track.1`，包含 1–10000 个 `Clip.1`、`Clip.2` 或 `Gap.1`。要求显式 `source_range`、非负整数起点、正整数时长、单一速率、总帧数和逐帧时间与成片吻合。容差取一个时间基刻度和四分之一帧中较小者。成片从 #0 起，不套用外部时间码起点。音频轨、标记、媒体链接不会导入；`Clip.name` 是标签，不是可执行路径。空隙计入 `unmapped_frames`，`locate` 返回 `shot: null`。

不接受多条视频轨、嵌套、转场、禁用画面、效果或轨道裁切。先用剪辑软件导出扁平时间线，或在需要固定变速、倒放和停帧时改用手工 [shots](audit.md)，不要两者同时配置。`validate` 只看项目结构，`inspect`、`shots` 才核对实际内容。
