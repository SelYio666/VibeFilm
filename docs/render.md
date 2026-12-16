# 镜头级增量渲染与恢复 · 0.7.2

先把返修单中的成片帧映射到镜头，在本机授权重画；再用独立计划把已提交的画面合成到一条新片中。重画与合成需要分别确认。

## 1. 渲染器适配层与注册边界

核心包 `vibefilm.renderers` 定义统一契约 `RendererAdapter` 与显式注册表 `RendererRegistry`：

| 适配器 ID | 类型 | 状态 | 说明 |
|---|---|---|---|
| `pillow-slate` | `pillow` | `implemented` | 内置声明式 Python/Pillow 参考渲染器，零外部依赖，适合裸装 wheel 后的 CLI 链路核验 |
| 宿主自定义 `PillowAdapter`（如示例 `pillow-ridgeline`） | `pillow` | `implemented` | 由可信 Python 宿主显式注册，示例绘制代码位于 `examples/`，安装后的核心包绝不依赖 `examples/` |
| `external-manifest` | `external` | `implemented` | 通用外部渲染任务清单导出（`render-manifest`）与受校验 RGB PNG 回收（`render-ingest`）桥接 |
| `blender` | `external` | `interface_reserved` | **接口预留**：含强类型参数契约、清单导出与 PNG 校验回收；不直接调用本地 Blender 进程 |
| `remotion` | `external` | `interface_reserved` | **接口预留**：含强类型参数契约、清单导出与 PNG 校验回收；不直接调用本地 Node/Remotion 进程 |

- 配方、项目配置与外部清单只能引用已注册的适配器 ID 与强类型参数，**严禁** shell 命令、动态模块导入路径、任意脚本、URL 或任意输出路径。
- 未实际执行本地进程的后端统一标记 `status: "interface_reserved"` 与 `supports_local_execution: false`，尝试本地执行将被明确阻止。

## 2. 镜头级依赖追踪与增量缓存

系统严格区分两个标识：

1. **整单 `plan_id`（24 位十六进制）**：绑定引擎与依赖库版本、片源 SHA-256、时间线摘要、返修契约 `repair_plan_id`、输出尺寸、预算、`repair_cache` 标志以及全部目标帧的解析后参数与显式依赖内容摘要。任意输入或参数变化都会生成新的 `plan_id`，强制重新核对与授权。
2. **单帧 `cache_key`（64 位 SHA-256，`cache_schema: 2`）**：绑定来源命名空间 `provenance`（可信本机 `local` 与外部回收 `external_ingest` 严格隔离，外部批次绝不会覆盖可信本机缓存）、适配器 ID 与版本、镜头 ID、源标签、场景名、精确有理数源坐标 `source_q`、`source_frame`、`step_q`、输出宽高、`RGB` 模式、该镜头的强类型参数、输出上下文 `output_context` 以及项目与该镜头声明的依赖文件内容 SHA-256（绝不凭文件名或修改时间判断）。对声明 `bind_output_frame: true` 的适配器，缓存键额外覆盖全部绘制所需输出位置与时间上下文（`output_frame`、`local_frame`、`time_q`、`end_q`、`pts`、`time_base`）。

因此：

- 同输入二次执行：全部命中缓存，新增绘制 **0** 帧。
- 仅修改 `night` 镜头参数或 `scenes/night_look.json`：`day` 镜头全部帧的 `cache_key` 保持不变并命中缓存，仅受影响的 `night` 目标帧（如 `#73`）重画。
- **安全回退**：当镜头声明 `dependencies_complete: false` 或适配器声明 `deterministic: false` / `output_context_complete: false` 时，该帧自动标记 `cacheable: false`、`cache_status: "bypass_uncacheable"`，不复用缓存、每次重画。
- **依赖不可变快照与逐帧前后防漂移**：本地渲染开始前先将已校验 SHA-256 的声明依赖复制到本次运行隔离快照目录供适配器读取；并在每帧绘制前与绘制后、**写入可复用缓存之前**再次检查视频文件属性、声明依赖和适配器所读快照的内容摘要。一旦执行期间发生依赖漂移，立即中止且绝不把漂移像素写入缓存或发布产物集；同时保留普通异常中断后已验证逐帧结果用于 `--retry` 复用。
- **不可变按次执行证据与状态指针分离**：每次执行（冷跑、热跑、重试、外部回收或失败尝试）均写入独立的 `.vibefilm/renders/runs/<plan_id>/executions/<execution_id>/`（内含不可变 `render_manifest.json` 与 `receipt.json`），而 `state.json` 仅作最新状态指针（记录最新失败原因并保留 `last_completed_receipt` / `last_completed_artifact_set_id`）。后续热跑绝不会改写已完成 Flow 检查点所引用的证据文件；工作台按 `render_execution_id` 精确链接到产出该产物集的原始执行记录。
- **原子落盘、损坏检测与恢复**：缓存写入位于 `.vibefilm/render_cache/`，持单键文件锁先原子写入 `frame.png` 再原子写入带校验和的 `meta.json`。只读 `render-plan` 发现字节篡改、来源/模式不匹配、元数据校验失败或尺寸异常时标记 `corrupt` 并阻止不安全复用；操作者核查后需显式重新规划并执行 `--repair-cache --allow-render`，引擎会将损坏缓存移入 `.quarantine/` 隔离留证，仅重画受影响帧。
- **中途失败与并发锁**：运行态持 `run.lock` 排他锁。本地渲染中途失败/中断后必须排查并显式传入 `--retry --allow-render` 才可续跑。

## 3. 两阶段可靠衔接与双授权隔离

v0.6 的 `flow.preflight` 会一次性预检所有步骤且 `patch.inputs` 立即读取目标 PNG。v0.7 采用显式**两阶段**设计，并保持原有手工 `frame_patches` 路线 100% 可用：

1. **阶段一（只读计划 → 渲染授权 → 不可变产物集）**：
   - `vibefilm render-plan request.json` 或 Flow 末步 `op: "render"`（仅只读，绝不调用渲染器）。
   - Flow 执行到 `render` 步时，未提供本机 `--allow-render` 会停在独立状态 `awaiting_render_approval`；即使传入 `--allow-patch` 也无法绕过。
   - 仅本机受信任 CLI/Python 显式传入 `--allow-render` / `allow_render=True` 后执行增量绘制，校验全部目标帧格式/尺寸/像素哈希，并原子发布只含本次获准帧的不可变目录 `.vibefilm/renders/sets/<artifact_set_id>/`（含 `manifest.json` 校验和）与运行回执 `receipt.json`。
2. **阶段二（独立 `patch` 预检 → 依赖新鲜度重验 → 合成授权 → 音画整片验收）**：
   - 独立的第二阶段 Flow 在 `patch` 步骤设置 `"render_set": "<artifact_set_id>"`（及有声片源必填的 `"audio_track": "mix"`）。
   - 引擎不仅独立重新校验 `render_set` 内的每一张 PNG、防多帧/缺帧/篡改/链接绕过与完整音轨覆盖，还按**严格新鲜度策略**核验产物集记录的全部声明依赖文件与项目 `render` 配置摘要（预检及音画验收后、修订片改名前复验；执行中保存工程配置也会要求重开计划）。一旦声明依赖发生变化，旧的阶段二 `patch` 批准立即失效，必须重新渲染并取得新授权；如确需合成历史产物快照，须在 `PatchStep` 中显式设置 `"allow_stale_render_set": true` 生成全新 `plan_id` 并重新确认。
   - Flow 停在 `awaiting_approval`（即使传入 `--allow-render` 也无法绕过），必须由本机再次显式授予 `--allow-patch` / `allow_patch=True`，才能编码独立 FFV1 + PCM16 Matroska 中间片并逐帧 RGB24、逐采样 PCM16 复核发布。手工 `frame_patches` 路线与已发布旧修订片的只读查看完全不受影响。
   - 单个 Flow 禁止同时包含 `render` 和 `patch`，从协议层杜绝授权混淆与跳过预检。

## 4. 可信宿主与裸装 CLI 两种开箱复现路线

- **可信 Python 宿主（Ridgeline 有声样片，需显式注册 `pillow-ridgeline`）**：

```sh
python examples/render_demo.py demo/render
```

该脚本在空目录从零生成 120 帧、25 fps、4.8 秒有声 `source.mkv`（48 kHz 双声道 `mix`，每声道 230,400 采样）与 `score.wav`（4 秒草稿，不可用于整片保声），不预生成任何 `patches/*.png`，并实测首轮冷缓存 **14** 帧 → 热缓存 **0** 帧 → 仅改夜景参数 **1** 帧（`#73`）。因为引擎禁止从 JSON 动态导入任意脚本，直接用裸 CLI 对 `demo/render` 执行 `render-plan` 会预期返回 `can_execute: false`（`unknown_adapter: pillow-ridgeline`）；重新打开宿主工程请使用可信 Python 注册表：

```python
from ridgeline_renderer import ridgeline_registry
from vibefilm.media import read_json
from vibefilm.workflow import Workflow

w = Workflow("demo/render/vibefilm.json", renderers=ridgeline_registry())
print(w.render_plan(read_json(w.root / "render.request.json"))["budget"])
```

- **裸装 CLI 开箱复现（内置 `pillow-slate`，无需自定义宿主代码）**：

```sh
python examples/slate_cli_demo.py demo/slate
vibefilm -p demo/slate/vibefilm.json renderers
vibefilm -p demo/slate/vibefilm.json render-plan demo/slate/render.request.json
vibefilm -p demo/slate/vibefilm.json render demo/slate/render.request.json --execute PLAN_ID --allow-render
vibefilm -p demo/slate/vibefilm.json render-status PLAN_ID
```

## 5. 外部渲染任务清单与整批原子 PNG 回收

针对外部渲染器（包括 `external-manifest` 以及接口预留的 `blender` / `remotion`）：

```sh
vibefilm -p project/vibefilm.json render-plan request.json
vibefilm -p project/vibefilm.json render-manifest request.json
# 外部渲染器按 manifest 中 tasks[].expected_file 在项目内独立子目录（如 external_out/）产出精确帧集合
vibefilm -p project/vibefilm.json render-ingest request.json --source external_out --execute PLAN_ID --allow-render
```

回收采用**两阶段整批原子校验**：先只读校验目录边界与全部目标帧（拒绝路径越界、符号链接、`.vibefilm` 内部目录、缺帧、多帧/越权帧、非 RGB 或尺寸不符），任一帧失败立即拒收并记录本次失败到 `state.json`（可通过 `render-status` 查到，不覆盖旧成功回执与旧产物集），**绝不写入任何缓存或产物集**。校验全通过后先更新独立外部缓存槽，再发布 `provenance="external_ingest"` 的产物集。外部写盘失败时可能保留部分已校验的外部缓存，但本次新产物集不会因缓存写入失败而发布；外部缓存不提供本机绘制输入。外部回收不会覆盖可信本机 `local` 绘制缓存。

## 6. 升级到 0.7.2

- **先留档，再重新规划**：保留旧片、工作区、配置和对应版本的引擎。不要搬用旧的计划 ID、返修单或批准记录。包括 rc3 在内，升级后请重新执行 `audit`，用当前版本生成返修单并预期首次冷缓存重画。`cache_schema: 2` 区分 `local` 和 `external_ingest`。
- **检查依赖**：声明依赖或 `render` 配置发生变化时，重新生成计划并确认。`allow_stale_render_set` 只允许针对同版本、已提交且与当前返修单匹配的旧快照重新预检；不能绕过回执校验、版本绑定或人工授权。
- **CLI `--repair-cache` 语义修复**：未显式传入 `--repair-cache` 时不再静默覆盖 `request.json` 中显式声明的 `"repair_cache": true`。
- **已有工作流**：保留 OTIO 导入、手工 `frame_patches`、`packet` 和离线审片。MCP 可以在本地生成审片材料，但不能批准渲染或合成。

## 7. 当前限制与后续方向

- **当前限制**：
  - `blender` 与 `remotion` 目前为 `interface_reserved` 标准化清单/回收契约，未内置或直接调用其本机可执行进程。
  - 增量优化节省的是目标帧重绘成本；阶段二仍需对整条中间片做无损解码、FFV1/PCM16 封装与全帧/全采样验收。
  - 暂不支持多分支调度、云端渲染/模型托管、多音轨同时封装交付或跨项目长期记忆。
- **下一版本（v0.8）建议**：
  - 在保持无 shell 注入前提下，为 Blender / Remotion 增加独立隔离的受控本地执行桥接器与真机测试。
  - 引入多音轨交付校验与可控有损交付编码的容差解释报告（保持无损母版零容差验收不变）。
  - 扩展镜头级依赖图追踪与跨版本审片批注的可解释对齐视图。

## 8. 中断、回执异常与跨版本重开

- `render-status` 显示运行中但进程已退出：核对计划和现场，确认没有活动写入者，再用原计划 `--retry`。回执与完成状态未共同提交前，不能把目录中的帧当作可合成产物。
- `--repair-cache` 重建的是可再生的帧缓存，不负责重建已提交的执行证据。如果提交记录存在但原始回执缺失或校验不符，保留工程和原始清单，从可信备份恢复该执行的原始回执，再检查状态。不要把后一次回执复制到前一次执行目录。
- 若接管期间清单或所有者发生变化，请等待当前写入结束，再检查状态并重试。已提交的批次不会因另一个计划重画了相同的帧而更换所有者。
- 旧版本的修订片、离线工作台和运行记录用于查阅。升级后重新 `audit`，使用新的返修单与渲染计划，再单独授权合成。历史 v1 布局没有完整的提交账本；同引擎版本下只能直接认定有凭据的末次成功批次，更早的批次需重新核验、渲染。
