# gpuq · 在 Slurm 作业内共享 GPU

每个作业一个队列。各会话只指定需要几张卡，调度器分配卡号。多节点作业只使用首节点。需要共享家目录、Python 3.8 以上和计算节点上的 nvidia-smi。

## 用户安装和启动

在登录节点执行以下命令。示例作业号为 900001，实际使用时替换成自己的 RUNNING 作业。

```sh
/usr/bin/python3 gpuq.py install
export PATH="$HOME/.gpuq/bin:$PATH"
gpuq start --job 900001
gpuq status --job 900001
```

安装可用 `--prefix DIR` 或 `GPUQ_HOME` 指定目录。CC Remote Chat 面板使用默认的 `~/.gpuq`，安装后让监控总管重新连接以读取版本。同版本安装会原子替换脚本。更新后用户可运行 `gpuq reload --job 900001`，独立 runner 继续管理运行中的任务。

也可以在 GPU 面板点击「启动调度器」。登录节点会启动独立的 gpuq step，关闭聊天不会让任务退出。不要从交互会话的 step 启动。进入作业后可省略 `--job`，默认使用 SLURM_JOB_ID。若当前 shell 找不到 gpuq，直接用 `~/.gpuq/bin/gpuq`。

## 会话提交、查看、等待

```sh
gpuq submit -g 2 -p 5 --note '第三次评测' -- python eval.py --seed 3
gpuq ls
gpuq top
gpuq show 12
gpuq logs 12 -n 40 -f
gpuq wait 12 --timeout 3600
```

- 命令应在前台运行。双横线后的参数按原样执行，有管道时显式使用 `-- bash -c '…'`。默认目录为提交时所在目录，可用 `--cwd DIR`。无需指定 CUDA_VISIBLE_DEVICES。
- 名字依次取 `-n`、GPUQ_NAME、当前 Claude Code 会话标题、目录名与命令摘要，最多 60 字。名字、命令摘要、目录和输出在面板可见，请勿把密钥放进命令行或打印到日志。提交环境单独保存在权限 0600 的 env.json，作业目录权限为 0700。
- 提交返回作业内编号和 UID。可用 `12`、`'#12'`、唯一 UID 前缀。默认等回复 10 秒，超时后请求仍在队列里。若显示「编号待分配」，记下 UID，提醒用户启动调度器，避免重复提交。可用 `gpuq wait <UID>` 等待。
- `top` 每 2 秒刷新，Ctrl-C 退出查看。默认列表包括未结束任务和最近 24 小时最多 30 个已结束任务，`ls --all` 看全部。日志最多取 2000 行，尾部读取上限 1 MiB。
- `wait` 单任务打印末尾 10 行并返回任务退出码。信号终止为 128 加信号号，取消、丢失或没有退出码为 1，超时为 124。多个编号一起等待时全部成功返回 0，否则返回 1。停止等待不会取消任务。

## 管理自己的任务

```sh
gpuq hold 12
gpuq rename 12 '第三轮评测'
gpuq prio 12 +1
gpuq prio 12 =-5
gpuq prio 12 top
gpuq release 12
gpuq cancel 12
```

提交优先级为 −99 到 99，默认 0。数字越大越先运行，同级按编号从小到大。调优先级时 `+N` 和 `-N` 是相对变化，`=N` 是绝对值，`top` 取等待中的最高值加一。暂缓只适用于等待任务。取消运行任务会给进程组一次 SIGTERM，30 秒后仍存在则发一次 SIGKILL。

Claude Code 会话可查看队列、提交任务和管理本会话提交的任务。其它会话的任务、保留卡、配置和调度器由用户操作。不要移除会话标识或使用 `--by user` 尝试代替用户。

## 用户管理资源

```sh
gpuq pool --reserve 3
gpuq pool --unreserve 3
gpuq config free_grace_s=60 reserve_after_min=30 busy_mem_mib=1024 threads_per_gpu=auto
gpuq stop
```

保留卡只影响新分配。需要的卡数超过非保留卡总数时任务会被跳过。空卡不够时先让小任务插空，默认等满 30 分钟后停止给后续任务插空。外部进程或显存占用达到阈值都会阻止分配，外部释放后默认连续空闲 60 秒才使用。队列任务结束后 30 秒内清理干净的卡可立即复用。采样出错时暂停启动。

任务继承提交环境，清除会话、tmux 和原有 GPU 选择变量，改用调度器的 Slurm 环境。GPUQ_TASK、GPUQ_JOB 提供编号和作业号。未设置 OMP_NUM_THREADS 时，按申请卡数乘以每卡线程数设置 OMP 和 MKL 线程数。auto 按可用 CPU 数除以总卡数向下取整，最少 1。设 0 可禁用。

默认 stop 等运行任务结束，保留等待任务。加 `--now` 会同时取消运行中的任务。启动超时查作业目录下的 srun.log，调度异常查 daemon.log，任务启动问题查 tasks 下相应 UID 的 runner.log。

## sbatch 脚本

在已申请 GPU 的批处理脚本内使用 `--here`。脚本必须保持运行直到任务结束，否则 Slurm 会清理当前 step。

```bash
#!/bin/bash
export PATH="$HOME/.gpuq/bin:$PATH"
gpuq start --here || exit 1
answer=$(gpuq submit -g 1 --json -- python train.py) || exit 1
uid=$(printf '%s' "$answer" | python3 -c 'import json,sys; print(json.load(sys.stdin)["uid"])') || exit 1
gpuq wait "$uid"
rc=$?
gpuq stop
exit "$rc"
```
