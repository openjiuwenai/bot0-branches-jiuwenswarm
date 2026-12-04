# B_14 已有会话附件物化绕过配额门禁

## 元信息

| 项 | 值 |
|---|---|
| 类型 | bugfix |
| 归档日期 | 2026-12-04 |
| 模块 | server/runtime |
| 关联 issue | GitCode #7786 |
| 影响范围 | 企业版 `chat.send` 携带 URL 附件的物化链路（`_materialize_enterprise_attachments`） |
| 状态 | 已修复 |

## 现象

客户环境：工作空间配额满额（block）后，新建会话被正确拒绝，但已有会话仍可
继续上传附件，用量持续增长，配额失去封顶作用。

## 定位证据

- 新会话侧行为正确：`session.create` 写会话元数据走 `check_workspace_write`
  写门禁，满额拒绝（`handlers/bootstrap.py`）。
- 已有会话侧缺口：附件物化（`agent_adapter/interface.py`
  `_materialize_enterprise_attachments`）前仅有 `check_workspace_command_tool()`
  一道检查，该检查读 agentserver 进程内用量缓存——冷缓存按 0 计，多 Pod 缓存
  各自独立，满额状态下「时拦时放」；物化到 `uploads/` 的文件写入本身无门禁。
- 性能问题并存：该检查经 `resolve_effective_quota()` 默认
  `sync_on_near_limit=True`，缓存已处于 warn/block 时会对整个租户根做同步
  全量目录统计，网络文件系统上为 30 秒级，近限状态下每条带附件的消息都会卡顿。

## 根因

附件物化是独立于写文件工具链路的写入面，其前置检查依赖进程内缓存（冷热
不一致）且在近限时触发全量目录统计；缺少一个既可靠又不做目录统计的用量来源。

## 修复决策

新增 `server/runtime/workspace/usage_gate.py`：

- `fetch_workspace_usage_bytes`：按身份三元组读库内 `workspace_quota_usage`
  最近一次统计上报值（后台统计任务持续刷新、所有实例共享，单次索引查询）；
- `check_workspace_materialize_quota`：登记租户活跃根（后台统计任务据此
  周期刷新库内用量，纯内存登记无 I/O）；用量取「库内值」（按 user_id + bot_id
  查询，精确 group_id 三元组命中优先、否则取最大值）与「本进程缓存值」的较大
  者，经 `check_workspace_write(used_bytes=…)` 纯计算路径判定——给定的用量值
  不触发任何目录统计；附件自带 `size` 字段时（前端上传返回
  `{url,name,size}`）把**本次仍需下载**条目的字节数合计计入预检（已带本地
  有效路径的不计入，避免重复判超限），可在下载前拒绝超额请求；
- `_materialize_enterprise_attachments` 改用上述门禁，替换原
  `check_workspace_command_tool()` 调用；租户根从工作区目录显式推导（流式
  入口调用时尚未绑定请求上下文）；流式入口对满额异常与非流式入口一致地
  转换为 `chat.error` 结构化错误事件。

- 库内无记录且缓存为冷时按未满处理（尚未统计过的空间不应被拦）；
- 拒绝的替代方案：直接沿用进程缓存门禁（多 Pod 行为不一致）；物化后补
  记账（满额判定滞后、下载已完成浪费带宽）。

## 验证

- 单测：`tests/unit_tests/server/runtime/test_usage_gate.py`（满额拒 / 未满
  放行 / 附件字节数超限拒 / 库内无记录回退进程缓存 / 无数据放行 / 特性关闭
  不查库 / 大小字段合计），全部用例断言全程不触发目录统计。
- 验证环境实测见 issue #7786 评论区。
