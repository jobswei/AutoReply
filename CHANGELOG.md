# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/)。

## 0.0.1 — 2026-07-14

首个可用版本。AutoReply 已经从只读实验成长为一套 macOS 本地微信回复工作台。

### 核心能力

- 从可读的微信原生历史或 macOS 通知中发现新消息。
- 以联系人白名单、别名和独立提示词管理回复对象与交流风格。
- 保留双向聊天上下文，并记录实际回复与模型请求，避免“失忆式”对话。
- 支持微信已有语音转写，或使用 macOS Speech 在本机识别近期语音。
- 提供终端草稿、输入框草稿和受保护自动发送三种工作方式。
- 通过全局开关、联系人开关、时效、长度、冷却、频率和去重规则共同保护发送动作。
- 提供本地 Web 控制台，用于启停 watcher、查看日志、编辑设置、管理联系人和回看会话。

### 发布边界

- 当前仅支持 macOS 与桌面版微信。项目依赖 AppleScript、macOS Accessibility、Vision、Speech、Notification Center 和 PyObjC；Windows、Linux 等其他操作系统尚未适配。
- 需要用户自行提供 OpenAI Chat Completions 兼容的模型服务。
- 微信数据库凭据与解密数据只应保存在本机，并已通过 `data/` 忽略规则排除；公开发布前仍需检查工作树与 Git 历史。
- 自动发送默认关闭，建议先在终端草稿模式完成配置与验证。
