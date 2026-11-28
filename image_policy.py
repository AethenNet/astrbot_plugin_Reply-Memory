"""图片本地引用白名单（F29）：插件数据目录与宿主临时图片目录。"""

from __future__ import annotations

from pathlib import Path

# AstrBot 4.29 预处理阶段会把消息图片物化到
# <data>/temp/media_image_<时间戳>_<hex>.<扩展名>。这里只放行该前缀的临时图片，
# 防止读到宿主临时目录里的其它文件。
HOST_TEMP_IMAGE_PREFIXES = ("media_image_",)


def resolve_local_image(
    reference: str,
    *,
    plugin_root: Path | None,
    host_temp_root: Path | None,
) -> Path | None:
    """把本地图片引用解析成允许读取的绝对路径；不允许时返回 None。

    允许范围（r28 C12 收紧）：
    1. 插件数据目录下的 ``image_cache`` 子目录内的普通文件（插件下载缓存）；
    2. AstrBot 临时目录根下的直接子文件，且文件名以 ``HOST_TEMP_IMAGE_PREFIXES``
       之一开头（宿主预处理阶段物化的消息图片）。

    插件数据目录下其它文件（配置、数据库、群配置等）一律拒绝，避免把插件
    自己的数据文件当作图片读取或转述。

    ``file://`` 等带协议的引用、相对路径、目录，以及解析后落在白名单之外的文件
    （含指向外部的软链）一律拒绝。

    Args:
        reference: 图片引用，通常是消息组件里的本地绝对路径。
        plugin_root: 插件数据目录；None 表示不启用该白名单根。
        host_temp_root: AstrBot 临时目录；None 表示不启用该白名单根。

    Returns:
        规范化并确认是普通文件的绝对路径；不允许时返回 None。
    """
    if "://" in reference:
        return None
    path = Path(reference)
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve()
    except (OSError, ValueError):
        return None
    if not resolved.is_file():
        return None
    if plugin_root is not None:
        try:
            cache_root = (plugin_root / "image_cache").resolve()
            resolved.relative_to(cache_root)
        except (OSError, ValueError):
            pass
        else:
            return resolved
    if host_temp_root is not None:
        try:
            temp_root = host_temp_root.resolve()
        except (OSError, ValueError):
            return None
        if resolved.parent == temp_root and resolved.name.startswith(
            HOST_TEMP_IMAGE_PREFIXES
        ):
            return resolved
    return None
