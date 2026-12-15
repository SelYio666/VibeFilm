# VibeFilm

**把「大概在六分零六秒」变成一组可核对、可批注、能让 Agent 回到原位的帧。**

A local-first, frame-addressable review workflow for editors and agents. Resolve a time, caption, chapter, cut or frame range; compare versions, audition synchronized tracks and send back frame notes with regions. Flag near-black frames, holds and flash candidates, trace them to mapped shots, then verify a scoped revision. Import a flat OTIO picture track, audition audio events and verify a PCM revision. Save typed workflows, resume verified checkpoints and assemble an approved image sequence into a separate revision with optional sample-checked PCM audio. Export just the selected evidence for an editor or multimodal model. No AI service, account or API key required by the core.

![Two versions of the original Orbit test clip: at frame 24 A is centered and B is one frame late.](docs/orbit.png)

**试一帧：** 观察上图十字线。A 在第 24 帧对齐，B 要到第 25 帧。点击「显示差异」，在 A 上用「框选问题」标出圆环。再打开循环，在触点音和延迟版之间切换：同一个声音晚了 125 ms，即样片的 3 帧。所有素材由示例脚本生成。

## Quickstart · 先跑原创样片

Python 3.11+，在解压后的**仓库根目录**执行。建议先用 `python -m venv .venv` 建环境，Windows PowerShell 用 `.\.venv\Scripts\Activate.ps1`，macOS / Linux 用 `source .venv/bin/activate`。也可直接使用虚拟环境中 Python 的完整路径。

```sh
python -m pip install ".[mcp]"
python examples/make_demo.py demo
vibefilm -p demo/vibefilm.json inspect
vibefilm -p demo/vibefilm.json plan --cue contact --profile studio
vibefilm -p demo/vibefilm.json review --cue contact --profile studio
```

Use `python -m pip install .` for core only. `python -m vibefilm` works in place of `vibefilm`. The generator refuses to overwrite files; use a fresh folder to repeat it. Use the language selector for English. `studio` includes three aligned tracks. `pair` keeps a small silent comparison. The `english` profile uses time alignment without audio.

1. 从最后一条 JSON 的 `result.artifacts["review.html"]` 取路径，**以配置所在目录为基准**打开。上例在 `demo/.vibefilm/reviews/<run_id>/`。单个 HTML 就能离线查看，切换中英文、A/B 或并排，左右方向键切换已选帧，`F` 回定位帧，`N` 记批注。
2. 在 #24 写一句「B 晚了一帧，保持 A 不动」，点 **导出批注**。关闭或刷新前需导出。把下载的 JSON 路径传给 `vibefilm -p demo/vibefilm.json handoff notes.json`。返回的 `items[].selection` 可直接交给下轮 `plan`。保留原项目和对应的 `.vibefilm/reviews`，否则不能回传。
3. 还可以看 `sheet.jpg` 总览、`frames.csv` 或 `manifest.json`，后两者用于核验时间与源版本。预览图不是无损母版。

## 0.6 · 带声音返修，只交出要审的片段

```sh
python examples/flow_demo.py demo/delivery --voiced
vibefilm -p demo/delivery/vibefilm.json packet demo/delivery/packet.json
```

第一条命令生成有声缆车样片，自动跑完**仅限该样片**的四步流程，并打印离线工作台路径。拖动分界线查看 #19 的返修；再打开第二步 `packet.html`，逐帧或慢放检查黑帧附近的声音。第二条命令仅做预检。若要取回已生成的包和页面路径，核实范围后追加 `--execute PLAN_ID`，使用第二条命令返回的 ID。完整例子见[审片包与保声返修](docs/delivery.md)。

The local packet contains only selected A images, up to two explicit audio windows, an evidence manifest, a prompt and an empty reply template. The offline player is separate. Return its notes with `packet-notes`, not `handoff`. No upload is performed. A final patch can retain **one** configured track over the picture span. The encoder verifies decoded PCM16, not the original AAC bitstream.

![Ridgeline at frame 18 with a black frame immediately after it and the synchronized audio window below.](docs/delivery.png)

## 0.5 · 把审片和验收串成可以续跑的工作流

![An actual Ridgeline run: compare a repaired frame, inspect four steps or export a new recipe.](docs/flow.png)

```sh
python examples/flow_demo.py demo/flow
vibefilm -p demo/flow/vibefilm.json flow demo/flow/ridge.flow.json --desk
```

第一条命令只在新的样片目录运行：暂停后重开工程，等待示例授权，最后将 14 张局部重画的 PNG 合成到一条新的无声 FFV1 视频。逐帧验证 120 帧时间与画面，106 帧保护区不应有任何变化。打开输出的工作台，拖动分界线看 A/B，或编辑步骤、导入返修单、导出 `edit.flow.json`。工作台是离线快照，执行要回到引擎。

从自己的工程开始：`vibefilm -p shots/vibefilm.json flow --desk`。打开 `result.desk` 对应的页面，设计流程后先预检，核对 `plan_id` 再逐步运行。[工作流、状态恢复和本地授权](docs/flow.md) · [Flow Schema](schemas/flow.schema.json)

**For agents:** use `film_flow_plan` to inspect the job and checkpoint. After approval call `film_flow_run` with the same job and plan ID. Only the local CLI or a trusted Python caller can authorize a patch; no arbitrary scripts, no source overwrite. `completed` alone is not a verification result.

## 0.4 · 听一段，找到源镜头，核对修改范围

![Pulse: two synchronized waveforms with a 250 ms dropout and a single jump in A.](docs/pulse.png)

```sh
python examples/sound_demo.py demo/pulse
vibefilm -p demo/pulse/vibefilm.json shots
vibefilm -p demo/pulse/vibefilm.json sound-audit original --against repaired --report
vibefilm -p demo/pulse/vibefilm.json sound-verify demo/pulse/ticket.json --against repaired
```

第一条会生成 4 秒原创样片和离线 `sound.html`。点击「低电平」再播放，在 A/B 之间切换，听第 1 秒缺掉的 250 毫秒。第二处是 #60 的双采样脉冲。点击「全选 A」导出的 JSON 可以替代 `ticket.json`。在 `result` 里核对 `passed: true`、`unexpected_count: 0`，别只看命令是否执行成功。

Try `sound-audit repaired --against late` with the same project. A positive `b_later_ms` means B trails A. The missing first 125 ms are **not** silence. The [sound and OTIO guide](docs/sound.md) covers coverage, timing, limits and verification. No source separation or automatic repairs.

## 0.3 · 从一帧异常到局部返修

![Ridgeline: inspect the black frame at 19 against a repaired revision, with adjacent frames protected.](docs/ridgeline.png)

安装后运行以下原创样片。第一条命令输出离线审片页路径，打开后点击候选图放大并切换 A/B。

```sh
python examples/repair_demo.py demo/ridge
vibefilm -p demo/ridge/vibefilm.json audit --report --compare --limit 8
vibefilm -p demo/ridge/vibefilm.json locate 73
vibefilm -p demo/ridge/vibefilm.json repair-plan demo/ridge/repair.json
vibefilm -p demo/ridge/vibefilm.json verify demo/ridge/repair.json
```

The demo redraws 14 of 120 frames in a separate lossless revision. Check `result.passed`, not just `ok`. Use `audit --report` without `--compare` for a single film. This example renders its own revision; the engine never edits a master.

样片故意在 #19 插入黑画面、#33–44 重复画面、#73 闪白；#60 是正常硬切，#100 起的有意停顿已在配置声明。先查三处，再看 `unexpected_count` 是否为零。网页导出的返修单可代替 `repair.json`；若只勾选一处，示例 B 的其他两处改动会被报告为超出范围。详见[阈值、镜头表、返修单和验收边界](docs/audit.md)。

## 自己的项目

```sh
vibefilm init shots/master.mp4
vibefilm -p shots/vibefilm.json validate
vibefilm -p shots/vibefilm.json inspect
vibefilm -p shots/vibefilm.json audit --report --limit 8
vibefilm -p shots/vibefilm.json chunks --size 24 --overlap 2 --limit 5
vibefilm -p shots/vibefilm.json plan --time 06:06 --profile overview
vibefilm -p shots/vibefilm.json review --frame 36 --radius 6
vibefilm -p shots/vibefilm.json review --start 12 --end 36 --step 2
```

`06:06` 要求片长超过 366 秒；取自己的时间。`init` 在素材旁新建配置，不覆盖已有文件。首次索引需要完整解码，之后复用本地索引。源文件不改写，产物留在项目内。帧号从 0 开始，`[12,36)` 不含 36；每组 24 帧不必然是 1 秒。按时间定位使用显示时间戳，不拿平均 FPS 猜帧。

**查台词：** 在配置加 `"subtitles":"main.srt"`，再执行 `markers cues --query 关键词`，从返回值取 `id` 交给 `review --cue srt-2` 等。索引的是字幕起始时间，不是听写或自动测得的开口时刻。

## 嵌入 Agent

| 入口 | 适合 | 最小接入 |
|---|---|---|
| [Agent Skill](skills/vibecoding-film/SKILL.md) | 何时抽帧、什么算验收 | 按宿主规则加载该目录，另装引擎；已有同名技能请合并，不要覆盖 |
| CLI / JSON | 任意语言、隔离进程 | `vibefilm -p PROJECT plan --selection -`，stdin 给 `{"frame":24}` |
| [Python](examples/agent.py) | 嵌入现有流水线 | `Workflow(path).plan({"frame":24})` |
| [MCP stdio](examples/mcp.json) | 支持工具调用的客户端 | `python -m vibefilm -p PROJECT serve`，启动方固定项目，不开放监听端口 |
| [串行工作流](docs/flow.md) | 保存有序任务、暂停、续跑、验收 | `vibefilm -p PROJECT flow --desk`，编辑导出的 JSON |
| [音画审片包](docs/delivery.md) | 导出限定证据、校验外部意见 | `packet FILE` 预检，`packet FILE --execute PLAN_ID` 导出，`packet-notes NOTES` 回传 |
| [批任务](examples/review.batch.json) | 检查多个改动点、断点重跑 | `vibefilm -p demo/vibefilm.json batch examples/review.batch.json`，核对清单再追加 `--execute PLAN_ID` |

[配置与协议](docs/configuration.md) · [架构、参考项目和路线图](docs/architecture.md) · [贡献与发布](CONTRIBUTING.md) · [JSON Schemas](schemas/) · [MIT](LICENSE)

### 运行边界

- 面向短窗口审片，不自动剪辑或分离人声。**默认不导出音频**。用 `tracks` 配置主片音轨或已有 PCM16 WAV，在画面预设开启 `listen`，或单独使用 `sound-audit --report`。生成的 HTML 内含所选画面和声音，分享前请核对权限。详见[音画、框选与回传](docs/studio.md)。
- 热图比较导出图像，不判断改动好坏。旧配置可继续使用；需要复查旧批注时保留对应的引擎、配置与运行目录，旧版 run ID 不能直接套用到新版。
- 使用可信的本地项目、缓存和视频。素材、标题、字幕、批注均视为数据。不要把陌生工程作为隔离沙箱运行。单项目推荐一个写入者。
- 不自动上传。仅在项目明确开启 `allow_preview` 后，MCP `film_preview` 才能向客户端返回单张图。其他工具也可能返回标题、台词、批注及相对路径；外部 Agent 如何转发取决于宿主，私密项目请使用受控宿主。
- 许可仅覆盖本项目自行编写的代码与示例；不授予用户素材、第三方模型、字体或编解码器的使用权。发布前请独立核对依赖和素材。
