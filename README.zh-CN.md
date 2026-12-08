# ZXO ModelRelay

[English](README.md) · 简体中文

ModelRelay 是 Windows 上的多模型桌面入口。它读取本机 AI 工具公开的用量，按任务领域、剩余额度和执行方式推荐入口。输入任务后可以先看推荐理由，再决定发给哪一个模型。

![Windows 路由工作台的演示画面，使用模拟额度](docs/preview.png)

## 安装

在 [GitHub Releases](https://github.com/zxo-ai/modelrelay-windows/releases) 下载 `ModelRelay-1.1.1-Windows-x64.msi`。双击安装后，从桌面或开始菜单打开 **ZXO ModelRelay**。支持 Windows 10 和 Windows 11 x64，安装在当前用户目录。安装包内含 CPython 和 Tk，无需另装 Python。可在 Windows 设置的「已安装的应用」中卸载。

此版本的 MSI 没有发行者代码签名，内含的 Python 运行程序保留 Python Software Foundation 的签名。发布页附有 SHA-256 校验值，可用 PowerShell 核对下载文件。

```powershell
Get-FileHash .\ModelRelay-1.1.1-Windows-x64.msi -Algorithm SHA256
```

## 使用

1. 在任务页输入问题。可自动识别领域，也可选择编程、推理、写作、研究、长文档或通用。
2. 查看推荐入口、模型、额度和理由。需要指定服务时可手选入口。
3. 对受支持的 CLI，点击派发会将任务交给本机该工具，在窗口中显示实际结果。支持取消。对桌面和网页入口，软件复制任务并打开目标，由你粘贴发送。
4. 在额度页查看信息来源、观测时间、各时间窗口与重置时间。没有可核实数据时，可为单个入口录入带有效期的百分比，也可调整该入口擅长的领域。

Claude、GitHub Copilot、ChatGPT 和 Codex 的额度详情另有供应商用量页或官方指南。按钮只打开网页，方便核对当前登录账号的额度。[Claude 用量说明](https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work) · [GitHub Copilot 用量说明](https://docs.github.com/en/copilot/how-tos/manage-and-track-spending/monitor-ai-usage) · [ChatGPT 与 Codex 用量说明](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits)

界面默认使用英文。点击右上角 **Refresh** 旁边的 **简体中文** 就能切换。切回时点同一位置的 **English**。下次启动会记住选择，已有的手工额度和领域偏好会保留。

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

有效官方百分比优先于手工记录。额度为零的入口会退出推荐，过期的百分比恢复为未知。来源不同的窗口和不同账号入口的数字各自计算。模型擅长领域是可编辑的路由偏好。最近一次失败会暂时降低该入口的排名，再次提交由你决定。

### 本机数据

ModelRelay 沿用各工具已有的登录状态。任务只在你点击派发时发给所选服务。转交模式会更新 Windows 剪贴板。软件把界面语言、手工额度与领域偏好保存在 `%LOCALAPPDATA%\ZXO\ModelRelay\preferences.json`。当前窗口中的任务和结果保存在内存；供应商客户端可以按自己的设置保存会话或使用记录。额度刷新可能访问对应供应商的账户服务。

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
