---
kind: upgrade-guide
description: Steward real console chat requests require an owner heartbeat for the duration of each task.
---

# Keep the Steward real console open during a task

English | [中文](guide.zh.md)

## Change

Earlier clients could post only `text` to `/api/chat` and disconnect. The real console now requires the submitting tab to stay online. Closing or reloading that tab cancels the task. A missing heartbeat also requests cancellation. Stopping does not confirm that the robot has come to rest.

## Migration

1. Reload `/console` before submitting a task. Keep that tab open until the task ends.
2. For a custom console, send the current `generation` from `/api/state` and a fresh random 32-character lowercase hexadecimal `owner` with `text`. Post the same `owner` to `/api/chat/heartbeat` every second and to `/api/chat/leave` when the tab closes.
3. With actuation disabled, check that a read-only request is accepted and that closing its tab during execution clears `agent.busy` after cleanup. Reopening the page does not resume work.
