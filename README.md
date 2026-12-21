<img align="right" src="logo.png" width="120" alt="Reply & Memory logo">

# Reply & Memory

让你的 Bot 像真正的群友一样，它知道什么时候该搭话、该叫谁，也会把群里的故事悄悄记在心里。

![AstrBot](https://badgen.net/badge/AstrBot/%3E%3D4.29.0/4b8bf5?style=classic)[![Version](https://img.shields.io/badge/version-v1.1.2-12a37a)](./CHANGELOG.md)[![License](https://img.shields.io/badge/license-AGPL--3.0-blue)](./LICENSE)

>Reply & Memory 以下内容简称 R&M

</div>

## 首次使用

![Reply & Memory](https://raw.githubusercontent.com/AethenNet/astrbot_plugin_Reply-Memory/main/docs/images/ReplyMemory-banner.webp)

1. 在插件市场搜索 `主动回复与记忆` 下载并安装或[浏览所有版本](https://github.com/AethenNet/astrbot_plugin_Reply-Memory/releases)。
2. 关闭 AstrBot 内置`群聊上下文感知`、`主动回复`、`引用回复`；开启`用户识别`。
3. **插件状态**：本插件所有功能均需要在控制台配置。打开插件控制台，按需开启`主动回复`、`群聊上下文`或`记忆`。

> 可选·主动记忆
>1. 注册/登录[硅基流动](https://cloud.siliconflow.cn/me/account/ak)并创建API Key。
>2. 前往 **AstrBot** 的`模型提供商`找到`嵌入`→`新增`，选择`OpenAI Embedding`。

| 项目 | 填写 |
|---|---|
| ID | siliconflow |
| API Key | 你生成的 |
| API Base URL | https://api.siliconflow.cn/v1 |
| 嵌入模型 | BAAI/bge-m3 |
| 嵌入维度 | 1024 |
| 嵌入维度参数发送模式 | 一般选择 auto |
> 3. 打开 R&M 控制台，在**设置/全局设置**标签栏右侧找到**记忆 RAG**，依次进入**记忆控制**→**嵌入模型**，选择 `siliconflow` 即可完成配置。
> 4. 把**记忆 RAG**的**启用**开关打开。如果只想让某些群用记忆功能，就在群列表里单独设置要开启的群。

*※ 本插件部分功能与其他插件功能存在冲突！请勿启用重复的功能！*[点击查看文档](./docs/Conflicts.md)


## 功能

- **主动回复**：按概率或模型判定自动接话，不用每次 @。
- **上下文增强**：记录昵称、QQ、时间与消息号（可选图片理解），自动把 `<mention/>`、`<quote/>` 转成真实 @ 和引用。
- **长期记忆（RAG）**：聊天自动总结，或说「记住 / 记一下 / 别忘了」快速写入，需要时自动召回。
- **控制台与管理**：可视化管理群配置、记忆、屏蔽（全局 / 会话 / 群级），自带联网搜索和每日备份；支持「线条 / 灵动」两套皮肤。

## 常用指令

| 指令 | 权限 | 说明 |
|---|---|---|
| `/执行回复` | 管理员 | 立即触发一次主动回复并附带日志 |
| `/总结记忆 [quiet]` | 管理员 | 立即总结当前会话记忆（需至少 3 条历史） |
| `/replytest true\|false` | 管理员 | 开关回复调试（别名 `/回复调试`） |
| `/ban` / `/banlocal` / `/banumo` | 管理员 | 全局 / 本会话 / 整个会话封禁 |
| `/pass` / `/passlocal` / `/passumo` | 管理员 | 对应解除或减免 |
| `/banlist` / `/banreset` / `/banhelp` | 群员 / 管理员 | 名单 / 清空记录 / 帮助 |

> 时间格式如 `30m`、`1d6h30m`；纯数字按分钟计；留空或 `0` 为永久封禁 / 直接解除。

## 注意事项

- **备份与隐私**：数据保存在 `AstrBot/data/plugin_data/astrbot_plugin_active_reply/`（默认不加密，每日自动备份保留 7 份）；升级前建议备份该目录。
- **跨群作用域**：私聊关键词记忆默认全局可见，敏感内容请在控制台改回「仅私聊」。
- **公开部署**：请通过环境变量 `ACTIVE_REPLY_DEV_KEY`（≥16 位）覆盖控制台开发者选项的内置密钥。
- **排查问题**：记忆未触发请检查总开关、Embedding 与累计条数；召回异常可在控制台「开发者选项 → 召回调试」查看命中情况。

## 反馈与许可

本插件仍然不够完善，可能还存在诸多问题。欢迎大家提出宝贵建议！

- [GitHub Issues](https://github.com/AethenNet/astrbot_plugin_Reply-Memory/issues) · [项目仓库](https://github.com/AethenNet/astrbot_plugin_Reply-Memory)（提 Issue 请附上版本与脱敏日志）
- 许可证：AGPL-3.0
