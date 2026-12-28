---
kind: upgrade-guide
description: Steward real console recordings put timestamps first in directory names and replace separate WAM clips with frame ranges in full-turn videos.
---

# Read WAM segments from full-turn videos

English | [中文](guide.zh.md)

## Change

New recording directories use `YYYYMMDD-HHMMSS-ffffff_<instruction>` so names sort by local start time. Previously the timestamp followed the instruction. The recorder leaves existing directories in place.

The real console previously saved one MP4 per camera for every WAM attempt in addition to the full turn. New recordings keep only the full-turn MP4s. Readers that expect a separate file in `wam[].cameras[cam].file` must use the segment index.

## Migration

1. Find `recordings/*/turn-*.json` regardless of directory name. Use `started_at` to order mixed archives. Select the operation by `operation_id`. For each camera, check `recording_errors` and read the camera entry under that operation. An absent video link indicates missing footage.
2. For `source_file`, decode that full-turn MP4 in presentation order. Skip `start_frame` frames and take `frames` frames. For an older entry with `file`, read that clip directly.
3. Check the extracted frame count and compare the first and last source timestamps with `first_ms` and `last_ms`. The Markdown links include time ranges for compatible players.
