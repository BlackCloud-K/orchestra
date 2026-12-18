<p align="center">
  <img src="brand/png/lockup-horizontal.png" alt="Orchestra" width="320">
</p>

<p align="center">
  <a href="README.md">English</a> | <b>简体中文</b>
</p>

<p align="center">
  <img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue">
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-blue">
  <img alt="Platform: Windows" src="https://img.shields.io/badge/platform-Windows-lightgrey">
  <img alt="Status: beta" src="https://img.shields.io/badge/status-beta-orange">
</p>

Orchestra 让 Claude Code、Codex 和 Antigravity（`agy`）在各自的原生会话里互相调用，就像调用自己的子代理一样。

你正在其中一个里工作，想听听第二意见、借用另一家的特长，或者只是想多用一份额度。你让它去找另一家帮忙。对方用自己的工具和自己的执行方式完成工作，答案回到你发起的那个会话里。

日常使用不需要项目、Git 仓库或 Console。Console 是可选的浏览器群聊界面，可以同时和多个模型对话。

![Orchestra Console 里的群聊](docs/images/console-chat.png)

## 能做什么

- **跨厂商委派。** 三个 CLI 中的任何一个都可以请另一个帮忙。接手方使用自己的原生工具工作。Orchestra 不包装它们，也不替它们做规划。
- **长任务不阻塞。** 请求可以立刻返回一个编号。稍后取件，或者取消。对方已经写下的文件会保留。
- **接着聊。** 后续消息可以恢复对方厂商的同一个原生会话，保留上下文。
- **型号与额度感知。** 查看可以请求的型号，按厂商设置默认型号，查看各家的额度窗口。额度用尽时，如果厂商给出了恢复时间，会显示出来。
- **Console 群聊（可选）。** 在一个对话里加入三家的成员。可以选择谁回答、按什么顺序回答。可以引用前面的消息、停止正在进行的回合，也可以在成员还在工作时追加消息。成员之间可以互相委派，委派情况显示在聊天旁边。
- **本机单用户服务。** 由你电脑上的一个后台服务完成工作，只监听本机回环地址。

![成员委派另一家厂商，显示在聊天旁边](docs/images/console-delegation.png)

![Console 里的型号与额度](docs/images/console-models.png)

## 环境要求

- Windows 11。这是 Orchestra 开发和测试所用的平台，暂不支持其他平台。
- Python 3.12（暂不支持 3.13）。
- [uv](https://docs.astral.sh/uv/)。
- 至少一个已安装并已登录的官方 CLI：Claude Code、Codex、`agy`。Orchestra 只调用你已经登录的 CLI。要跨厂商委派，至少需要两个。

## 安装

从发布版安装（推荐）：到 [Releases 页面](https://github.com/BlackCloud-K/orchestra/releases)下载 wheel，然后作为工具安装。

```powershell
uv tool install .\orchestra_agents-0.1.0b1-py3-none-any.whl
orchestra --version
```

包名是 `orchestra-agents`，安装出来的命令是 `orchestra`。

从源码安装：Console 前端需要单独构建，需要 Node.js 和 npm。

```powershell
git clone https://github.com/BlackCloud-K/orchestra
cd orchestra
uv sync
./scripts/build-console.ps1
uv run orchestra --version
```

## 快速开始

**1. 把个人入口装进各个 CLI。** `orchestra setup` 会在 Claude Code、Codex 和 `agy` 的用户级配置里注册一个名为 `orchestra` 的 MCP 服务。不加 `--apply` 时只显示将要做什么。

```powershell
orchestra setup            # 只预览，不写任何东西
orchestra setup --apply    # 真正执行
```

常用选项：`--vendor claude|codex|agy`（可重复）只处理部分厂商；`--autostart` 登录时自动启动服务；`--skill` 同时安装一个简短的 skill；`--notify-hooks` 为 Codex 和 `agy` 安装结果通知钩子。

**2. 启动个人服务。** CLI 发起请求时，Orchestra 不会替你拉起服务。手动启动一次，或在第 1 步加 `--autostart`，让它登录时启动。

```powershell
orchestra service start
orchestra service status
```

**3. 在任一 CLI 里请求帮忙。** 在 Claude Code、Codex 或 `agy` 里开一个新会话，说类似下面的话。

> 让 Codex 审一下我刚做的改动，告诉我它发现了什么。

> 让 Claude Code 写迁移脚本，你继续做 API。做完了回来告诉我。

> 问问三家各自会怎么设计这个缓存，然后帮我总结。

也可以在终端里手动完成同样的事：

```powershell
orchestra models                              # 可以请求哪些型号
orchestra ask --to codex "Review src/app.py"  # 提问并等待答案
orchestra ask --to codex --wait 0 "..."       # 立刻返回请求编号
orchestra ask get Q-...                       # 取件或等待结果
orchestra ask cancel Q-...                    # 停止请求
orchestra quota --refresh                     # 各家的额度窗口
```

**4. 打开 Console（可选）。**

```powershell
orchestra chat
```

需要时会先启动服务，然后在浏览器里打开 Console，自动登录。

遇到问题时，`orchestra doctor --personal` 会检查个人入口和服务。

## 隐私与安全

- 服务只监听 `127.0.0.1`，面向单个用户。请求必须带本机访问令牌，Console 使用只限本服务来源的登录 cookie。
- Orchestra 只调用你已经登录的官方 CLI。不读取或复制你的凭据，不代理凭据，也不轮换账号。
- 在你的 Windows 账号下运行、有 Shell 权限的程序，可以使用同样的 CLI 和同一个本机服务，因此能读取你的个人 Orchestra 记录。这是本机单用户的信任模型，不是针对同一用户其他程序的沙箱。
- 接手方按 Orchestra 为该会话授予的权限工作：在工作目录里的常规文件操作、开发命令和联网。推送、发布、修改全局配置等高影响操作不会预先授权。各厂商自己的沙箱和你已有的拒绝规则仍然有效。具体取舍见 [docs/design.md](docs/design.md) 第 0.2 节。
- `orchestra setup` 在改动前先给出预览，改每个文件前先把它复制到备份文件夹，并通过各厂商自己的 `mcp add` 命令写入。它不会修改你的项目文件。
- 为新的 Console 对话起标题时，Orchestra 会把第一条消息的前 200 个字符发给 Gemini（通过 agy），失败时再发给 Claude。只要本机装了对应 CLI 并已登录就会这样做，与对话里有哪些模型无关。这次调用不带任何工具，标题从不交给 Codex。
- 数据存放在 `%LOCALAPPDATA%\Orchestra`。个人服务的令牌、事件日志和 Console 记录在其中的 `personal` 文件夹里。消息正文和附件以文件形式存在该文件夹中，不写入事件日志。

## 升级与卸载

升级：用新版 wheel 覆盖安装。

```powershell
orchestra service stop
uv tool install --force .\orchestra_agents-<新版本>-py3-none-any.whl
orchestra service start
```

卸载：

```powershell
orchestra service stop
orchestra setup --uninstall           # 预览将要移除的内容
orchestra setup --uninstall --apply   # 移除 setup 写入的内容，包括登录自启动
uv tool uninstall orchestra-agents
```

卸载不会删除你的数据。如需一并删除，请删除 `%LOCALAPPDATA%\Orchestra`。

## 状态与已知限制

Orchestra 处于测试阶段（`0.1.0b1`）。有些地方还没有完全验证。

- 目前只支持 Windows 11。
- 行为取决于官方 CLI。CLI 新版本可能改变厂商报告结果、额度或权限的方式。
- 并非每种厂商、CLI 版本和入口的组合都在真实安装上测试过。可能有不完善的地方，欢迎反馈。
- 各厂商的权限行为不同。例如 `agy` 只能拒绝列出的路径，Codex 在沙箱里把 `.git` 设为只读，所以由发起方负责 Git 提交。
- Console 是由本机服务提供的浏览器页面，没有终端版群聊。
- 仓库里还保留着较早的项目与任务流程（工单、审批、无人值守计划）。它默认关闭，只做维护。日常使用不需要它。

## 文档

设计文档为中文。

| 文档 | 内容 |
|---|---|
| [docs/design.md](docs/design.md) | 设计决定与理由 |
| [docs/requirements.md](docs/requirements.md) | 需求与验收标准 |
| [docs/architecture.md](docs/architecture.md) | 技术方案 |
| [docs/console-design.md](docs/console-design.md) | Console 设计 |
| [CHANGELOG.md](CHANGELOG.md) | 版本说明（英文） |

## 参与贡献

欢迎提 issue 和 pull request。按下面的方式准备开发环境。

```powershell
uv sync
./scripts/check.ps1          # 格式、lint、类型检查和测试
```

Console 前端：

```powershell
cd frontend/console
npm ci
npm test
```

`./scripts/build-console.ps1` 会把前端构建进 Python 包。

## 许可证

[Apache-2.0](LICENSE)
