"""DevInstance 生命周期编排 (DDB-only)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status

from app.adapters.ddb import tables as _tables
from app.adapters.k8s import K8sAPIError, K8sClient
from app.core.i18n import t
from app.core.logging import get_logger
from app.repositories import resource_index as ri_repo

from ..api.schemas import DevInstanceUpdate
from ..persistence import crud

logger = get_logger(__name__)


async def sync_from_k8s(
    db: Any,
    k8s: K8sClient,
    instance: dict[str, Any],
    *,
    persist: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """§7.2 解析 status.conditions → phase. 失败不阻塞.

    persist=False 时不写 DDB · 列表场景 (N 行高频读) 用, 避免每次 list 都触发
    N 次 DDB write + GSI 更新. 详情/lifecycle 操作仍 persist=True 保证状态落库.
    """
    del db
    conditions: list[dict[str, Any]] = []
    try:
        ws_cr = await k8s.get_workspace(
            instance["k8s_namespace"], instance["k8s_workspace_name"]
        )
    except K8sAPIError as exc:
        if "404" in exc.code:
            instance["phase"] = "Terminating"
            instance["last_sync_at"] = datetime.now(UTC).isoformat()
            if persist:
                await crud.update(None, instance)
            return instance, []
        logger.info(
            "dev_instance.sync.k8s_err",
            id=str(instance.get("id")),
            code=exc.code,
            msg=exc.message,
        )
        return instance, []

    conditions = (ws_cr.get("status") or {}).get("conditions") or []

    # phase 原始值: 所有 status==True 的 condition type 用 "/" 拼接 (与 informer 同源)。
    # 不再归一 (去 derive_devinstance_phase + 去"主容器 ready 提成 Running"兜底):
    # 运行中原始 phase = 含 "Available"; 就绪兜底场景由代理 gate 负向放行 + pod-IP 检查把守。
    true_conds = [c for c in conditions if c.get("status") == "True"]
    phase = "/".join(c.get("type") for c in true_conds if c.get("type"))
    by_type = {c.get("type"): c for c in conditions}
    started = (by_type.get("Available") or {}).get("lastTransitionTime")

    # kueue_status (生命周期三态 queued/started/finished) 现由 informer 写
    # (derive_dev_kueue_status), sync 不再计算 — 见 KS-1~6。

    instance["phase"] = phase
    if "Stopped" in phase:
        instance["ssm_managed_id"] = None
        instance["started_at"] = None
    elif "Available" in phase and not instance.get("started_at"):
        instance["started_at"] = started or datetime.now(UTC).isoformat()

    instance["access_url"] = (ws_cr.get("status") or {}).get("accessURL")

    latest = conditions[-1] if conditions else {}
    instance["last_condition_message"] = latest.get("message")
    instance["last_sync_at"] = datetime.now(UTC).isoformat()

    if persist:
        await crud.update(None, instance)
    return instance, conditions


async def stop_flow(
    db: Any, k8s: K8sClient, id_: Any, user: dict[str, Any] | None = None
) -> dict[str, Any]:
    del db
    row = await _get_or_404(None, id_)
    await _assert_can_operate(row, user)
    try:
        await k8s.patch_workspace(
            row["k8s_namespace"],
            row["k8s_workspace_name"],
            {"spec": {"desiredStatus": "Stopped"}},
        )
    except K8sAPIError as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"k8s patch failed: {exc.message}",
        ) from exc

    # directSSH: 无 SSM mi 需注销 (连接靠固定 DNS)。老数据可能残留 mi, 顺手清掉。
    old_mi = row.get("ssm_managed_id")
    if old_mi:
        from app.adapters.aws.ssm import deregister_managed_instance
        await deregister_managed_instance(old_mi)

    row["desired_status"] = "Stopped"
    row["stopped_at"] = datetime.now(UTC).isoformat()
    row["ssm_managed_id"] = None
    row["started_at"] = None
    await crud.update(None, row)
    await audit_devinstance(row, user, "devinstance.stop")
    return row


async def start_flow(
    db: Any, k8s: K8sClient, id_: Any, user: dict[str, Any] | None = None
) -> dict[str, Any]:
    del db
    row = await _get_or_404(None, id_)
    await _assert_can_operate(row, user)
    try:
        await k8s.patch_workspace(
            row["k8s_namespace"],
            row["k8s_workspace_name"],
            {"spec": {"desiredStatus": "Running"}},
        )
    except K8sAPIError as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"k8s patch failed: {exc.message}",
        ) from exc
    row["desired_status"] = "Running"
    await crud.update(None, row)
    await audit_devinstance(row, user, "devinstance.start")

    # directSSH: pod 重新起来后 addon 自动重建 ssh-<name> Service + external-dns
    # 同步 DNS, 固定 DNS 名停启不变, 平台无需做任何注册。
    return row


async def delete_flow(
    db: Any, k8s: K8sClient, id_: Any, user: dict[str, Any] | None = None
) -> None:
    del db
    row = await _get_or_404(None, id_)
    await _assert_can_operate(row, user)
    try:
        await k8s.delete_workspace(
            row["k8s_namespace"], row["k8s_workspace_name"]
        )
    except K8sAPIError as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"k8s delete failed: {exc.message}",
        ) from exc

    # 顺手清 SSM managed instance 条目 (mi-xxx) · 防累积占 advanced tier 配额.
    # K8s 删 Workspace → spaces operator 销毁 Pod → sidecar 容器消失, 但
    # SSM service-side mi-xxx 注册条目仍在 (PingStatus 变 ConnectionLost).
    # 不主动清, mi-xxx 累积没人收 → SSM 配额耗尽 / Console 一堆历史脏数据.
    mi = row.get("ssm_managed_id")
    if mi:
        from app.adapters.aws.ssm import deregister_managed_instance
        await deregister_managed_instance(mi)

    # 软删 DDB 行 (打 deleted_at), 不硬删 — 列表过滤, 审计可查; informer 收 DELETED
    # 再 mark_deleted 幂等。此处先打标避免 worker 没跑时孤儿行。(照训练范本)
    await ri_repo.mark_deleted(
        row["workspace_id"], _tables.RESOURCE_TYPE_DEV, row["id"]
    )
    # 级联清分享记录 (best-effort, 失败不阻塞删除)。
    try:
        from app.repositories import resource_shares as shares_repo
        await shares_repo.delete_by_resource(
            row["workspace_id"], _tables.RESOURCE_TYPE_DEV, row["id"]
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "dev_instance.delete.share_cleanup_fail",
            id=str(id_), err=str(exc),
        )
    logger.info(
        "dev_instance.delete.ok",
        id=str(id_),
        k8s_name=row["k8s_workspace_name"],
        mi=mi,
    )
    await audit_devinstance(row, user, "devinstance.delete")


async def update_flow(
    db: Any, k8s: K8sClient, id_: Any, payload: DevInstanceUpdate
) -> dict[str, Any]:
    del db, k8s
    row = await _get_or_404(None, id_)
    return await crud.update(
        None,
        row,
        display_name=payload.display_name,
        description=payload.description,
        env=payload.env,
    )


async def _get_or_404(db: Any, id_: Any) -> dict[str, Any]:
    del db
    row = await crud.get(None, id_)
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"dev instance not found: {id_}"
        )
    return row


async def audit_devinstance(
    row: dict[str, Any],
    user: dict[str, Any] | None,
    operation: str,
    *,
    status_: str = "succeeded",
) -> None:
    """写一条开发机操作审计 (append-only, 失败不阻塞主流程)。

    operation: devinstance.create / .delete / .stop / .start
    scope_key 挂在所属 workspace 下 (admin 按 ws 查得到)。
    """
    from app.repositories import audit_log as audit_repo

    actor = user or {}
    actor_username = str(
        actor.get("username") or actor.get("user_id") or actor.get("id") or ""
    )
    try:
        await audit_repo.append(
            scope_key=_tables.scope_key_workspace(str(row.get("workspace_id") or "")),
            actor_user_id=actor_username,
            actor_role="platform-admin" if actor.get("is_admin") else "member",
            operation=operation,
            target_type="dev_instance",
            target_id=str(row.get("id") or ""),
            status=status_,
            metadata={
                "display_name": row.get("display_name") or "",
                "creator": row.get("creator_user_id") or "",
                "actor_email": actor.get("email") or "",
                "actor_display_name": actor.get("display_name") or "",
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("dev_instance.audit_fail", op=operation,
                       id=str(row.get("id") or ""), err=str(exc))


async def _assert_can_operate(
    row: dict[str, Any], user: dict[str, Any] | None
) -> None:
    """开发机 stop/start/delete 的操作权限闸:
    creator 本人 OR ws 管理员 OR 平台超管 才放行, 否则 403。

    user=None 时跳过 (informer/worker 内部调用, 无用户上下文)。
    """
    if user is None:
        return
    username = str(
        user.get("user_id") or user.get("username") or user.get("id") or ""
    )
    if username and username == str(row.get("creator_user_id") or ""):
        return
    from app.core.security import is_ws_admin
    if await is_ws_admin(str(row.get("workspace_id") or ""), user):
        return
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        t("devinstance.forbidden_operate"),
    )


async def _assert_is_creator(
    row: dict[str, Any], user: dict[str, Any] | None
) -> None:
    """改规格专用: 仅创建者本人放行, 否则 403。

    比 _assert_can_operate 更严 — ws 管理员、平台超管都不行 (改规格会重建 Pod、
    改资源账单, 只让本人决定)。user=None 时跳过 (worker 内部调用, 无用户上下文)。
    """
    if user is None:
        return
    username = str(
        user.get("user_id") or user.get("username") or user.get("id") or ""
    )
    if username and username == str(row.get("creator_user_id") or ""):
        return
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        t("devinstance.forbidden_resize"),
    )
