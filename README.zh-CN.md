# myskill

[English](README.md) · 中文

我自己在用的 Claude Code skill。

| Skill | 作用 |
|---|---|
| [`job`](skills/job) | 让耗时长的命令你和 Claude 都看得见、管得了，需要处理时自动叫醒 Claude |
| [`shot`](skills/shot) | 让 Claude 看得见 Wayland 桌面：截图存成文件给它读，可缩放、可裁剪 |
| [`cc-peers`](hooks/cc-peers)（hook） | 同一仓库里有别的会话正在干活或占着 GPU 时提醒 Claude |

## 安装

```bash
git clone https://github.com/AO2233/myskill ~/Project/myskill
~/Project/myskill/install.sh            # 随时可以重跑；--uninstall 卸载
```

`install.sh` 会把每个 `skills/<name>` 链接到 `~/.claude/skills/<name>`，把 `job`、`job-top`、`shot`、
`cc-peers` 链接到 `~/.local/bin/`，并在 `~/.claude/settings.json` 里加上 job 和 cc-peers 的 hook（其他设置不动）。装完后新开一个 Claude Code 会话。

---

## job

### 它是干什么的

Claude 经常要跑几分钟到几小时的任务：训练、编译、安装、下载、跑测试、起服务。用普通方式跑，有三个问题：

1. **你看不见。** 后台命令没有窗口，你不知道它在干什么、跑到哪了。
2. **你插不了手。** 它问 `Proceed? [y/N]` 或者要密码时，没人能回答，只能一直卡着。
3. **Claude 不知道什么时候该看。** 要么傻等，要么反复查，要么干脆忘了；命令失败或卡死，Claude 很晚才知道，甚至一直不知道。

`job` 解决这三个问题。每个耗时命令作为一个 **job** 跑在自己的真实终端里（一个 tmux 窗口）：

- **你**在一个窗口 `job top` 里实时看到所有 job：进度条、速度、剩余时间，还有终端本身；可以进入终端打字，也可以暂停、停止、重跑。
- **Claude** 启动 job 后运行 `job wait`，只在 job 需要处理时才被叫醒：结束了、在等输入、卡住了，或者出现了它要等的那一行输出。
- **你们双方**都看得到对方做了什么：Claude 正在等的 job 被你停掉，Claude 会立刻知道。

job 不随 Claude 会话结束：关掉 Claude，明天回来它还在。

### 实际用起来是什么样

你让 Claude 微调一个模型，训练完再评测。Claude 运行：

```bash
job run train -- uv run train.py --epochs 3
job run eval --after train:ok -- uv run eval.py    # 排队：train 成功后才开始
job wait train                                     # 放在后台；这期间 Claude 可以做别的
```

运行 `job top`（或在应用启动器里搜 **jobs**）查看：

```
╭─ jobs ─────────────────────────────────────────────────────────────────────────────────────────╮
│    NAME            PROGRESS                                          RATE    ETA    AGE  PROJECT │
│ ●  train           ━━━━━━            32%  190/600 steps            2.0/s  3m25s  1m34s  lora    │
│ ○  └ eval          queued                 after train:ok                         1m30s  lora    │
│ ●  model-dl        ━━━━━━━━━━━━━━━━━━ 95%  499.0 MB / 522.7 MB   8.6 MB/s    2s  1m34s  models  │
│ ?  apt-upgrade     needs input            enter to answer                         3m2s  ~       │
│ ✗  unit-tests      exit 1                 FAILED tests/test_io.py::test_roundtrip 1m28s  app     │
│ ◆  claude pytest   running                collected 212 items                      12s  app     │
╰──────────────────────────────────────────────────── 2 running · 1 queued · 1 asking · 1 failed ─╯
╭─ train ──────────────────────────────────────────────────────────────────────────────────────────╮
│ Epoch 2/3:  32%|██████      | 192/600 [03:12<06:48, 2.0it/s, loss=0.342]                        │
╰───────────────────────── enter  open terminal  ·  uv run train.py · ~/Project/lora ──────────────╯
│ loss      █▇▆▅▄▄▃▃▂▂▂▁ 0.342                                                                       │
│ 14:02:11 agent  started                                                                            │
```

接下来会是下面某一种情况：

- **训练跑完。** `job wait` 返回退出码和最后几行输出；`eval` 自动开始；你收到桌面通知；Claude 读结果，继续往下做。
- **训练崩了。** 同上，但报告和通知会指出出错的那一行；`eval` 被取消。
- **它问了个问题**（`Overwrite checkpoint? [y/N]`）。`job wait` 返回并说明情况。Claude 用 `job send train y` 回答；如果要输密码，Claude 会请你进入该 job 的终端回答（`job attach train`，或在 `job top` 里选中它按 Enter），然后用 `job wait train --past` 继续等：job 结束或问了新问题时叫醒它，不会因为你正在回答的这个问题反复返回。
- **它卡住了**（3 分钟内没有输出，也没有 CPU、磁盘、网络活动）。`job wait` 返回"stalled"，Claude 看日志再决定怎么办。
- **你插手了**，在 `job top` 里把它停掉。Claude 的 `job wait` 立刻返回："用户停止了它"。

### 谁做什么

| | |
|---|---|
| **你** | 在 `job top` 里看（运行 `job top`，或在应用启动器里搜 **jobs**）。按 Enter 进入 job 的终端打字，`p` 暂停，`x x` 停止，`r` 重跑。会收到桌面通知。 |
| **Claude** | 四个命令：`job run`、`job wait`、`job ls`、`job log`（见下文）。skill 的 `SKILL.md` 告诉它何时、怎么用。 |
| **自动发生** | 即使 Claude 忘了用 `job`，它的后台 Bash 命令，以及已知耗时的前台命令（安装、编译、下载、`git clone`、训练），也会自动变成 job。每次你发新消息时，Claude 会收到一行提示，说明自上一轮以来它的 job 有什么变化。 |

### 命令

给 Claude（你也能用）：

```bash
job run NAME [--] CMD...            # 在当前目录启动；立刻返回（-f：跟随输出）
job wait NAME [-m RE] [-i S] [-t S] # 阻塞，直到结束、等输入、卡住，或输出匹配 RE（--past：越过当前这次等输入或卡住）
job ls                              # 本项目的 job（--all：所有项目）
job log NAME [-n N]                 # 带行号的输出，像 cat -n
```

`job wait` 的退出码：命令结束时是命令自己的退出码；超时、在等输入或卡住时是 124；job 不见了是 125；被你操作过是 126。报告第一行会写明是哪种；加 `--json` 时，字段 `why` 用一个词说明。124 沿用 `timeout(1)` 的超时码。

其他：

```bash
job send NAME y                     # 往终端里输入（并回车）；--keys C-c 发送按键
job stop|pause|resume|rerun NAME
job attach NAME                     # 在当前终端打开它的终端（ctrl-b d 退出）
job rm NAME... | --ended [--older-than DAYS]   # 删除已结束的 job；除此之外什么都不会删 job
job top                             # 实时总览
job help [wait|watch|after|report|probe|files]
```

NAME 可以是 job 的名字、id 或唯一的 id 前缀。会改变 job 的命令（stop、send、pause 等）只按当前项目里的名字查找；要操作别的项目的 job，请用 id。

### 进度：所有工具一视同仁

不为任何工具写专门代码。进度就是一串采样 `(已完成, 总量, 单位)`，百分比、速度、剩余时间和卡住检测都由它统一算出。采样来源按优先级：

1. **程序自己报告**：输出里的 `::job progress 3 10 files`、`::job metric loss 0.31`、`::job phase eval`、`::job eta 5m` 行（见 `job help report`）。Claude 写的脚本可以打印这些。
2. **普通输出**：`42%`、`400MiB/1.2GiB`、`step 192/600`、`ETA 3:12`，覆盖 tqdm、aria2c、curl、wget、pip、cargo 和大多数编译工具。
3. **探针（probe）**：任何读取输出并打印 `::job` 行的程序（见 `job help probe`）。

下载就是普通 job：`job run dl -- aria2c -c -x16 URL` 会显示大小、速度和剩余时间；按 `x x` 停止后按 `r`，就能断点续传（命令要带 `-c`）。

### 监视条件和依赖

监视条件（watch）是对 job 输出设的条件，你和 Claude 都能看、都能改。依赖是让一个 job 在另一个结束后再开始。

```bash
job watch add train nan -m 'nan|Traceback'              # 出现时通知
job watch add train guard -m 'loss=nan' --action stop   # 或直接停掉 job
job watch ls train                                      # 也会列出 Claude 的 `job wait` 条件
job watch edit train guard -m 'nan'                     # 不带选项则用 $EDITOR 编辑；job top 里按 e
job run eval --after train:ok -- uv run eval.py         # 排队；也可以 :fail、:any 或 train@WATCH
```

### job top

| 按键 | 作用 |
|---|---|
| `↑` `↓` / `j` `k` | 选择 job |
| `Enter` | 进入 job 的终端（回答提问、输密码、按 Ctrl-C）；`Ctrl-b d` 返回 |
| `p` / `x x` / `r` / `c` | 暂停或继续 / 停止 / 重跑 / 取消排队中的 job |
| `d d` | 删除已结束的 job（文件和日志） |
| `e` | 编辑选中 job 的监视条件 |
| `f` | 隐藏或显示 **claude** 行（会记住） |
| `q` | 退出 |

标着 **◆ claude** 的行，是没变成 job 的 Claude Code 自己的命令，前台、后台都算（短命令、按 ctrl+b 转到后台的命令、`sleep …` 循环）。它们跑满 3 秒后出现，显示输出和进度，结束后保留 10 分钟。这些行只读：`p` 和 `x x` 能暂停、停止它们，但没有终端可以打字。只有跑在 tmux 里的 job 才能输入。

### 状态栏

`job-hook statusline` 输出一行彩色文字，列出运行中和刚结束的 job（没有就什么都不输出）。在你的状态栏脚本里：

```python
import subprocess, os
line = subprocess.run(["python3", "-I", os.path.expanduser("~/.claude/skills/job/bin/job-hook"), "statusline"],
                      capture_output=True, text=True, timeout=3).stdout.strip()
```

在 `settings.json` 的 `statusLine` 里设置 `"refreshInterval": 10`，这样 Claude 空闲时状态栏也会刷新。

### 内部结构

由几个小程序组成，每个只做一件事，彼此通过文件共享状态而不是内存；每个文件只有一个写入者（见 [DESIGN.md](skills/job/DESIGN.md)）。你只需要敲 `job`，其余程序会自己运行。

| 程序 | 作用 |
|---|---|
| `job` | 命令行，给你和 Claude 用 |
| `job-exec` | 跑在 job 的终端里：把命令放进独立的 systemd scope 运行，输出写入 `out.log`，结束时写 `exit.json` |
| `jobd` | 计算进度、是否在等输入、是否卡住；判断监视条件；启动排队的 job；`status.json` 的唯一写入者 |
| `job-notify` | 根据事件发桌面通知 |
| `job-hook` | Claude Code 的 hook 和状态栏 |
| `job-top` | 实时总览（`job top` 会运行它）；单独成一个程序只是因为它依赖 Textual，要通过 `uv` 运行 |

`jobd` 和 `job-notify` 按需启动，闲置 10 分钟或代码更新后自动退出。文件放在 `~/.job/projects/<项目路径，/ 换成 ->/`：`events`，以及每个 job 的 `meta.json`、`out.log`、`run.json`、`exit.json`、`status.json`、`watch/`。所有 job 连同完整日志一直保留，直到你删除（`job rm`，或在 `job top` 里按 `d d`），不会自动删除。已结束 job 的终端窗口一天后关闭，这不会丢任何内容：`out.log` 里有终端显示过的全部输出。hook 和后台程序捕获的错误写入 `~/.job/errors.log`，`job ls`、`job top` 和状态栏会提示它。

测试：`python3 -m unittest discover -s skills/job/tests`（约 90 秒；使用独立的 `JOB_HOME` 和 tmux 服务，不会碰你的 job）。

### 依赖

- Linux、Python ≥ 3.11、tmux ≥ 3.2。有 systemd 用户会话时每个 job 跑在独立 scope 里（用 cgroup freezer 暂停）；没有时（`JOB_NO_SYSTEMD=1`）job 跑在其终端的进程组里。
- [`uv`](https://docs.astral.sh/uv/)，`job top` 需要
- `gdbus`，用于桌面通知
- macOS / Windows：暂不支持，见 [TODO.md](TODO.md)

### 须知

- 退出登录时 job 会结束。运行 `loginctl enable-linger` 可以让它们继续跑。
- job 的终端继承启动者的环境变量；分页器已关闭（`PAGER=cat`）。
- 所有 job 在独立的 tmux socket 上：`tmux -L job attach` 能看到全部。
- 设置项：`JOB_STALL`（多少秒没有任何活动算"卡住"，默认 180）、`JOB_HOME`（默认 `~/.job`）、`JOB_NO_WRAP=1`（hook 不再改写 Claude 的命令）。

### 已知局限

- 每秒都刷新进度行的工具（aria2c 和一些下载器）即使没有任何进展也算"有活动"，所以下载卡死时不会被报成"卡住"。
- 一个命令同时下载多个文件时，只显示第一个文件的进度。
- Claude Code 自己的命令（◆ 行）只能看和停止，不能输入，也不记录退出码。

---

## shot

Claude 看不到你的屏幕，X 工具（`import`、`xdotool`、Xephyr）也看不到 Wayland 桌面。`shot` 用 `gnome-screenshot` 截图并输出文件路径，Claude 直接读：

```
shot              全屏，缩到 1920 宽
shot -w           当前窗口
shot -d N         延时 N 秒
shot -c X,Y,W,H   原分辨率裁剪，看小字
shot -r           原分辨率
```

文件在 `~/.cache/shot/`，一天后删除。依赖 `gnome-screenshot` 和 ImageMagick。

---

## cc-peers

Claude Code 的会话之间能互发消息（`SendMessage`），但没有东西告诉一个会话：另一个会话正在改同一个仓库或在用 GPU。`cc-peers` 是 SessionStart 和 UserPromptSubmit hook：同一目录或同一 git 仓库（含 worktree）里有别的会话正在干活或占着 GPU 时，往 Claude 的上下文里加一段短提示，附上可以发消息的会话名。没有冲突时不输出；之后只在出现新的同伴时才提醒；空闲和已退出的会话不报。GPU 占用按进程祖先和 job id 归属。手动运行 `cc-peers` 可以看当前目录的情况。
