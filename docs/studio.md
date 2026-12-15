# 同步试听、框选与返修复核 · 0.2

## 先用已知偏移验证

在仓库根目录按 [README](../README.md) 安装，在新目录生成样片。`studio` 是样片的命名预设，并非所有工程自动拥有的开关。

```sh
python examples/make_demo.py demo
vibefilm -p demo/vibefilm.json plan --cue contact --profile studio
vibefilm -p demo/vibefilm.json review --cue contact --profile studio
```

打开返回的 `review.html`，比较 A 和 B 的 #24：A 的圆心已到十字线，B 还差一帧。点击「显示差异」，再点击「框选问题」，在 **A 画面**拖一个矩形。按 `F` 回到 #24，试听「触点」，再切到「延迟」；点击「从头播放」和「循环」可反复对照。切换轨道不重置播放头，点击波形可定位。数字显示的是本段经过的秒数，主时间码是所选画面在全片的时刻。

样片有两个不同的测试信号：画面相差 **1 帧**；单独的声音测试相差 **125 ms**（24 fps 下为 3 帧，48 kHz 下为 6,000 个采样点）。它们不是同一偏移。波形为经过平方根压缩的峰值预览，不能用来度量响度。

## 接入自己的素材

```json
{
  "version": 1,
  "video": "master.mp4",
  "tracks": [
    {"id":"mix", "label":"成片", "stream":0},
    {"id":"voice", "label":"对白", "wav":"stems/line.wav", "at_frame":120},
    {"id":"alt", "label":"备选", "wav":"stems/line-alt.wav", "at_frame":120, "delay_ms":-15}
  ],
  "profiles": {"dialogue":{"listen":true,"width":640,"step":1}},
  "limits": {"max_frames":96,"max_audio_seconds":8}
}
```

假定片长足够、主片有音轨且两条外部对白与窗口相交，运行 `vibefilm -p vibefilm.json review --start 108 --end 180 --profile dialogue`。若只想听成片，仅保留第一条。如果只需外部分轨，不要求视频自带声音。添加 `reference` 以及预设 `compare` 可同时对照画面。声音始终以主片 A 为时间轴，不会自动读取 B 的声音。

- 每条配置有唯一 `id`。`stream` 是主片内音频流的顺序号，从 0 开始，不是容器的全局流号。`wav` 是项目内的相对路径，二者只选一个。最多 6 条，限 8–96 kHz 单声道或双声道。外部 WAV 使用标准 16 位 PCM。
- `at_frame` 仅用于 WAV，把第一采样点放在 A 的指定帧起点，默认从 A 首帧开始。`delay_ms` 均可用，正数推迟，负数提前。嵌入轨按音频 PTS 减首幅视频的 PTS，不以文件零点代替画面零点。
- 时间窗从首张选帧开始，到末张显示结束，不是到 `end` 参数所指的帧。各轨保持原采样率，两个边界分别舍入到采样点；重叠之外补零，整轨不相交时报错。`step>1` 时音频连续，未选的画面维持上一张图。核验口型用 `step:1`，不要靠播放刷新率逐帧计数。
- `listen` 默认关闭。先 `plan`，看 `tracks` 和 `audio_bytes`（未计 WAV 头、内嵌编码和浏览器内存）。`limits.max_audio_seconds` 默认 12 秒，最高 30 秒，按窗口跨度而非图片数计算。长片建议缩小局部范围。每轨生成一份 `track_XX.wav`；关闭 `viewer` 仍会写出 WAV。MCP 工具仅返回轨道元数据和路径，不直接传音频。**有声 HTML 内嵌了所有已选轨道，即使只试听过其中一条。**

## 批注证据

1. 框选或写批注时记下当前轨道。每帧一条文字、一个矩形，区域本身可以独立成注。点击批注编号可回到该帧和记录的音轨。离开页面前导出 JSON，已下载的批注不会因后续修改自动更新。
2. 执行 `vibefilm -p PROJECT handoff NOTES.json`。`items[].frame` 是问题帧；有声任务的 `selection` 保留原声画窗，以免框在对白前的停顿时丢掉整条分轨。`track` 是轨道 ID。`region` 为排除黑边后 A 图的 `x0,y0,x1,y1`，左上为 (0,0)，右下为 (1,1)。`evidence.box_xyxy` 则是导出图上的像素边界，左上取整向下、右下取整向上且不含边界；未框选时统计整图。
3. 仅在 A/B 显示比例及导出尺寸一致时启用差异热图。每像素 RGB 三通道的最大绝对差达到 24 即计入 `changed_pixels`，`changed_fraction` 是该数除以框内总像素。后端复核使用已校验的图片。浏览器与后端 JPEG 解码或色彩处理可能略有差异。镜头移动、压缩、色调和裁切都会影响结果，百分比不等于错误率。要求更稳定时选 PNG 并确认对齐。
4. 源片、分轨内容、配置、模板或引擎版本变化时应重建审片包。旧版项目配置仍可读，旧批注请在原始运行环境复查。工具不会根据一条批注自动覆盖素材。
