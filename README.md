# claude-output-guard

一个面向 Claude Code 的实验性输出污染急停器，以及一把预览优先、自动备份的 JSONL 小剪刀。

[English README](README.en.md)

> [!WARNING]
> 这是非官方社区工具，不隶属于 Anthropic。它会向 Claude Code 进程发送
> `SIGINT`，并可在你明确确认后改写本地会话 JSONL。请先阅读本文，先跑
> 测试，永远不要拿唯一一份重要会话做第一次实验。

## 它解决什么问题

极少数情况下，assistant 输出可能越过角色边界，继续生成类似下面的内容：

```text
这是原本正常的回答。

user[2026-01-02 09:22 UTC]
这里开始像用户一样继续说话……
system UserPromptSubmit hook additional context:
<TURN_ANCHOR>

call
<invoke name="Bash">
<parameter name="command">echo unexpected</parameter>
</invoke>
```

这不是用户真的发送了一条新消息，而是 assistant 把注入上下文、角色头或
hook 内容继续写进了自己的回答。污染后继续对话，错误分支还可能沿 JSONL
向后生长。

本项目提供两层处理：

1. **生成时急停**：全局 `MessageDisplay` hook 只识别结构性泄漏；命中后
   隐藏正在显示的污染后缀，并尽力向当前 Claude Code 进程发送 `SIGINT`。
2. **事后修复**：你明确选择一个已污染的 assistant 物理行后，小剪刀保留
   剪口前的正常正文，删除同一行污染后缀和它之后的全部物理行。

```text
assistant display batch
        │
        ▼
conservative automatic detector ──hit──► replace visible suffix + SIGINT
        │ no hit
        ▼
normal display

reviewed JSONL + physical line
        │
        ▼
permissive manual detector ──► preview SHA-256 ──► backup ──► atomic rewrite
```

## 为什么有两个检测器

自动和手动的误伤成本不同，不能共用一条宽规则。

### 自动 guard：保守

自动路径只认行首结构：

- `user[...]` / `human[...]`，且方括号内像时间戳或当前时间上下文；
- 这些角色头也支持可选时钟前缀，如 `user ⏰[2026-01-02 09:22 UTC]`；
- 独立的时间戳上下文行，支持可选 `⏰` 前缀；
- `[heartbeat 2026-01-02 09:22]` / `[心跳 2026-01-02 09:22]` 这类
  含 ISO 日期的 heartbeat 抬头，支持可选 `⏰` 前缀；
- 行首 `system<tag>`，角色名和标签必须直接相连，例如
  `system<system-reminder>` / `system<background-task-status>`；标签限
  3–61 个 ASCII 字母、数字或连字符，以字母开头，不带属性；
- `UserPromptSubmit hook additional context:`;
- `<TURN_ANCHOR>...`;
- 行首完整的旧式工具结构：可选 `call/count/court/course` 路由词，随后
  `<invoke|call name="…">`，并在 160 个空白字符内出现
  `<parameter name="…">`;
- JSONL 内 `role=user + isMeta=true` 的 malformed-tool retry。

正常回答里讨论单词 `user`、`usery`、`userv`，或者在句中引用
`` `<TURN_ANCHOR>` `` / `` `<invoke name="…">` ``，不会触发自动中断；
Markdown 行内代码和 fenced code block 也会先被等长遮住。单独出现
`<invoke>` 而还没有 parameter 签名时，guard 会等待后续 display batch，
不会抢跑。

新增的角色标签规则不匹配 `system <tag>`、`user<tag>`、任意角色文本，
也不会仅因一行出现 `⏰` 就中断。正常日程如
`⏰[Meeting 2026-01-02 09:22 UTC]` 不属于上述抬头结构。讨论这些结构时，
请使用行内代码或 fenced code block；独立、未加代码标记的相同抬头无法
与泄漏可靠区分。

### 手动小剪刀：激进

当你主动指定“这一条 assistant 行已经污染”后，手动检测器会把**最早出现
的、大小写不敏感的连续 ASCII `user` 四个字母**当作剪口：

- `user[...]`
- `usery...`
- `userv...`
- `USERoops...`
- 不在行首也照样命中

这意味着：如果正常前缀本身就在讨论 `user`，手动剪刀也会从那里开剪。
所以它默认只预览，真正应用必须带回预览生成的整文件 SHA-256。

## 系统要求

- macOS 或 Linux；
- Python 3.10+，只使用标准库；
- Claude Code 支持 hooks；
- 推荐使用已支持 `MessageDisplay` 的当前 Claude Code。

Anthropic 官方说明：`MessageDisplay` 只替换屏幕上显示的文本，不能修改
transcript，也不能直接阻止模型；本项目额外发送 `SIGINT`，但已经生成的
内容仍可能留在 JSONL，所以事后检查很重要。参见
[Claude Code Hooks Reference: MessageDisplay](https://code.claude.com/docs/en/hooks#messagedisplay)。

旧版本若忽略 `MessageDisplay`，`UserPromptSubmit` 启动的 JSONL watcher
仍可作为有限兜底，但它通常比屏幕事件更晚发现污染。

## 安装

先下载或 clone 本仓库，再进入仓库目录：

```bash
python3 -m unittest discover -s tests -v
python3 install.py --dry-run
python3 install.py
```

安装器会先展示计划并询问确认。它会：

- 把三个运行文件复制到
  `~/.claude/hooks/claude-output-guard/`；
- 在 `~/.claude/settings.json` 的 `MessageDisplay` 和
  `UserPromptSubmit` 数组中**追加**自己的 hook group；
- 保留所有已有 hook 和其他设置；
- 修改 settings 前，在
  `~/.claude/output-guard-backups/` 留一份私有备份；
- 创建 `~/.local/bin/claude-jsonl-scissors` 启动器。

如果设置了 `CLAUDE_CONFIG_DIR`，安装器会跟随该目录，而不是固定使用
`~/.claude`。

安装后完全退出并重新打开 Claude Code。

### 非交互安装

CI 或明确检查过 `--dry-run` 输出后：

```bash
python3 install.py --yes
```

不建议使用未经检查的 `curl | bash`。

### 升级已有安装

更新仓库后，重新运行上述测试、`python3 install.py --dry-run` 和
`python3 install.py`，再完全退出并重新打开 Claude Code。安装器会刷新
三个运行文件，保留已有设置并避免重复追加自己的 hook group。仅更新仓库
不会更新安装目录里的检测规则；无需先卸载。

## guard 运行时会做什么

- `MessageDisplay` 只接收 assistant 文本，不扫描你输入的真实 prompt；
- `UserPromptSubmit` 也不检查 prompt 内容，只从当前 transcript EOF 启动
  一个只读 watcher；
- 命中时把事件写入
  `~/.claude/output-guard-state/incidents.jsonl`；
- 日志记录原因、会话 ID、transcript 路径和中断结果，不记录整段回答；
- watcher 最长存活两小时，或在发现一次污染后退出。

临时关闭：

```bash
export CLAUDE_OUTPUT_GUARD_DISABLED=1
```

这只影响从该环境启动的新 hook 进程。

## 用 JSONL 小剪刀修复

### 0. 先停 Claude

先按 `Ctrl+C`、退出对应 Claude Code 会话，或确认它已经不再写文件。
不要对仍在写入的 transcript 动刀。

最近一次事件会告诉你 transcript 路径：

```bash
tail -n 1 ~/.claude/output-guard-state/incidents.jsonl
```

### 1. 找到污染所在的 assistant 物理行

用只读编辑器查看 JSONL，或用 `rg -n` 搜索你实际看到的泄漏片段。这里的
`--line` 是 **1-based 物理行号**，不是聊天消息序号。

不要把真实 transcript 上传到 Issue、网盘或在线 JSON viewer；它通常包含
完整私人对话和工具输入输出。

### 2. 先预览

```bash
claude-jsonl-scissors /path/to/session.jsonl --line 186
```

如果 shell 找不到该命令，使用完整路径
`~/.local/bin/claude-jsonl-scissors`，或直接运行安装目录里的
`jsonl_scissors.py`。

默认不会改文件。它会显示：

- 命中的 marker 和原因；
- 保留正文的尾部；
- 污染从哪里开始；
- 会删除多少物理行；
- 当前整文件 SHA-256；
- 一条可复制的正式应用命令。

### 3. 应用刚刚预览的版本

复制预览最后给出的完整命令。它大致如下：

```bash
python3 ~/.claude/hooks/claude-output-guard/jsonl_scissors.py \
  /path/to/session.jsonl \
  --line 186 \
  --mode trim-tail \
  --apply \
  --expect-sha256 <预览给出的64位SHA-256>
```

如果预览后 Claude 又写入了哪怕一个字节，SHA-256 或文件签名都会变化，
工具会拒绝，不会猜。

成功应用前，原文件会完整备份到 transcript 同目录的：

```text
.claude-output-guard-backups/
```

备份校验通过后，才会用同目录临时文件进行原子替换。

### marker 前没有正常正文

如果所选 assistant 行一开头就是污染内容，`trim-tail` 会拒绝。请往前找到
要撤回的**真实 user 轮次组首**，连同该轮的 attachment、thinking、assistant
和更晚内容一起删除。假设组首是第 184 行（不是上面的 assistant 第 186 行）：

```bash
claude-jsonl-scissors /path/to/session.jsonl \
  --line 184 \
  --mode truncate
```

然后复制它生成的带 SHA-256 应用命令。`truncate` 只接受顶层 `type=user`、
`message.role=user`、内容非空、非 sidechain / replay 的真实记录；
普通输入、心跳、工具返回 `tool_result` 都可以。连续真实 user 记录视为一组，
中间的元数据或重放记录不另开一轮；若选到第二条，它会拒绝并提示组首的物理行号。
这里的元数据记录是顶层 system / attachment 等类型；真实 user 即使带
`isMeta=true`（如心跳或客户端提示），仍是 user，也参与连续分组。
assistant / thinking / attachment / api-request-blob 内出现的 `role=user`
不算入口。它不会自动向前扩大删除范围。

所选组首及其后全部内容被删除，组首之前的原始字节严格保留。边界校验失败时
不会写文件，也不会创建备份。

### thinking 与工具边界

`trim-tail` 只接受顶层真实 assistant 行，不接受请求快照或 sidechain / replay 副本。
它保留 marker 前的正常 assistant 正文及它之前的 thinking，删除剪口
之后的所有内容。若同一物理行 marker 前已有 `tool_use`，或剪口后还有
`thinking` / `redacted_thinking`，会拒绝；请改从前面的真实 user 组首预览
`truncate`。不要改写正文中段又保留后续 thinking：那些 thinking 可能仍绑定旧前缀，
重放时可能触发前缀校验错误。

从整组 `tool_result` user 起点撤回是允许的，即使保留前缀中还有对应 `tool_use`。
某些 Claude Code 版本恢复时会补一条“中断 / 结果未知”的工具返回；这是客户端恢复
行为，不保证所有版本都相同。**删掉工具结果记录不会撤销工具已经执行的动作**；
重试前先核实实际结果。

完整撤回保留旧前缀，有机会复用缓存；TTL、缓存断点及恢复时的请求重建仍会影响
命中，不能保证一定命中。参见官方 [preserved thinking 前缀校验](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks)
与 [prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)。

## 恢复备份

确保 Claude Code 已停止，再把 `.claude-output-guard-backups/` 里的对应
`.bak` 文件复制回原路径。恢复前也建议先给当前文件另留一份副本。

本工具不会自动删除备份。

## 卸载

```bash
python3 uninstall.py --dry-run
python3 uninstall.py
```

卸载器只移除指向本项目 `guard.py` 的 hook command。即使同一 hook group
里还有别的命令，也会保留。安装文件会移动到
`~/.claude/output-guard-backups/uninstalled-files.*`，运行日志和 JSONL
备份不会删除。

卸载后重新打开 Claude Code。

## 验证与开发

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile src/*.py install.py uninstall.py
```

测试覆盖：

- 自动/手动检测器的误伤边界；
- 跨 display batch 的 marker；
- `system<tag>`、时钟/heartbeat 抬头的检测、剪尾及正常文本放行；
- 旧式 `<invoke>/<parameter>` 工具泄漏及 Markdown 代码示例放行；
- JSONL watcher 与 malformed retry；
- `usery/userv` 剪尾；
- SHA-256 stale-file 拒绝；
- 备份和原子替换；
- 安装幂等、保留第三方 hooks、精确卸载。

## 已知限制

- 这是针对特定“assistant 伪造角色/注入上下文”症状的防护，不是通用
  prompt-injection 防火墙。
- `SIGINT` 是 best effort；某些 IDE、wrapper 或容器环境可能找不到正确
  Claude 祖先进程。事件日志里的 `action` 会显示结果。
- `MessageDisplay` 的替换只影响屏幕；真实 transcript 必须另行核查。
- 手动工具只处理一条物理 assistant 行内的正文剪尾和整个 downstream
  tail，不尝试修复任意中间分支或复杂 tool pair。
- 当前版本未支持 Windows。

## 隐私与安全

- 运行时不发起网络请求；
- 不收集遥测；
- 不要在公开 Issue 中粘贴 transcript、session ID、绝对路径或 incident
  log 原文；
- 发布 bug fixture 前，把人物、域名、目录、token、工具参数和时间戳全部
  替换成虚构值；
- 详见 [SECURITY.md](SECURITY.md)。

## License

[MIT](LICENSE)
