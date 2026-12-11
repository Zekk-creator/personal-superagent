# Personal Superagent 项目交接

本文供下一个 Codex 窗口接手使用。当前目标由用户明确限定为**健身模块以外的底座稳定性与维护**。健身记录、训练草稿、复盘和训练历史已作为业务功能完成，除非用户改变范围，后续不要新增健身业务功能。

## 项目状态

- GitHub 仓库：https://github.com/Zekk-creator/personal-superagent
- 本地项目目录：/Users/zek/JX/work/面试/personal-Agent-superagent
- 默认分支：main
- 最新版本：v0.7.0 · 数据备份恢复与常驻压测
- v0.7 发布提交：f900d221408ac5fe6fd745bb82ab7aed1ee84234
- 当前工作区干净，已安装包为 personal-superagent 0.7.0。
- 最新 GitHub Actions 在提交 f900d22 上成功。CI 覆盖 Python 3.10 和 3.13。
- 许可证为 MIT。系统使用 Python 3.10+、SQLite 和 Ollama。Mac/Linux 是目标环境。

## 项目目的与设计

这是一个本地优先的个人 Super-agent 原型。SQLite 保存任务队列、事件、附件、决定、训练日志和未确认草稿。常驻服务调度彼此隔离的 Worker 子进程，模型通过 Ollama 的 HTTP Chat API 调用。README 是主要的用户文档。

基础结构：

- personal_agent/store.py 管数据库 schema、版本迁移、持久化任务队列、租约及文件锁。
- personal_agent/runtime.py 调度独立 Worker 进程，恢复退出、过期或被新输入取代的任务。
- personal_agent/model.py 封装 Ollama、线程上下文组装及线程限定工具。
- personal_agent/inbox.py 监视文本文件并将变更加入队列。
- personal_agent/workout.py 和 personal_agent/workout_draft.py 保存已完成的本地健身业务。
- personal_agent/maintenance.py 提供在线备份、校验和恢复。
- scripts/soak_runtime.py 用本地模拟模型做持续任务负载和资源采样。

CLI 通过系统安装的 personal-agent 入口调用，亦可用 python -m personal_agent。

## 已完成版本

- **v0.1** 搭建 CLI、Router/Worker、持久化任务与事件表、Ollama 集成、收件箱。
- **v0.2** 添加逐组训练日志、7 日复盘、线程限定的历史查询工具和待决定清单。
- **v0.3** 用本地规则把中文训练输入解析为可编辑草稿，确认后才正式入库。
- **v0.4** 增加训练日回看和从此前正式记录复用动作。
- **v0.5** 为训练草稿补上增组、删组、稳定行号及版本控制。
- **v0.6** 将 Worker 移到进程隔离，补充进程退出、任务版本、模型重试和数据库锁恢复。
- **v0.7** 增加 SQLite 在线备份、备份校验、安全恢复和持续负载测试脚本。

## v0.7 底座实现

数据库操作通过 tasks.sqlite3.maintenance.lock 的跨进程 shared/exclusive 锁协调。在线备份拿 shared lock，不会阻止服务中并发的数据库访问，利用 SQLite Backup API 建立一致快照，校验后安装。常规数据库访问也取得 shared lock。

Agent 服务通过 tasks.sqlite3.service.lock 取得 shared lock，多个服务可以并行运行。恢复需要 exclusive service lock，所以**所有 Agent 服务都必须停止**。恢复还取得 exclusive maintenance lock，检查当前没有 running 任务，验证源和临时数据库，在同目录完成替换准备，再原子替换正式文件。快照中当时为 running 的任务会清租约并回到 queued。

命令：

~~~bash
personal-agent db backup "$HOME/.personal-agent/backups/before-upgrade.sqlite3"
personal-agent db verify "$HOME/.personal-agent/backups/before-upgrade.sqlite3"
personal-agent db restore "$HOME/.personal-agent/backups/before-upgrade.sqlite3"
~~~

压测：

~~~bash
python3 scripts/soak_runtime.py --duration 3600 --rate 1 --sample 60
~~~

脚本利用本地 mock HTTP 模型每秒提交独立任务，采样服务与 Worker 进程树 RSS、文件描述符，并检查每项任务的交付数、SQLite integrity 和外键关系。当前资源采样使用 macOS/Linux 的 ps、lsof 或 /proc。

## 已验证

- 当前全量自动化测试：**56 项通过**，可用 python -m unittest discover -s tests -v 重跑。
- GitHub Actions：Python 3.10、3.13 均通过。
- 10 分钟常驻压测：每秒 1 项，600 个任务、600 次模型请求、600 次交付。任务均为 done，SQLite integrity 为 ok，外键违规为 0。
- 预热后 RSS 约 47.6–47.8 MB，文件描述符 14–16。采样点不多，这是一次 10 分钟观测，不构成跨日内存稳定性的证明。
- 另有两服务、8 Worker、12 个并发写入者和数据库锁/HTTP 503/强杀进程的故障压力测试。
- 用安装后的 v0.7 CLI 做过真实备份、校验、恢复往返。验证了任务、训练草稿和已入库的数据。
- 恢复活动服务、坏备份、外键或状态异常的数据库均有测试覆盖。恢复原子替换模拟失败后，当前数据库保持可用。

## 仍未验证的事项

- 没有做过 24 小时或更长的常驻压测。
- 没有直接模拟设备断电、SIGKILL 时 WAL 正处于写入后的恢复演练。
- 没有演练把备份复制到另一台机器或独立存储、再从异地取回恢复。
- 用户数据默认以明文保存在 SQLite。备份文件权限为当前账户私有，但异地加密和密钥生命周期尚未设计。
- 恢复只允许目标 schema 与当前版本完全一致。未来迁移前应先做 v0.7 备份并确认可恢复。
- POSIX fcntl 文件锁依赖 Mac/Linux。Windows 并未声明为支持平台。

## 接手后的工作顺序

继续聚焦基础设施，先把这些故障演练做完：

1. **24 小时常驻测试**。用 mock 模型按低速率发送任务。记录含预热点的内存、FD、任务时延和数据库文件尺寸，分别观察调度器与 Worker。遇到意外增长先定位和修复，再继续计时。
2. **WAL 异常中断恢复**。让多个 CLI 写入者与服务持续写 SQLite，在关键写入阶段直接 SIGKILL 整个进程组。重新启动后运行 integrity/foreign-key 检查，逐任务核对输入和交付，并验证没有重复回复或静默漏任务。
3. **异地备份恢复演练**。在一个目录创建备份，复制到隔离的另一目录或另一工作目录，检查权限和字节传输，再从副本恢复。对比任务、事件、附件、决策、训练日志及草稿数量和样例记录。
4. 依据证据修复故障，增加最小回归测试，更新此文档和用户 README。每版按用户要求详细汇报“做了什么、怎么做的、怎么验证、下一步准备做什么”，发布 GitHub release 并确认 CI。

长时间任务运行时，不要在终端持续轮询。用工具返回的 session id 间隔检查进度，并在长测试间向用户报告有意义的进展。

## 接手快速启动

~~~bash
cd "/Users/zek/JX/work/面试/personal-Agent-superagent"
git status --short --branch
.venv/bin/python -m unittest discover -s tests -v
git log -5 --oneline
~~~

已存在 .venv，不要提交虚拟环境或 personal_superagent.egg-info。更新发行版依赖时使用 uv pip install --python .venv/bin/python -e .。完整用户指南在 README.md。

新窗口可直接交代：“先阅读 HANDOFF.md 和 README.md，然后从‘接手后的工作顺序’第一项开始，持续负责底座稳定性。”
