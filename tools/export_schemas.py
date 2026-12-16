"""Regenerate the editor-friendly, structural schemas from the installed project."""

import json
from pathlib import Path

from vibefilm.spec import (
    Batch,
    Flow,
    Notes,
    Packet,
    PacketNotes,
    Project,
    RenderManifest,
    RenderRequest,
    Repair,
    Selection,
    SoundTicket,
)


def generate():
    folder = Path(__file__).resolve().parents[1] / "schemas"
    folder.mkdir(exist_ok=True)
    for model in [
        Project,
        Repair,
        Selection,
        Notes,
        Batch,
        SoundTicket,
        Flow,
        Packet,
        PacketNotes,
        RenderRequest,
        RenderManifest,
    ]:
        doc = model.model_json_schema()
        doc["$schema"] = "https://json-schema.org/draft/2020-12/schema"
        (folder / (model.__name__.lower() + ".schema.json")).write_text(
            json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
        )


if __name__ == "__main__":
    generate()
