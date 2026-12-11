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

`install.sh` 会把每个 `skills/<name>` 链接到 `~/.claude/skills/<name>`，把 `job` 装进 `~/.local/bin/`（有 cargo 就编译，否则下载），把 `shot`、
`cc-peers` 链接到那里，在 `~/.claude/settings.json` 里加上 job 和 cc-peers 的 hook（其他设置不动），并把全局指令
[`claude/CLAUDE.md`](claude/CLAUDE.md) 链接到 `~/.claude/CLAUDE.md`（原有的会保存为 `CLAUDE.md.bak`）。装完后新开一个 Claude Code 会话。

---

## job

### 用来做什么

Claude 经常启动要跑几分钟到几小时的东西：训练、编译、安装、下载、测试、服务。按普通方式跑，有三个问题：

1. **你看不见。** 后台 shell 没有窗口，不知道它在干什么、跑到哪了。
2. **你插不了手。** 它问 `Proceed? [y/N]` 或要密码时，没人能回答，只能干等。
3. **Claude 不知道什么时候该看。** 要么傻等，要么轮询，要么忘了。

`job` 是你和 Claude 之间的一层薄薄的透明层，解决这三个问题。每个耗时命令作为一个 **job** 跑在自己的真实终端里（一个 tmux 窗口）：

- **你**在一个窗口 `job top` 里实时看到所有 job：进度条、速度、剩余时间，还有终端本身；可以进入终端打字，也可以停止、重跑。
- **Claude** 启动 job 后运行 `job wait`，只在 job 需要处理时才被叫醒：结束了、在等输入、卡住了，或者出现了它要等的那一行输出。

job 不随 Claude 会话结束：关掉 Claude，明天回来它还在。它是一个静态二进制，支持 Linux 和 macOS，没有守护进程。

### 用起来是什么样

```bash
job run train -- uv run train.py --epochs 3
job wait train                                     # 放在后台；这期间 Claude 可以做别的
```

`job top`：

```
╭ jobs ──────────────────────────────────────────────────────────────────────────────────────────╮
│  NAME            PROGRESS                                          RATE      ETA     AGE  PROJECT │
│● train           ━━━━━━━━━━━━━━  32% 192/600                       2.00/s  3m25s   1m34s  lora    │
│● model-dl        ━━━━━━━━━━━━━━  95% 499.0 MB / 522.7 MB         8.6 MB/s     2s   1m34s  models  │
│? apt-upgrade     needs input         ⏎                                              3m2s  ~       │
│✗ unit-tests      exit 1              FAILED tests/test_io.py::test_roundtrip        1m28s  app     │
╰────────────────────────────────────────────────────────── 2 running · 1 asking · 1 failed ╯
╭ train ──────────────────────────────────────────────────────────────────────────────────────────╮
│Epoch 2/3:  32%|██████      | 192/600 [03:12<06:48, 2.0it/s, loss=0.342]                         │
╰──────────────────────────────────────────────────── uv run train.py --epochs 3 · ~/Project/lora ╯
╭──────────────────────────────────────────────────────────────────────────────────────────────────╮
│loss      █▇▆▅▄▄▃▃▂▂▂▁ 0.342                                                                       │
╰──────────────────────────────────────────────────────────────────────────────────────────────────╯
load 3.1   gpu 98%   mem 14/31G                         ⏎ attach   x stop   r rerun   d delete   q quit
```

接下来会是其中一种情况：

- **训练跑完或崩了。** `job wait` 返回退出码和最后几行输出；崩了的话还会指出最可能的报错行。Claude 读结果，继续往下做。
- **它问了个问题**（`Overwrite checkpoint? [y/N]`）。`job wait` 返回并说明情况，只报一次。Claude 用 `job send train y` 回答；要输密码的话，Claude 会请你进入该 job 的终端回答（`job attach train`，或在 `job top` 里选中它按 Enter），然后再等：下一次等待会在 job 结束或问了新问题时叫醒它。
- **它卡住了**（3 分钟没有输出也没有 CPU 活动）。`job wait` 返回 "stalled"，Claude 去看日志。
- **你插手了**，把它停掉。Claude 的 `job wait` 返回 "stopped by user"，下一轮提示里也会告诉它。

### 命令

```
job run NAME [--] CMD...            # 在当前目录启动；立刻返回（-f：跟随输出）
job wait NAME [-m RE] [-i S] [-t S] # 阻塞，直到结束、等输入、卡住，或输出匹配 RE
job ls [NAME] [--all]               # 本项目的 job（--all：所有项目）
job log NAME [-n N] [-f]            # 带行号的输出，像 cat -n
job send NAME y                     # 往终端里输入（并回车）；--keys C-c 发送按键
job stop NAME...                    # SIGTERM，--grace 秒后 SIGKILL；所有进程都退出后才返回
job rerun NAME [-- CMD]             # 在同一目录再跑一次
job attach NAME                     # 在当前终端打开它的终端（ctrl-b d 退出）
job rm NAME... | --ended [--older-than DAYS]   # 删除已结束的 job；除此之外什么都不会删 job
job top                             # 实时总览
job help [wait|report|files]
```

`job wait` 的退出码：命令结束时是命令自己的退出码；匹配到是 0；超时、在等输入或卡住时是 124（沿用 `timeout(1)`）；job 不见了是 125。报告第一行会写明是哪种，`--json` 用一个词给出。

NAME 指本项目里最新的同名 job（项目是 git 工作树，否则是目录）；本项目没有时，指唯一一个有这个名字的其他项目里的 job。也可以写 id 或唯一的 id 前缀。

job 以 `pipefail` 运行（`make | tail` 里 make 失败就算失败）；它的 shell 结束时，留在后台的进程会被一并停掉，job 不会留下残留进程。

### 进度

对所有工具都用同一套方法从输出里读出进度、速度和剩余时间：`N%`、`a/b` 大小、`step N/M`、tqdm、ETA 字样。脚本可以打印 `::job progress 3 10 files`、`::job metric loss 0.31`、`::job phase eval`、`::job eta 5m` 这样的行来精确报告（见 `job help report`）；`job top` 会给每个 metric 画一条小曲线。

### 在 Claude Code 里自动发生的事

- 即使 Claude 忘了用 `job`，它的后台 Bash 命令，以及已知耗时的前台命令（安装、编译、下载、`git clone`、训练），也会自动变成 job（`JOB_NO_WRAP=1` 关闭）。
- 每次你发新消息时，Claude 会收到一行提示，说明自上一轮以来它的 job 有什么变化。
- Claude 结束一轮时，如果它的 job 还在跑、又没有东西会唤醒它，会收到一次提醒；要不要等由它自己决定。
- 状态栏：`job hook statusline` 输出一行彩色的运行中和刚结束的 job（在 `statusLine` 上设 `"refreshInterval": 10`，Claude 空闲时也会刷新）。

### job top

| 按键 | 作用 |
|---|---|
| `↑` `↓` / `j` `k` | 选择 job |
| `Enter` | 进入 job 的终端（回答提示、输密码、Ctrl-C）；`Ctrl-b d` 返回 |
| `x` / `r` / `d d` | 停止 / 重跑 / 删除已结束的 job |
| `q` | 退出 |

### 怎么实现的

一个二进制 `job`；一个 tmux 服务器 `tmux -L job`，每个 job 一个窗口。每个窗口里的 `job __exec`（记录器）把终端内容复制到 `out.log`，运行命令，观察它，并记录它怎么结束。没有守护进程：每个文件只有一个写入者（[DESIGN.md](skills/job/DESIGN.md)）。文件放在 `~/.job/projects/<项目>/`。job 连同完整日志一直保留，直到你删除；已结束 job 的终端一天后关闭，不丢任何东西。hook 和记录器捕获的错误写进 `~/.job/errors.log`，`job ls` 和状态栏会提示。

测试：`cargo test` 和 `python3 -m unittest discover -s skills/job/tests`（约一分钟；用私有的 `JOB_HOME` 和 tmux 服务器，不碰你的 job）。测试只调用二进制，所以 Linux 和 macOS 用同一套。

### 依赖

- Linux 或 macOS，tmux ≥ 3.2
- 编译需要 Rust（`cargo`）；没有的话 `install.sh` 会下载发布的二进制
- Linux：有 systemd 用户会话时，关掉启动它的终端 job 也不会死（`loginctl enable-linger` 让它在注销后也继续）

### 值得知道

- job 的终端继承启动者的环境；分页器是关的（`PAGER=cat`）。
- job 用自己的 tmux socket：`tmux -L job attach` 能看到全部。
- 设置：`JOB_STALL`（多少秒没有输出也没有 CPU 算"卡住"，默认 180）、`JOB_HOME`（默认 `~/.job`）、`JOB_NO_WRAP=1`（hook 不改写 Claude 的命令）。
- 每秒重画进度行的工具即使没在动也算活跃，所以卡住的下载不会被报为 stalled。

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
