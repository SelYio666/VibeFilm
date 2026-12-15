# From a creative brief to a reviewable shot

Use this route for directing, code-driven film production and revisions. The VibeFilm engine examines exported clips. Rendering and editing belong to the host project; discover its actual commands and assets rather than inventing an API.

## 1. Scope the shot

Identify the viewer, the change they must notice, the delivery format and the material the user has supplied or approved. For an existing project, locate the selected master and the corresponding editable scene. Record the relationship between the shot clock and the final edit. A scene may be trimmed, retimed, repeated or nested: never assume scene frame 0 is delivery frame 0.

Keep a small shot record with `shot_id`, intent, source/version, local and final `[start,end)` ranges, visible action beats, camera, foreground and background, dialogue/audio cues, caption safe area, constraints and acceptance test. If the cut is not yet locked, use named beats instead of invented frame numbers. Use project cues for the relevant **rendered** positions; the full shot record is a production document, not extra keys in the VibeFilm config.

## 2. Test the hardest moment first

- **Performance:** sketch the state before, the trigger, first visible reaction, contact and recovery. For a handoff, the giver must release after the receiver supports the object. Check wrist, gaze and contact on consecutive frames with the camera fixed. A push-in is not evidence of a hand moving.
- **Camera:** decide what the audience can know before and after the move. Try a locked frame, then one motivated move. For a reverse angle, check eyelines, screen direction and silhouette continuity before adding transitions.
- **Art and copy:** check the composition in grayscale at the intended viewing size. Keep the key gesture off the subtitle area. Turn captions off to see whether the action reads. Add text only where it changes the interpretation or preserves needed information.
- **Explanatory animation:** isolate the variable that changes. Distinguish measurements, interpretation and illustrative geometry. Pause on the end state and check whether a viewer can reconstruct the cause.

For a new piece, render a short test with the existing host's tooling. For a revision, change one variable per A/B comparison. Keep a version that can be restored. Do not start a full rerender to settle an issue that a small contiguous export can resolve.

## 3. Check and hand off

1. Choose contiguous frames across the trigger and two protected points outside the change. Check a contact sheet for spatial continuity and the actual moving clip for rhythm. If the medium is intentionally still, judge framing, edit and sound instead of imposing character animation.
2. In a multi-shot piece, review the last identifiable action of the previous shot and the first response of the next. Compare character scale, pose, direction of motion, palette and sound continuity. Keep supplied footage, author interpretation and proposed additions separate in reports.
3. After approval, use the host's actual render/export path. Deliver the agreed master, editable source or edit instructions, a concise version note and the exact scope of checks. Verify preserved tracks independently; a successful render is not an acceptance test.

Example issue: `handoff-02 · source hash + #119–#123 · cup floats for two frames after release · delay release until the second hand makes contact · preserve camera and dialogue · verify frames and real-time playback`.
