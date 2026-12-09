# ZXO ModelRelay

[English](README.md) · 简体中文

ModelRelay 是 Windows 上的多智能体任务路由器。它读取本机 AI 工具公开的用量，结合各模型擅长的领域、额度的重置节奏和在这台电脑上的成功率，把任务派给最合适的智能体；失败时自动交给下一位。输入任务后可以先看推荐理由和打分明细，再决定是否发送。

![任务结果显示所选模型、当时的选择理由和回答，图中使用演示任务和额度](docs/preview.png)

## 安装

在 [GitHub Releases](https://github.com/zxo-ai/modelrelay-windows/releases/latest) 下载 `ModelRelay-1.3.0-Windows-x64.msi`。双击安装后，从桌面或开始菜单打开 **ZXO ModelRelay**。支持 Windows 10 和 Windows 11 x64，安装在当前用户目录。安装包内含 CPython 和 Tk，无需另装 Python。可在 Windows 设置的「已安装的应用」中卸载。

此版本的 MSI 没有发行者代码签名，内含的 Python 运行程序保留 Python Software Foundation 的签名。发布页附有 SHA-256 校验值，可用 PowerShell 核对下载文件。

```powershell
Get-FileHash .\ModelRelay-1.3.0-Windows-x64.msi -Algorithm SHA256
```

## 使用

1. 打开「新任务」即可打字。输入后可以看到推荐的模型、理由、打分明细，以及失败时会依次接手的备选智能体。「路由选项」允许你更改任务类型、指定入口、选择执行文件夹，并设置是否只推荐能直接派单的智能体、失败时是否自动换人、是否在本机保存历史。
2. 输入框下方的「问答模式 / 执行模式」切换工作方式。问答模式下智能体在空的临时文件夹里只读作答；执行模式下智能体可以在你选的项目文件夹里修改文件、运行命令，不再逐条请求确认。执行模式每次启动软件后默认关闭，不能选择整个磁盘或用户主目录。
3. 点击「发送」或按 **Ctrl+Enter**。使用支持派发的 CLI 时，软件立即显示实际选定的模型和理由，随后显示回答。执行过程中可以取消。如果当前智能体失败（额度用完、被拒、超时等），软件会自动交给下一位不同的智能体，最多三位，并在结果下方列出接力记录。执行模式下接手的智能体会被告知上一位可能已改动部分文件。手动指定入口时不会自动换人。对于桌面和网页入口，点击「复制并打开入口」，再到对应客户端粘贴发送。
4. 点侧栏「最近任务」中的一条记录，即可回看原问题、实际模型、选择理由和回答。点「新任务」可回到输入框。
5. 在「额度」里查看来源、使用窗口和重置时间。没有可核实读数时，可为指定入口录入带有效期的百分比，也可调整它擅长的领域。

Claude、GitHub Copilot、ChatGPT 和 Codex 的额度详情另有供应商用量页或官方指南。按钮只打开网页，方便核对当前登录账号的额度。[Claude 用量说明](https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work) · [GitHub Copilot 用量说明](https://docs.github.com/en/copilot/how-tos/manage-and-track-spending/monitor-ai-usage) · [ChatGPT 与 Codex 用量说明](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits)

首次打开默认使用英文。点击侧栏底部的语言按钮可在 **简体中文** 和 **English** 之间切换。下次启动会记住选择，已有的手工额度和领域偏好会保留。

Antigravity 等待输入或需要你确认工具操作时，可以在结果区或本次记录中继续原 Antigravity 会话。软件会在交互终端打开同一条对话，由你查看并决定是否批准，任务不会重复发送。

### 额度来源

| 入口 | 数据来源与范围 |
| --- | --- |
| Codex CLI | 当前账号的本地 app-server 限额查询。列出服务返回的适用窗口。 |
| Claude Code | 本机 Claude 的 `/usage`。遇到型号专属窗口时，用只读的 `/model` 查询当前型号并匹配适用限制。 |
| Google Antigravity CLI | `agy usage --json` 与本机型号目录。各型号按供应商返回的模型组匹配。 |
| Grok CLI | 本机 Grok ACP 的只读订阅用量接口。服务返回的额外点数单独说明。 |
| Gemini 桌面 | 打开官方中文或英文用量面板后，通过 Windows 可访问性读取面板显示的额度和重置时间。 |
| Hermes | 查询当前服务提供方的 `hermes usage --json`。不同提供方和账号可返回不同字段。 |
| 其他桌面、CLI、网页 | 根据本机安装和供应商能力显示可用状态。没有可靠百分比时显示「未知」，可手工记录。 |

有效官方百分比优先于手工记录。额度为零的入口会退出推荐，过期的百分比恢复为未知。来源不同的窗口和不同账号入口的数字各自计算。

### 路由怎么打分

每个候选入口的分数由几部分相加，推荐卡片下方会列出明细。

| 部分 | 规则 |
| --- | --- |
| 擅长度 | 按模型家族（Claude Opus/Sonnet、Codex、Gemini、Grok、Hermes 等）的默认画像给出 0–100 的领域适配分，计入一半。默认画像是经验值；你在「额度」页保存的擅长领域优先。 |
| 剩余额度 | 剩余百分比的五分之一；低于 10% 时扣 20 分，留作备用。未知额度记 6 分。 |
| 临近重置 | 额度快重置而剩余较多时加分（最多 10 分），先用掉即将作废的额度，留住稀缺的周额度。 |
| 可直接运行 | 能在软件里直接派单的 CLI 加 10 分；默认只推荐这类智能体，没有时才推荐桌面或网页转交。 |
| 成功率与速度 | 记录每个入口在本机的成功、失败次数（较早的记录逐步淡化）和平均耗时，至少两次后计入，最多 ±15 分；常常很快或很慢再 ±3 分。最近五分钟内失败的入口暂时扣 90 分。 |

### 本机数据

ModelRelay 沿用各工具已有的登录状态。任务只在你点击派发时发给所选服务。转交模式会更新 Windows 剪贴板。软件把界面语言、手工额度、领域偏好、路由选项、执行文件夹，以及各入口的成功/失败次数和平均耗时保存在 `%LOCALAPPDATA%\ZXO\ModelRelay\preferences.json`，不记录任务内容。开启「在本机保存任务历史」（默认开启）时，最近 200 条任务的原文、回答和接力记录保存在同一目录的 `history.json`，可在「最近任务」页清空，关闭该选项会删除这个文件。供应商客户端可以按自己的设置保存会话或使用记录。额度刷新可能访问对应供应商的账户服务。

## 从源码运行和构建

在 Windows x64 上使用带 Tk 的 CPython 3.12 或更高版本，在仓库根目录运行下列命令。

```powershell
py src\__main__.py
```

运行回归测试和构建离线安装包。

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
py -m unittest discover -s tests -v
py tools\package.py
```

要运行会创建临时测试窗口的原生控件测试，可先设置 `$env:MODELRELAY_GUI_TEST = '1'`，再运行测试命令。

构建器从 python.org 下载固定版本的官方运行时，验证 SHA-256，再用 Windows Installer 创建 MSI。安装包和校验文件位于 `artifacts\`，内含的 CPython 和 Tcl/Tk 保留其随附许可。开发和使用本软件不需要向 ModelRelay 提供 API 密钥。
