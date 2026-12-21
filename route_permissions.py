"""控制台 Web API 的集中权限声明（结构治理 E1/E3）。

本模块只声明现状，不执行鉴权、不改变任何路由行为：
* 所有控制台路由均由宿主 AstrBot Dashboard 登录会话保护（匿名请求由宿主拦截；
  前提是宿主将插件路由挂载在受 JWT 保护的路径下）；
* 部分敏感处理器额外调用 ``PageApi._require_dev`` 校验开发者令牌
  （JSON body 的 ``dev_token`` 或 ``X-Dev-Token`` 请求头）；
* 插件侧当前不做额外的管理员/角色校验，因此没有 ``admin`` 级声明；
  如未来需要按角色收紧，应在此登记并在注册层统一校验。

``WEB_API_PERMISSIONS`` 以 ``PageApi`` 处理器方法名为键，与 ``main.py``
中 37 条路由一一对应；``tests/test_route_permissions.py`` 锁定覆盖率、
开发者令牌路由集合以及 ``rag_repair_kinds`` 仅依赖 Dashboard 会话的现状。
"""

from __future__ import annotations

from collections.abc import Sequence

AUTH_DASHBOARD_SESSION = "dashboard_session"
AUTH_DEV_TOKEN = "dev_token"

_SESSION_ONLY: tuple[str, ...] = (AUTH_DASHBOARD_SESSION,)
_SESSION_AND_DEV: tuple[str, ...] = (AUTH_DASHBOARD_SESSION, AUTH_DEV_TOKEN)

# 处理器名 -> 所需权限维度。顺序与 main._register_web_apis 的路由顺序一致，
# 便于人工核对；注册层不依赖此顺序，而以 handler.__name__ 查表。
WEB_API_PERMISSIONS: dict[str, tuple[str, ...]] = {
    # 概览 / 全局配置 / 群配置 / 引导 / 界面偏好
    "overview": _SESSION_ONLY,
    "get_config": _SESSION_ONLY,
    "save_config": _SESSION_ONLY,
    "list_groups": _SESSION_ONLY,
    "get_group": _SESSION_ONLY,
    "save_group": _SESSION_ONLY,
    "reset_group": _SESSION_ONLY,
    "get_tour_state": _SESSION_ONLY,
    "mark_tour_seen": _SESSION_ONLY,
    "get_ui_prefs": _SESSION_ONLY,
    "save_ui_prefs": _SESSION_ONLY,
    # 记忆读取与操作（除 cleanup/selftest 外仅 Dashboard 会话）
    "rag_stats": _SESSION_ONLY,
    "rag_list": _SESSION_ONLY,
    "rag_trace": _SESSION_AND_DEV,
    "rag_debug": _SESSION_AND_DEV,
    "rag_detail": _SESSION_ONLY,
    "rag_delete": _SESSION_ONLY,
    "rag_archive": _SESSION_ONLY,
    "rag_unarchive": _SESSION_ONLY,
    "rag_purge": _SESSION_ONLY,
    "rag_restore": _SESSION_ONLY,
    "prompt_preview": _SESSION_AND_DEV,
    "rag_repair_kinds": _SESSION_ONLY,
    "rag_set_kind": _SESSION_ONLY,
    "rag_cleanup": _SESSION_AND_DEV,
    "rag_selftest": _SESSION_AND_DEV,
    # 开发者模式：登录/登出本身不要求有效令牌，提示词读写要求令牌
    "dev_login": _SESSION_ONLY,
    "dev_logout": _SESSION_ONLY,
    "dev_prompts": _SESSION_AND_DEV,
    "dev_prompts_save": _SESSION_AND_DEV,
    # 自动记忆 / 屏蔽
    "memory_auto": _SESSION_ONLY,
    "memory_auto_toggle": _SESSION_ONLY,
    "blocks": _SESSION_ONLY,
    "blocks_add": _SESSION_ONLY,
    "blocks_remove": _SESSION_ONLY,
    # 开发者状态与回填
    "memory_engine_status": _SESSION_AND_DEV,
    "memory_atom_backfill": _SESSION_AND_DEV,
}

# 特殊路由的现状说明（供维护者/文档核对；不参与鉴权）。
WEB_API_PERMISSION_NOTES: dict[str, str] = {
    "rag_repair_kinds": (
        "现状：仅依赖 Dashboard 会话鉴权，不走开发者令牌"
        "（README 明示记忆修复无需密钥）；收紧门禁需产品确认。"
    ),
    "dev_login": (
        "登录前没有开发者令牌；依赖 Dashboard 会话 + 失败限流"
        "（5 次/600 秒），成功后签发 30 分钟内存令牌。"
    ),
    "dev_logout": "只销毁请求携带的令牌（若存在），本身不要求有效令牌。",
}


def permissions_for(handler_name: str) -> tuple[str, ...] | None:
    """返回处理器声明的权限维度；未登记返回 None（注册层告警但不阻断）。"""
    if not isinstance(handler_name, str) or not handler_name:
        return None
    return WEB_API_PERMISSIONS.get(handler_name)


def permission_label(permissions: Sequence[str] | None) -> str:
    """生成日志/文档用权限标签；未知或空声明返回「未声明」。"""
    if not permissions:
        return "未声明"
    labels: list[str] = []
    for name in permissions:
        if name == AUTH_DASHBOARD_SESSION:
            labels.append("Dashboard会话")
        elif name == AUTH_DEV_TOKEN:
            labels.append("开发者令牌")
        else:
            labels.append(str(name))
    return "+".join(labels)
