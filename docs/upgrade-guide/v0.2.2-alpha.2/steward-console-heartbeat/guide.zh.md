---
kind: upgrade-guide
description: Steward 真机控制台要求发起任务的页面在执行期间持续发送心跳。
---

# 任务期间保持 Steward 真机控制台开启

[English](guide.md) | 中文

## 变更

以前客户端可以只向 `/api/chat` 提交 `text` 后断开。现在发起任务的真机控制台页签必须保持在线。关闭、刷新页签或心跳超时都会请求取消任务。取消请求无法证明机器人已停稳。

## 迁移

1. 提交任务前重新加载 `/console`，保持该页签开启直至任务结束。
2. 自定义控制台提交 `text` 时同时发送 `/api/state` 中的当前 `generation` 和每次随机生成的 32 位小写十六进制 `owner`。每秒向 `/api/chat/heartbeat` 提交同一个 `owner`，页面关闭时将其提交到 `/api/chat/leave`。
3. 禁用动作后，验证只读请求能够提交，在执行期间关闭页签并确认清理后 `agent.busy` 变为假。重新打开页面不会恢复任务。
