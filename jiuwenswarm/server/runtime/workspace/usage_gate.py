# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""企业附件物化前的配额门禁：读库内新鲜用量判定，不做全量目录统计。"""

from __future__ import annotations

import logging
from pathlib import Path

from jiuwenswarm.common.workspace.quota import (
    WORKSPACE_QUOTA_EXCEEDED,
    QuotaGateDecision,
    WorkspaceQuotaExceeded,
    check_workspace_write,
    get_cached_used,
    is_workspace_quota_enabled,
    mark_usage_active,
    resolve_effective_quota,
    resolve_tenant_root,
)

logger = logging.getLogger(__name__)


async def fetch_workspace_usage_bytes(
    *,
    user_id: str = "",
    group_id: str = "",
    bot_id: str = "",
) -> int | None:
    """读取库内最近一次统计上报的用量；未装配或无记录返回 ``None``。

    按 user_id + bot_id 查询：身份中的 group_id 可有可无，精确三元组
    命中优先，否则取同用户同 Bot 各记录中的最大值（封顶取大更安全）。
    """
    uid = str(user_id or "").strip()
    gid = str(group_id or "").strip()
    bid = str(bot_id or "").strip()
    if not uid or not bid:
        return None
    try:
        from jiuwenswarm.server.runtime.enterprise_config import db_queries

        rows = await db_queries.list_records(
            "workspace_quota_usage",
            filters={"user_id": uid, "bot_id": bid},
        )
    except Exception:  # noqa: BLE001
        logger.warning("[workspace.quota] read usage cache failed", exc_info=True)
        return None
    best: int | None = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            value = max(0, int(row.get("used_bytes") or 0))
        except (TypeError, ValueError):
            continue
        if gid and str(row.get("group_id") or "").strip() == gid:
            return value
        if best is None or value > best:
            best = value
    return best


async def check_workspace_materialize_quota(
    *,
    additional_bytes: int = 0,
    tenant_root: Path | str | None = None,
    user_id: str = "",
    group_id: str = "",
    bot_id: str = "",
) -> None:
    """附件物化前的配额检查。

    用量取「库内最近一次统计上报值」与「本进程缓存值」的较大者：库内
    记录由后台统计任务持续刷新且所有实例共享，进程缓存的冷热不影响
    判定结果。给定的用量值直接参与满额判定，全程不做目录统计——物化
    发生在消息处理路径上，任何全量统计都会拖慢带附件的消息。

    库内无记录且缓存为冷时按未满处理（尚未统计过的空间不应被拦）。
    已满额，或计入附件字节数后将超过上限的，抛 ``WorkspaceQuotaExceeded``。
    """
    if not is_workspace_quota_enabled():
        return
    root = resolve_tenant_root(tenant_root)
    # 登记活跃根，后台统计任务据此周期刷新库内用量（纯内存登记，无 I/O）。
    mark_usage_active(root, user_id=user_id, group_id=group_id, bot_id=bot_id)
    used = await fetch_workspace_usage_bytes(
        user_id=user_id,
        group_id=group_id,
        bot_id=bot_id,
    )
    cached = get_cached_used(root)
    if used is None or cached > used:
        used = cached
    # 已满额时无论本次字节多少都拒绝；附件大小字段缺失（0 字节）不豁免。
    snap = resolve_effective_quota(
        used_bytes=used,
        tenant_root=root,
        user_id=user_id,
        group_id=group_id,
        bot_id=bot_id,
    )
    if snap.status == "block":
        raise WorkspaceQuotaExceeded(
            decision=QuotaGateDecision(
                allowed=False,
                status=snap.status,
                detail=WORKSPACE_QUOTA_EXCEEDED,
                snapshot=snap,
            )
        )
    # 附件大小字段存在时，把待下载字节数计入超限判定。
    check_workspace_write(
        additional_bytes=additional_bytes,
        tenant_root=root,
        user_id=user_id,
        group_id=group_id,
        bot_id=bot_id,
        used_bytes=used,
    )
