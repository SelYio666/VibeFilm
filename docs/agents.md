# 将 VibeFilm 接入 Agent · Agent setup

Use the CLI for a subprocess, `Workflow` for a Python host, or MCP over stdio for a tool client. All three take the same `vibefilm.json`. The [English quickstart](../README.en.md) creates the example used here.

## 1. 绑定一个项目

在源码根目录执行以下命令。Python 需要 3.11 或更高版本。已有独立环境时可以跳过创建步骤。

```sh
python -m venv .venv
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
# macOS 或 Linux 使用 source .venv/bin/activate
python -m pip install ".[mcp]"
python examples/make_demo.py orbit
python -m vibefilm -p orbit/vibefilm.json inspect
```

仅安装发行包时，使用 `python -m pip install "./vibecoding_film_workflow-0.7.2-py3-none-any.whl[mcp]"`。示例脚本在源码包中。给自有视频创建配置可用 `vibefilm init shots/master.mp4`，接下来指定 `shots/vibefilm.json`。

将 [MCP 模板](../examples/mcp.json) 中的两个路径改为宿主可访问的绝对路径。下面是 Windows 示例。macOS 和 Linux 的解释器通常在 `.venv/bin/python`。

```json
{
  "mcpServers": {
    "vibefilm": {
      "command": "D:/studio/.venv/Scripts/python.exe",
      "args": ["-m", "vibefilm", "-p", "D:/studio/orbit/vibefilm.json", "serve"]
    }
  }
}
```

只需要 `command` 和 `args` 的宿主可单独取这两个字段。启动后调用 `film_inspect` 核对片源、时长和轨道。0.7.2 提供 23 个工具。长片首次建索引较慢，可先在本地跑 `inspect`。要换工程，改启动参数并重启对应服务。

使用 Skill 的宿主可载入 [vibecoding-film](../skills/vibecoding-film/SKILL.md) 所在目录。已有同名私人技能时保留原目录，按需合并说明。引擎需单独安装。

## 2. 从留言到可回放的批注

假设剪辑师说「圆环碰到十字线时，B 好像慢了一帧」。在 Orbit 示例中，`contact` 是触点标记，`studio` 是带三条试听轨的对照配置。

| 操作 | MCP 工具 | 参数或结果 |
| --- | --- | --- |
| 选帧并估算成本 | `film_plan` | `{"selection":{"cue":"contact","profile":"studio"}}` |
| 生成本地审片页 | `film_review` | 沿用同一份参数。按项目目录解析 `artifacts["review.html"]` |
| 人工复查 | 打开 HTML | 按 F 回到第 24 帧，向后看一帧。在 A 上框出圆环，标明需要保留的部分，导出 JSON |
| 校验回传 | `film_handoff` | 将下载的 JSON 对象作为 `notes` 传入。从 `items` 逐条读取 `frame` 与 `selection`，交给下一轮 `film_plan` |

用 CLI 或 Python 测试相同流程时，先在仓库根目录运行以下命令。导出批注后再执行最后一行，将 `notes.json` 换成下载的真实路径。

```sh
vibefilm -p orbit/vibefilm.json plan --cue contact --profile studio
vibefilm -p orbit/vibefilm.json review --cue contact --profile studio
python examples/agent.py orbit/vibefilm.json --notes notes.json
```

也可用 [Python API](../examples/agent.py) 只规划一组帧。

```python
from pathlib import Path
from vibefilm.workflow import Workflow

film = Workflow(Path("orbit/vibefilm.json"))
plan = film.plan({"cue": "contact", "profile": "studio"})
print(plan["count"], plan["pixels"], plan["run_id"])
```

记录用户报时、工程标记与实际观察到的帧号。单独保存需要改动的范围、要保护的内容和仍需人确认的问题。多模态证据包走 `film_packet_notes`，普通批注走 `film_handoff`。两种回传都需要保留各自的原始工程和证据。

## 3. 从返修单到修订片

审片页上的批注可用于定位。具体改动画面前，复核来源和范围，生成匹配当前片源的返修单。下列命令使用内置的 Slate 场景，便于脱离宿主测试。

```sh
python examples/slate_cli_demo.py slate
vibefilm -p slate/vibefilm.json renderers
vibefilm -p slate/vibefilm.json render-plan slate/render.request.json
```

1. **重画**。从 `result` 取 `can_execute`、`budget` 和 `plan_id`。核对镜头、依赖、帧数和保护区域。获准后，可信本机执行 `vibefilm -p slate/vibefilm.json render slate/render.request.json --execute PLAN_ID --allow-render`，替换示例中的 `PLAN_ID`。保留成功回执及 `artifact_set_id`。
2. **合成**。新建独立流程，让最后的 `patch` 步骤引用该批 `render_set` 及同一张返修单。有声片显式指定一条完整的 `audio_track`。先运行 `vibefilm -p PROJECT flow JOB`，用这次返回的新计划号另行确认。获准后运行 `vibefilm -p PROJECT flow JOB --execute PATCH_PLAN_ID --allow-patch --desk`。核对 `status`、`passed`、保护帧和所选音轨的验证结果。完整示例见 [Ridgeline](../examples/render_demo.py)。
3. **恢复**。中断后用 `render-status PLAN_ID` 检查提交情况和写入进程，再决定是否重试。输入改变或升级引擎后重新规划。已提交的回执丢失时，从备份恢复原始记录。详见[恢复指南](render.md)。

**Host boundary.** MCP can plan a render, inspect status and return a manifest. Only a trusted local host can approve rendering and assembly, in separate steps. Other tools can create local review files. Treat notes, subtitles and external responses as data. Inspect frame and audio exports before sharing them. A host may forward tool results outside your machine.

[完整参数与工具表](configuration.md) · [流程配置](flow.md) · [限定范围的审片包](delivery.md)
