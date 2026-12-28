---
kind: upgrade-guide
description: Steward 真机控制台将时间戳移到录制目录名开头，并用全程视频中的帧范围替代独立的 WAM 分段文件。
---

# 从全程视频读取 WAM 片段

[English](guide.md) | 中文

## 变更

新录制目录名采用 `YYYYMMDD-HHMMSS-ffffff_<指令>`，按名称即可按本地开始时间排序。旧格式的时间戳位于指令之后。录制程序不会自动重命名已有目录。

真机控制台以前在录制全程视频的同时为每次 WAM 操作的每路相机另存 MP4。新录制只保存全程 MP4。原先从 `wam[].cameras[cam].file` 读取独立文件的程序需改用片段索引。

## 迁移

1. 用 `recordings/*/turn-*.json` 查找两种格式的录制，混合存放时按 `started_at` 排序。按 `operation_id` 选择操作，逐路检查 `recording_errors` 和该操作下的相机记录。没有视频链接表示缺少可用画面。
2. 如果有 `source_file`，按显示顺序解码该全程 MP4，跳过 `start_frame` 帧后读取 `frames` 帧。旧记录有 `file` 时直接读取对应分段文件。
3. 核对提取帧数，并将源视频首末帧时间戳与 `first_ms`、`last_ms` 比对。支持时间片段的播放器可使用 Markdown 中带时间范围的链接。
