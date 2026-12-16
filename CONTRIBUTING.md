# Contributing

Python 3.11+ · Use a virtual environment. From the repository root:

```sh
python -m pip install -e ".[dev,mcp]"
python tools/export_schemas.py
ruff check .
ruff format --check .
python -m pytest -q
python -m build --wheel
```

- Add a small deterministic regression case for time mapping, image selection or transport changes. Use the original geometric generator in `examples/`, not real footage. `tests/test_mcp.py` starts a local stdio client and server; without the extra it skips. The browser is not required for pytest.
- Manual viewer check: generate the demo; export `--cue contact --profile studio`; disconnect the browser from the network. Test desktop and narrow layouts, switching languages and A/B, pressing arrows and F, jumping to #24 and trying an absent frame. Enable the heatmap and draw a box on A. While looping, change tracks without moving the playhead. Compare the hit with the 125 ms delay. Pause at #24, type a note, download the JSON and run `handoff`. Confirm the frame, track, box and changed fraction. Keep path and metadata changes out of screenshots.
- Audit check: run `python examples/repair_demo.py demo/ridge`, open its report offline and try filters, zoom, A/B and marks. Export all three ranges, then one range. Verify the full ticket passes and the partial one flags out-of-scope changes.
- Delivery check: `python examples/flow_demo.py demo/delivery --voiced`. Inspect the final audio digest, verify that the unselected score is absent from the packet, play the packet at half speed offline, then export and validate a `packet-notes` reply against this project.
- Keep validation in `spec.py`, frame math in `media.py`, export and cost policies in `workflow.py`, and transports thin. If the wire format changes, update the protocol docs, schemas and version policy together. Never use shell commands from project metadata. When filing a bug, include `doctor`, a synthetic reproduction and expected vs actual frame numbers, not private files.

## Wheel check

In a disposable test environment with development dependencies, build a single wheel under `dist/` and generate the Orbit example with `python examples/make_demo.py demo`. Then run `python tools/check_wheel.py`. This replaces the package in the active environment with that wheel, runs the recovery suites from a temporary directory and checks a batch plan against the example.

## Release checklist

1. Check the package/repository name and intended license. Ensure you have rights to publish every file, including screenshots, and check third-party codec or model terms separately. Do not redistribute dependencies or weights by default.
2. Stage **only this source directory**, inspect `git status --short` and `git diff --cached --stat`. Verify absence of private project data, paths, local credentials, environments and runtime caches. `.gitignore` is not a substitute for inspection.
3. Align the version in `pyproject.toml` and `src/vibefilm/__init__.py`. Build a wheel; test it outside the checkout. Check the packaged HTML, sample CLI, MCP handshake and batch plan on Windows and Linux. Wait for the target CI jobs before tagging a public release.
4. Publish the source and approved checksums through the maintainer's own account. Use the original generated example for the release demo. Publishing is never part of running the workflow.
