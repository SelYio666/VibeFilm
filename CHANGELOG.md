# VibeFilm 更新记录 · Changelog

## 0.7.2 · 2026-12-16

自 [v0.1.0](https://github.com/SelYio666/VibeFilm/releases/tag/v0.1.0) 以来的首个公开更新。0.2 至 0.6 为开发阶段，0.7.0、0.7.1 和 0.7.2rc1–rc3 为本次发布前的迭代。

| 工作环节 | 新增能力 | 使用说明 |
| --- | --- | --- |
| 复查画面和声音 | 在同一位置切换音轨，框选画面，查看差异图，导出带区域和轨道的批注 | [音画审片](docs/studio.md) |
| 定位到镜头 | 筛查近黑、持帧和闪跳，按镜头表或单视频轨 OTIO 反查源帧 | [画面检查](docs/audit.md) |
| 核对声音 | 区分缺失、低电平和采样突变，比较两轨时差，检查允许范围外的 PCM 变化 | [声音检查](docs/sound.md) |
| 交接与续跑 | 编辑串行流程，从已验证的检查点恢复，按范围打包帧图、声音和批注 | [工作流](docs/flow.md) · [审片包](docs/delivery.md) |
| 生成修订片 | 按镜头依赖重画，复用未变帧，单独批准合成，验证保护帧和选定音轨 | [渲染与恢复](docs/render.md) |

### 已修复

- 外部图片先整批校验。本地重画与外部回收各自保存缓存，拒收一批图片后可以继续使用此前已核验的画面。
- 重跑同一计划会保留各次执行的回执。进程在写入期间退出，未提交的批次不会进入可合成列表。成功提交后中断，已交付的文件仍保留。
- 修复缓存时会检查提交记录和当前写入者。已经提交但回执损坏的批次需要恢复原始证据。其他计划无法通过旧锁改写新的记录。

### 迁移

先备份旧工程及对应版本的引擎。历史修订片和静态工作台可继续查看。新合成从 `audit` 重新开始，用新返修单、渲染计划和合成计划分别确认。首次渲染按冷缓存安排预算。保留旧环境用于回放旧批注。

### English summary

This release combines synchronized A/B review, shot mapping, scoped audio checks, resumable workflows and incremental Pillow rendering. Local and imported images use separate caches. Each render has its own receipt. After an interruption, check the original plan before retrying. Keep older projects for inspection and generate fresh tickets for new work. See the [English quickstart](README.en.md) for a reproducible example.

## 0.1.0 · 2026-12-15

首次公开发布。支持按帧、时间码和字幕定位，离线对照、批注回传及 CLI、Python 和 MCP 接入。
