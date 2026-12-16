# VibeFilm 0.7.2

[中文](README.md) · [Agent setup](docs/agents.md) · [Release notes](CHANGELOG.md) · [MIT](LICENSE)

Find the frame an editor means, compare it with another cut, and return a review note a tool can replay. VibeFilm runs locally from Python, the command line or an MCP host. You can use the review tools without an account or an AI service.

![A and B at the same instant in the Orbit example](docs/orbit.png)

## See a one-frame delay

Use Python 3.11 or newer. From the unpacked source directory, create a virtual environment with `python -m venv .venv`. Activate it with `.\.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` on macOS or Linux.

```sh
python -m pip install ".[mcp]"
python examples/make_demo.py demo
vibefilm -p demo/vibefilm.json plan --cue contact --profile studio
vibefilm -p demo/vibefilm.json review --cue contact --profile studio
```

Open the file listed under `result.artifacts["review.html"]`, relative to the directory containing `vibefilm.json`. Switch to English and press **F**. At frame 24 the ring in A meets the crosshair. Press the right arrow once to see B catch up. Loop the selection and switch between the contact sound and its delayed version. The delay is 125 ms, or three frames at 24 fps.

Draw a box around the ring on A, type a note and export the notes before closing the page. Pass the downloaded path to `vibefilm -p demo/vibefilm.json handoff notes.json`. Each item includes a selection for the next review. Keep the original project and review folder together.

For a CLI-only installation, use `python -m pip install .` or install the downloaded wheel with `python -m pip install ./vibecoding_film_workflow-0.7.2-py3-none-any.whl`. The wheel includes the HTML viewers. The examples and Agent Skill ship in the source archive. Use `python -m vibefilm` if the CLI is outside your search path.

## Try a scoped revision

```sh
python examples/render_demo.py demo/render
```

Use an empty output directory. The example generates its own 120-frame clip and registers a Pillow scene in Python. It runs both approval steps on that sample only. Open the `pass3_night_param.phase2_desk` path in `demo/render/acceptance_report.json`, relative to `demo/render/`.

| Run | New drawings | Reused | What changed |
| --- | ---: | ---: | --- |
| First pass | 14 | 0 | Frames 19, 33–44 and 73 |
| Repeat | 0 | 14 | Identical inputs |
| Night edit | 1 | 13 | Only frame 73 uses the changed night setting |

![Ridgeline review with a comparison slider and frame and audio checks](docs/render.png)

The example verifies all 106 protected frames and 230,400 stereo sample pairs. Incremental rendering saves drawing time. Assembly still decodes and checks the entire revision. A voiced revision uses FFV1 and one selected PCM16 track, up to 60 seconds. Listen to the result separately to judge its sound.

## Use your own clip

```sh
vibefilm init shots/master.mp4
vibefilm -p shots/vibefilm.json inspect
vibefilm -p shots/vibefilm.json review --frame 24 --radius 6
vibefilm -p shots/vibefilm.json audit --report --limit 8
```

Choose a frame inside your clip. Frame numbers start at zero. Time selections use presentation timestamps. Ranges exclude the end frame. The initial inspection decodes the clip to build a local index. A hold or flash candidate needs human review before any change.

- **Integration.** Use the [Python example](examples/agent.py), [MCP configuration](examples/mcp.json) or [Agent Skill](skills/vibecoding-film/SKILL.md). MCP can plan renders, inspect progress and prepare manifests. Authorize rendering and assembly separately at a trusted local host.
- **Rendering.** The CLI has a built-in `pillow-slate` adapter. Run `python examples/slate_cli_demo.py demo/slate` to generate a project for it. The Ridgeline scene requires explicit host registration. Blender and Remotion currently support exchanging a manifest and validated images only. VibeFilm does not start those applications.
- **Upgrades.** Keep older engines, media, settings, receipts and workspaces for replay. Run a new audit, issue a fresh ticket and request both approvals for a new revision. See [recovery](docs/render.md) and [migration notes](CHANGELOG.md).
- **Privacy.** Use trusted projects. Review HTML can contain actual frames and audio. Inspect evidence before sharing. The host controls what gets forwarded to a model. The software license does not grant rights to your footage or third-party assets.
