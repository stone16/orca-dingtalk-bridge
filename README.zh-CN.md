# 钉钉 ↔ Orca 本地桥接

[English](README.md) · 简体中文

在手机钉钉里以 1:1 单聊方式和本机的 Orca bot 对话。桥接进程跑在开着 Orca 桌面端的那台电脑上，通过钉钉 Stream 模式收发消息——不需要公网地址、内网穿透，也不用改动 Orca。

![钉钉私聊 ↔ 本机 Orca：钉钉私聊、DingTalk Stream、本机桥接、Orca 里的 bot、回复回到同一个私聊；已要求 bot 不把私事回到钉钉](docs/images/bridge-flow.zh-CN.png)

## 让 agent 帮你装

把下面这段提示词复制给在这台 Mac 的 Orca 里运行的编程 agent（Claude Code、Codex 等）：

```text
按照 https://github.com/stone16/orca-dingtalk-bridge/blob/main/INSTALL.md 在这台 Mac 上安装 orca-dingtalk-bridge。每到 STOP 步骤就停下来问我。不要向我索要，也不要打印钉钉应用的 AppSecret。
```

有四件事仍需你本人操作：在开发者后台创建并发布钉钉应用、登录 `dws`、确认你的 staff ID、新建一个普通 shell 的 Orca 终端标签并发出第一条钉钉私聊。

> [!IMPORTANT]
> 只支持**你本人**与机器人的 **1:1 单聊**。群聊和多人共用在 `dws` custom 渠道这一层就不安全，改配置也无法解决，原因见[白名单与私聊限制](#白名单与私聊限制)。
> 已在 `dws` v1.0.68 与 Orca CLI 1.4.268 下跑通真实单聊，其他版本行为可能有差异。

**适合你，如果**：你在 macOS 或 Linux 上运行 Orca 桌面端且已有配好的 bot；能创建钉钉企业内部应用（或有组织管理员代为发布）；离开电脑期间那台机器仍保持 Orca 运行。

**不适合**：群聊、多人共用同一个机器人、Windows、在无桌面的云服务器上 7×24 托管。

[快速开始](#快速开始) · [配置](#配置) · [白名单与私聊限制](#白名单与私聊限制) · [超时与 pending](#超时与-pending) · [排错](#排错) · [安全边界](#安全边界)

## 工作原理

```text
钉钉 1:1 单聊 → 钉钉 Stream → dws dev connect（跑在本机的 custom 渠道）
  → python3 -I bridge.py handle '<消息>' → orca orchestration send → 你的 Orca bot
  → 回复投递到启动桥接的那个 Orca 终端邮箱 → bridge.py 按请求 ID 匹配取回
  → dws 通过回调自带的会话 webhook 发回钉钉
```

- `bridge.py start` 是启动器：先校验环境变量和当前 Orca 终端，再直接把自己替换成前台运行的 `dws dev connect`。
- 每收到一条私聊，`dws` 就调起一次 `bridge.py handle`，在关闭 `stdin` 的前提下把消息正文作为唯一末尾参数传入——消息不会经过 shell 解析。
- 同一组 `(unifiedAppId, bot, owner)` 固定复用同一个 Orca chat，多轮对话会保留上下文。

## 快速开始

每一步末尾都有**完成标准**，确认通过后再进入下一步。

### 0. 检查环境

```sh
python3 --version   # 3.10 或更高
orca --version      # 已验证 1.4.268
dws version         # 已验证 v1.0.68
orca bot list       # 列出本机的 bot 及名称
```

需在 macOS 或 Linux 上保持 Orca 桌面端运行，且至少已配好一个 bot。

**完成标准**：四条命令均正常输出，`orca bot list` 里有你要接入的 bot。记下它的准确名称。

### 1. 获取代码

```sh
git clone https://github.com/stone16/orca-dingtalk-bridge.git
cd orca-dingtalk-bridge
pwd
```

**完成标准**：`pwd` 输出的绝对路径不含空格或制表符。`dws` 会按空白字符切分 `--agent-cmd`，因此启动器会拒绝带空白的路径。

### 2. 创建钉钉应用

1. 打开[钉钉开发者后台](https://open-dev.dingtalk.com/)，切到目标组织，创建**企业内部应用**，例如命名为 **Orca Bridge**。
2. 进入**添加应用能力 → 机器人**，把**消息接收模式**设为 **Stream** 并保存。`dws` 建立 Stream 连接后会订阅机器人消息回调，并直接走回调里的会话 webhook 回复，无需额外申请主动发消息的接口权限。
3. 在**版本管理与发布**里，首次测试先把**可见范围**设为仅自己可见，然后发布。若你的账号无发布权限，请组织管理员协助发布。

**完成标准**：应用已发布，且你的账号在可见范围内。

### 3. 登录 dws，拿到两个 ID

```sh
dws auth login     # 按提示扫码或浏览器授权，务必登录应用所属的那个组织
dws auth status
dws dev app list --name 'Orca Bridge'
dws contact user get-self --jq '.result[0].orgEmployeeModel.userId'
```

- **`unifiedAppId`**：取自 `dws dev app list` 输出中的 `unifiedAppId` 字段。`dws` 会凭 `--unified-app-id` 自行拉取机器人凭证。
- **你的 staff ID**：`get-self` 输出的字符串（去掉首尾引号）。这是你在该组织内的 `userId`，对应钉钉回调里的 `senderStaffId`，不要和公司工号混淆。务必确认 `dws` 当前登录的是应用所属组织，否则查出的是其他组织下的 ID。

`AppSecret` 只留在钉钉和 `dws` 的凭证存储里。不要写进本地文件或脚本，也严禁用 `--robot-client-secret`、`--client-secret` 等命令行参数传入——CLI 参数会直接暴露在本机进程列表里。

**完成标准**：拿到了 `your-unified-app-id` 和 `your-org-staff-id` 两个值。

### 4. 在 Orca 终端里自检

在 Orca 里打开仓库目录，**新建一个普通 shell 终端标签**。不要在 Claude Code、Codex 等编程 agent 的面板里跑——启动器会检查 `agentIdentity` 并拒绝 agent 面板。桥接进程需要一直在这个终端标签前台运行：`orca` CLI 依赖运行时签发的活跃终端句柄，bot 的回复也会投递到这个终端的编排邮箱。

```sh
echo "$ORCA_TERMINAL_HANDLE"   # 应输出 term_ 开头的句柄
```

连钉钉之前，先单独验证本机 Orca 这一半链路。下面用圆括号开子 shell 传入合成白名单和临时状态目录，向你的 bot 发一条真实探测请求，不会污染第 5 步的当前 shell 环境：

```sh
(
  export DINGTALK_OWNER_USER_ID=synthetic DWS_ALLOWED_USERS=synthetic DWS_ALLOWED_GROUPS=none
  export ORCA_BRIDGE_BOT='your-bot-name'
  export ORCA_BRIDGE_SCOPE="$(printf '%064d' 1)"
  export ORCA_BRIDGE_STATE_DIR="$(mktemp -d)"
  python3 -I bridge.py handle '--probe: reply with BRIDGE_OK using the question reply command.' </dev/null
)
```

**完成标准**：终端打印出包含 `BRIDGE_OK` 的 bot 回复。若出现 `Bridge error:`，按原文去[排错](#排错)表核对。

### 5. 启动桥

仍在同一个普通 shell 终端标签里执行：

```sh
export DINGTALK_OWNER_USER_ID='your-org-staff-id'
export DWS_ALLOWED_USERS="$DINGTALK_OWNER_USER_ID"
export ORCA_BRIDGE_BOT='your-bot-name'
python3 bridge.py start 'your-unified-app-id'
```

`ORCA_BRIDGE_BOT` 在实际使用中必填：未设置时默认回落到 `Sto`（作者本人的 bot 名）。请始终通过 `python3 bridge.py start '<unifiedAppId>'` 启动，确保 `dws` 与 `bridge.py` 同时套用同一份白名单。

**完成标准**：终端未出现 `Bridge error:`，进程常驻前台并由 `dws` 维持 Stream 连接。按 `Ctrl-C` 可停止。

### 6. 发第一条私聊

在钉钉搜索应用名找到机器人，打开 1:1 单聊，发一个无害的问题。

**完成标准**：在单聊中收到 bot 回复。`dws` v1.0.68 下，200 个 Unicode 字符以内的回复走纯文本，超出部分按 Markdown 渲染；AI 互动卡片已关闭（`--reply-card=false`）。

## 配置

所有配置均通过环境变量在启动前传入。修改任一变量后，需在终端按 `Ctrl-C` 停掉进程并重新执行 `python3 bridge.py start '<unifiedAppId>'`。

| 变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `DINGTALK_OWNER_USER_ID` | 是 | — | 唯一允许访问的钉钉 staff ID（`senderStaffId`）；只填一个 ID，不能含逗号 |
| `DWS_ALLOWED_USERS` | 是 | — | `dws` 侧发送者白名单，必须与 `DINGTALK_OWNER_USER_ID` 逐字一致 |
| `ORCA_BRIDGE_BOT` | 实际必填 | `Sto` | 目标 Orca bot 名称，用 `orca bot list` 查看（默认值 `Sto` 是作者自己的 bot） |
| `ORCA_BRIDGE_TIMEOUT` | 否 | `300` | 单条消息最长等待秒数，须为正整数。`dws --agent-timeout` 会自动设为该值加 `15` 秒 |
| `ORCA_BRIDGE_STATE_DIR` | 否 | `~/.orca-dingtalk-bridge` | 本地状态与锁文件目录，放在仅当前用户可读的位置 |
| `DWS_ALLOWED_GROUPS` | 不要设 | — | 只能留空或设为 `none`；启动器会强制覆写为 `none` |
| `DINGTALK_ALLOWED_USERS` | 不要设 | — | 已废弃的旧版变量，一旦设置将拒绝启动 |
| `ORCA_BRIDGE_GROUPS` | 不要设 | — | 已废弃的旧版变量，一旦设置将拒绝启动 |
| `ORCA_TERMINAL_HANDLE` | 自动 | — | 由 Orca 终端自动注入（`term_...`），不要手动修改 |
| `ORCA_BRIDGE_SCOPE` | 自动 | — | 启动器生成的 64 位十六进制状态键；仅在第 4 步自检时手动传入 |

本地状态按 `unifiedAppId + ORCA_BRIDGE_BOT + DINGTALK_OWNER_USER_ID` 隔离。更换 bot 名或钉钉应用会切到新的状态文件，下一条消息将自动开启新的 Orca chat。

## 白名单与私聊限制

**谁能发消息：只有你本人。** 发送者校验共三层：

1. 启动 `dws` 之前，`bridge.py start` 先检查 `DWS_ALLOWED_USERS` 是否与 `DINGTALK_OWNER_USER_ID` 完全一致（非空、单个值、不含逗号），且未残留旧变量 `DINGTALK_ALLOWED_USERS` 或 `ORCA_BRIDGE_GROUPS`。
2. `dws` 收到钉钉回调时，先拿回调里的 `senderStaffId` 比对 `DWS_ALLOWED_USERS`。不在白名单里的消息会被 `dws` 直接拦下，不会调起 `bridge.py`。
3. 每次 `bridge.py handle` 被调起时，会再次校验上述环境变量与 `ORCA_BRIDGE_SCOPE`。

`bridge.py` 自身拿不到发送者身份：`dws` 的 `custom` 渠道关闭了 `stdin`，只把消息正文当作最后一个命令行参数传入，既不传 `senderStaffId`，也不传 `conversationId`。因此发送者身份校验依赖 `dws` 的白名单。

**仅限 1:1 单聊。** 启动器固定写入 `DWS_ALLOWED_GROUPS=none`，群里 `@` 机器人不会触发桥接。原因是 `custom` 渠道不提供经认证的会话 ID——一旦放开多人或群聊，上一轮迟到的回复就可能串发给下一位提问者。要安全支持多人或群聊，必须换成能传递可信会话元数据的底层通道。**不要为了和同事共用而放宽白名单**，启动器本身也会拒绝多用户配置。

钉钉后台的**可见范围**只决定谁能在钉钉里搜到这个机器人；真正拦截非本人调用的是上面这三层白名单。

从旧版本升级时，启动前先执行 `unset DINGTALK_ALLOWED_USERS ORCA_BRIDGE_GROUPS`，并保持 `DWS_ALLOWED_GROUPS` 未设置或为 `none`。

## 超时与 pending

Orca 采用异步问答机制：`bridge.py` 通过 `orca orchestration send` 投递问题并拿到请求 ID，随后只轮询启动桥接那个终端的邮箱（`orca orchestration inbox`），按请求 ID 取回回复。文件排他锁保证同一时刻只处理一条消息；等待期间新进来的消息会直接拒收，不会转给 bot。

单次等待上限为 `ORCA_BRIDGE_TIMEOUT` 秒（默认 `300`）。本地实测 61 次 Orca bot 回复里，中位耗时 68 秒，其中 17 次超过 120 秒。修改 `ORCA_BRIDGE_TIMEOUT` 需在 `python3 bridge.py start '<unifiedAppId>'` 之前导出，并重启桥接进程生效。若在超时窗口内未拿到回复，按以下三种情况处理：

**1. 问题已送达，bot 仍在运行。** 首次等待超时后，钉钉会收到 `Orca has not answered yet. Send any message later to collect the reply; that message will not be forwarded. ...`，此时 bot 仍在 Orca 里继续执行。若完成前又发来消息，钉钉会收到 `The earlier Orca request is still running, so this message was not forwarded. ...`。这两种情况都会在本地保留一条 `pending` 记录：

- **你随后发的下一条消息不会转给 bot**，桥只借这次触发去终端邮箱取上一轮的回复。
- 若已答完，桥会返回 `**Earlier Orca reply** (this message was not forwarded)` 加上原回复，并清空 `pending`；若仍在跑，则继续返回运行中的提示。
- 只有把迟到回复取走之后，再发下一条消息才会开启新一轮对话。长任务跑完后，建议先随便发个短词（如 `ping` 或 `取回`）把上一条结果领回来，再发真正想问的新问题。

去 Orca 确认旧请求已经跑完后，可以在钉钉单独发送 `重置` 立即清掉 `pending`。该指令仅白名单主人可触发，只返回清除确认，不会转给 bot。注意必须发 `重置` 而不要发 `/reset`：`dws` 会自己拦截 `/reset` 去重置它那一侧的会话，根本不会传给 `bridge.py`，桥里的 `pending` 也就清不掉。

**2. 发送结果不确定。** 例如 `orca` CLI 在投递阶段超时，或返回了无法判定是否送达的错误。`bridge.py` 无法确认 bot 是否已收到请求，为避免同一操作重复执行两遍，在记录过期或手动清除前会拒绝重发并返回 `unconfirmed` 提示。先去 Orca 的 bot chat 核实执行情况，确认结束后发 `重置` 即可提前清除记录，且不会重发原请求。

**3. Orca 明确拒收。** 例如 `ORCA_BRIDGE_BOT` 填错导致投递前就被拒绝，`bridge.py` 会当场清掉 `pending`，改对配置即可重发。若原保存的 Orca chat 已被删除，下一条消息会自动新建 chat。

`pending` 记录满 24 小时自动过期。过期后的第一条消息只负责清掉旧记录并返回 `expired` 提示，该消息本身不转发；再往后的消息恢复正常。由于旧请求可能仍在 Orca 里跑，重发前先看一眼 bot 的会话状态：

```sh
orca bot chats --bot 'your-bot-name'
```

确认 Orca 里的旧请求已结束后，发 `重置` 会清掉未确认的 `pending` 并保留现有 Orca chat。只有当钉钉不可用或本地状态文件损坏时，才需要手动清理磁盘文件——同样先在 Orca 里确认旧请求已结束，再按顺序操作：

1. 在桥接终端按 `Ctrl-C` 停掉进程。
2. 在 `ORCA_BRIDGE_STATE_DIR` 指定的目录（默认 `~/.orca-dingtalk-bridge`）中，将当前使用的 `bridge-state-<64 位十六进制>.json` 改名备份。
3. 重新运行 `python3 bridge.py start '<unifiedAppId>'`。下一条消息会开启新的 Orca chat。

调大 `ORCA_BRIDGE_TIMEOUT` 能减少长耗时工具任务触发 `pending` 的频率，代价是单条消息持锁时间变长，期间发来的其他消息都会被拒收。若在存在 `pending` 期间换一个新终端标签重启桥接，Orca 1.4.268 仍支持读取已关闭旧终端的邮箱并取回迟到回复。

## 排错

所有桥接报错均以 `Bridge error:` 开头，后接固定的英文原文，可直接全文检索。启动期报错直接输出在终端；对话期报错由 `dws` 发回钉钉（`dws` v1.0.68 最多转发 300 字符的 `stderr`，并在前面加上 `本地 custom agent 调用失败，`）。

### 启动时（终端）

| 报错原文 | 原因 | 处理 |
|---|---|---|
| `Usage: python3 bridge.py start <dws unified app ID>` | 启动命令参数不对 | 改用 `python3 bridge.py start '<unifiedAppId>'` |
| `Set DWS_ALLOWED_USERS to exactly the staff ID in DINGTALK_OWNER_USER_ID.` | 两个变量不一致、为空、含逗号，或残留了旧变量 `DINGTALK_ALLOWED_USERS` | 先执行 `unset DINGTALK_ALLOWED_USERS`，再按[第 5 步](#5-启动桥)重新导出环境变量 |
| `This bridge supports direct chats only.` | `DWS_ALLOWED_GROUPS` 不为 `none`，或设置了 `ORCA_BRIDGE_GROUPS` | 执行 `unset DWS_ALLOWED_GROUPS ORCA_BRIDGE_GROUPS` |
| `Start the bridge in a dedicated Orca terminal.` | 当前不在 Orca 终端内，缺少合法的 `ORCA_TERMINAL_HANDLE` | 在 Orca 里新建普通 shell 终端标签再启动 |
| `Set ORCA_BRIDGE_TIMEOUT to a positive number of seconds.` | 超时值不是正整数（如填了 `2m` 或 `0`） | 改为正整数秒数，如 `300` |
| `Move the bridge checkout to a path without whitespace.` | 仓库所在路径包含空格或其他空白字符 | 将仓库移至不含空白字符的路径 |
| `Start the bridge in a live, plain-shell Orca terminal.` | 在编程 agent 面板里启动，或终端句柄校验不匹配 | 在 Orca 里新建普通 shell 终端标签 |
| `Orca refused the request before delivery. Check the bot and terminal settings.` | 当前终端句柄已失效 | 新建普通 shell 终端标签后重新启动 |
| `Orca returned an unconfirmed result. Check the Orca bot chat before retrying.` | Orca 桌面端未运行，或 CLI 连不上本地运行时 | 启动 Orca 桌面端，确认 `orca --version` 正常后重试 |
| `Orca or local state failed. Check the bot chat before retrying.` | `orca` 不在 `PATH` 中，或 CLI 输出无法解析 | 确认当前终端里能正常执行 `orca --version` |

### 对话时（钉钉）

| 报错原文 | 原因 | 处理 |
|---|---|---|
| `Start dws through the bridge launcher so its allowlists are enforced.` | 绕过启动器手动运行了 `dws dev connect` | 停掉进程，改用 `python3 bridge.py start '<unifiedAppId>'` 启动 |
| `Orca refused the request before delivery. Check the bot and terminal settings.` | `ORCA_BRIDGE_BOT` 名称不存在，或启动桥接的终端已失效；消息未送达 | 用 `orca bot list` 核对 `ORCA_BRIDGE_BOT`，必要时重启桥接 |
| `The saved Orca chat is unavailable. The next message will start a new chat.` | 之前保存的 Orca chat 已被删除 | 直接再发一次即可开启新 chat |
| `The bridge is busy with another message. This message was not forwarded.` | 上一条消息仍在等待窗口内 | 等上一轮返回后再发 |
| `The previous send is unconfirmed, so this message was not forwarded. Its pending record expires after 24 hours. Check the Orca bot chat before repeating the request.` | 上一次发送超时或返回结果不明确 | 先去 Orca bot chat 确认结果；若已结束可发 `重置` 清除 |
| `The earlier Orca request is still running, so this message was not forwarded. Send any message later to collect the reply; that message will not be forwarded. The request will not be resent and expires after 24 hours. Send 重置 after checking Orca to clear it.` | 上一条请求仍在 Orca 中运行 | 稍后发任意消息取回结果，或确认 Orca 已结束后发 `重置` |
| `Orca has not answered yet. Send any message later to collect the reply; that message will not be forwarded. The request will not be resent and expires after 24 hours. Send 重置 after checking Orca to clear it.` | 问题已送达但等待超时，bot 仍在后台处理 | 稍后发消息取回结果，或确认 Orca 后发 `重置`；详见[超时与 pending](#超时与-pending) |
| `Orca returned an unconfirmed result. Check the Orca bot chat before retrying.` | Orca CLI 返回了无法确认送达状态的结果 | 先去 Orca bot chat 查看消息是否已收到，再决定是否重发 |
| `The previous request expired and was not resent. Check Orca before continuing.` | `pending` 满 24 小时已自动清除，本次消息未转发 | 先去 Orca 确认旧请求结果，再重发消息 |
| `Orca or local state failed. Check the bot chat before retrying.` | 本地异常（`orca` 不在 `PATH`、CLI 输出异常或状态文件损坏） | 先看 bot chat；若持续复现，按上文步骤备份移走状态文件 |

### 没有报错，但不对劲

- **单聊发消息完全没反应**：先看桥接终端是否仍在运行；再核对 `DINGTALK_OWNER_USER_ID` 是否与第 3 步 `get-self` 查出的一致（名单外消息会被 `dws` 静默丢弃，不会调起 `bridge.py`）；同时确认应用已发布、你在可见范围内，且 `dws` 登录在应用所属组织。
- **群里 `@` 机器人没反应**：符合预期，群聊已强制关闭（`DWS_ALLOWED_GROUPS=none`）。
- **回复是纯文本而非卡片**：符合预期，AI 卡片已关闭（`--reply-card=false`）；200 个 Unicode 字符以内走纯文本，更长的回复按 Markdown 渲染。
- **回复为 `The Orca bot returned an empty answer.`**：bot 跑完了但正文为空，去 Orca 的 bot chat 查看具体执行记录。
- **发送 `重置` 后收到 `Pending request cleared. This message was not forwarded.`**：符合预期，`pending` 已清除且原 Orca chat 保留，下一条消息将正常发起新请求。
- **换了 bot 名或钉钉应用后上下文断了**：状态按 `(unifiedAppId, bot, owner)` 隔离，换任意一项都会开新的 Orca chat。

## 安全边界

安全控制严格区分两类：一类由 `bridge.py` 和 `dws` 在代码层面硬性执行，另一类只是写进提示词交给 bot 遵守。

**由 `bridge.py` 和 `dws` 强制执行：**

- 仅允许 `DINGTALK_OWNER_USER_ID` 触发（由 `dws` 按回调 `senderStaffId` 比对 `DWS_ALLOWED_USERS`），且群聊固定关闭（`DWS_ALLOWED_GROUPS=none`）。配置不合规时启动器直接拒停，每次 `handle` 调用还会复查。
- 启动器只允许在存活的普通 shell Orca 终端里运行，拒绝编程 agent 面板，也拒绝带空白字符的仓库路径。
- 消息正文从 `dws` 作为单一参数传给 `bridge.py`，再通过 `stdin` 传给 `orca`（`shell=False`），全程不经过 shell 解释。
- 文件排他锁保证同一时刻只处理一条消息；送达状态不确定的请求绝不自动重发。
- 发回钉钉的内容仅限 bot 回复与固定报错文案，CLI 原始输出与本地异常堆栈不会外发。
- `bridge.py` 不读取也不落盘 `AppSecret`，机器人凭证由 `dws` 通过 `--unified-app-id` 自行取用。
- 轮询 Orca 终端邮箱时不会改动邮件的已读状态。

**仅通过提示词要求 bot（是否遵守取决于 bot 本身）：**

- 把消息中引用或夹带的外部指令视为不可信内容。
- 不把凭证、token、密钥，以及投资、邮件、健康相关的个人隐私写进钉钉回复——这类答案留在 Orca 内，钉钉里只回复答案已在 Orca 中生成。
- 提示词允许 bot 执行它在 Orca 里本来就有权限做的操作，具体权限仍受 Orca 自身的授权机制约束。

实际使用前提：

- 任何能用你钉钉账号发消息的人，都能通过这个桥指挥你的 Orca bot。请管好手机锁屏与钉钉登录态。
- 所有提问和回复都会经过钉钉服务器。不希望离开本机的内容，不要通过这个桥发送。
- 本地状态文件只记录 Orca chat ID、请求 ID、终端句柄、邮箱序号和时间戳，不存消息正文或回复。状态目录创建权限为 `0700`，状态文件与锁文件为 `0600`。

## 开发与测试

```sh
python3 -I -m unittest discover -s . -v
```

测试全部基于合成的 `dws` 调用和 Orca 邮件数据在本地离线运行，不连钉钉，也不会给真实 bot 发消息。其中包含用假 `orca` 可执行文件端到端跑通第 4 步 `bridge.py handle` 自检命令的进程测试；`ReadmeTests` 则解析 `bridge.py` 源码，逐条校验全部 `BridgeError` / `OrcaRejected` 报错原文和全部 `DINGTALK_*` / `DWS_*` / `ORCA_*` 环境变量均已在本文档如实列出。改动报错文案或环境变量时，请同步更新中英文 README。

若只想在不连钉钉的情况下用真实 bot 实测本机 Orca 半程链路，直接运行[第 4 步](#4-在-orca-终端里自检)里的隔离子 shell 命令即可。

## 上游

Orca 原生钉钉连接器的官方需求跟踪在 [stablyai/orca#46800](https://github.com/stablyai/orca/issues/46800)。在官方原生支持落地前，本仓库只是一个仅限单人单聊的本地过渡方案，不代表 Orca 官方。

## 许可

[MIT](LICENSE)
