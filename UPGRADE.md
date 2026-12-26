# 原生运行时更新与恢复

> **1.2.0** 的 Windows / Linux x64 预构建包已包含新内核。旧 Hermes / 0.x 已停更。
> 新链路的验证边界见 [MIGRATION.md](MIGRATION.md)，旧版历史变更在 [CHANGELOG.md](CHANGELOG.md)。

## 从 1.1.3 升级到 1.2.0

1. 停止本实例并确认没有其他 writer。离线备份整个私有实例，至少包括配置、凭据、人格、`memory/`（连同 SQLite 的 WAL/SHM）、`sessions/`、`qq-native/`、`qq-channel/`、`automation/`、媒体和已有归档。另存外部知识库并核对备份可读性。不要在运行中只复制主数据库文件。
2. 核对 [1.2.0 下载页](https://github.com/jixiong398-blip/Agent-for-qqbot/releases/tag/v1.2.0) 的 `SHA256SUMS.txt`，完整解压到新目录。沿用原实例路径，运行新包 `update.bat` 或 `sh update.sh`，然后启动。不要混用两版的 Node、`node_modules`、Host 或 worker。建议先关闭 QQ 接入，在 Web 中确认配置，再按需启用。
3. 原生语料库首次被新 worker 打开时会补齐 `cognition_batches` 的 `attempts`、`dispatched_at`、`retry_once` 等缺失字段。已有计数和失败证据保留；旧库已达到上限的批次继续停派。若需完整恢复，停机并还原同一时间点的程序和私有数据，防止重复发送。
4. 可选 Live2D 查看器改用本地模型目录。自行备份有权使用的模型，按需重新安装查看器。旧配置中的 `manifest_url` 不再用于下载；更新不会替你迁移模型。
5. 使用 Bandori 的用户请核对知识库目录和来源。增量同步会为新拉取或更新的文章生成 Markdown。已同步且未变化的旧 JSON 不会自动补建；如需重新导入，请保留原库和同步状态，在独立目录从已授权来源分批同步，核对后再切换知识库目录。

### 仅为已排查的单个失败批次放行

先核对渠道错误、预算、网关和配置，确认已恢复并得到操作者授权。停 Host、做备份，再用只读 SQLite 查看器核对 `memory/qq-corpus.db` 中的 `id`、`state`、`attempts` 和 `retry_once`。仅适用于状态为 `failed`、次数至少 3、尚未放行且未被后续结算覆盖的批次。保持库和错误详情私有。

在 `hermes/core` 下用实例 Python 执行，替换下列占位符：

```text
python -m scripts.retry_cognition_batch --db "<语料库绝对路径>" --batch-id "<64 位小写十六进制批次 ID>" --expect-attempts <当前次数>
```

命令只写入指定行的 `retry_once=1`，不会立即调用模型。恢复在线后，下一次派发会消耗许可并增加原次数。再次失败会停派。若命令拒绝，请重新核对状态；不要清零、批量改库、删除失败记录或手动推进水位。3 次限制针对自动派发；模型多步调用、HTTP 重试及人工放行仍可能产生额外费用。

派发计数在模型执行前写入。如果持久化期间网关失联，已占用的次数保留，Host 暂停这次执行。耗尽的批次会阻挡同一记忆域后续批次，其他域可继续整理。升级后请同时更换 Host 与 worker，避免新旧处理逻辑混用。

## 从旧 Hermes 迁移

- 使用源码目录之外的**新私有实例目录**。不要把 `AGENT_QQBOT_HOME` 指向旧 home。
- 停止旧 QQ writer 后，按 README 配置新的 DSH + NapCat 链路；没有 Hermes fallback。
- 不自动导入旧 `.env`、YAML、数据库、sessions、日志、人格或生产计划任务。
  人格通过用户主动选择文件或向导正文保存；旧数据原样留存。
- 不执行历史 `UPGRADE_MAP`、旧脚本双写或复制整个 home 的流程。

## 更新源码与运行时

普通用户优先使用预构建包：停止本实例后完整解压新包，运行新包 `update.bat`（Windows）或
`sh update.sh`（Linux），再启动。两种入口最终都走同一个 `bootstrap.py` 分派。
运行时选择不会编译 / 联网安装依赖，不自动登录 QQ；已有 NapCat 登录目录不在未审核的更新中原地覆盖。
以下源码流程仅供维护者，不是用户前置步骤。

1. 停止本实例控制台和自有服务。保留私有配置、数据及恢复备份。
2. 人工检查并更新源码目录；本工具不会 `git pull`、reset、覆盖本地补丁或自动下载 GitHub 最新版。
3. 执行 `update.bat` / `python3 extras/scripts/bootstrap.py update`。
4. 安装器在新的 `runtimes/<内容指纹>-<随机标识>` 内装配**整个固定 DSH fork**，
   用上游锁文件和依赖补丁装配 Host/Web/UI/原生模块，不混装官方宿主。
   相同 fork/平台/Node/插件依赖配方已成功构建时，可复用私有原生依赖，仅生成新业务快照；首次仍需完整构建。
   复用记录写入安装回执；不要手工删除仍被新快照引用的旧 runtime 目录。
5. 成功后通过可恢复的 profile 依赖链接切换；manifest、前一运行时和切换回执保留。
   安装/源码编译不等于功能验证，不会自动启服。

依赖首次安装可能联网并编译；旧离线 Node/Electron 包不被当作兼容性证据。
固定版本、SHA 与来源在 `application.toml`；实例自选 endpoint/model/账号/路径不写回源码。

## 回滚与故障

- `python extras/scripts/bootstrap.py rollback`（Linux 用 `python3`）：在所有自有服务停止后
  选择前一个已安装运行时，不启动它，不回退数据库/session schema，不撤销已经发生的 QQ/Qzone 效果。
  先核实数据格式兼容，不能把“切回代码”当成完整数据恢复。
- 依赖下载/编译失败保留诊断目录，未完成运行时不被选为活动版本。
- 断电等中断切换会保留 `private/runtime-switch.json`，启动器拒绝冒充切换完成；
  `recover-runtime` 命令只恢复回执中已知的依赖链接与 manifest，不扫描/删除其他路径。
- `doctor` 只读本地配置、工具版本和源码指纹，不建 home、不请求模型/QQ，也不是测试套件。
- `Stop-All.bat` 只请求本实例鉴权控制台停止自有进程；未运行的控制台或未知端口不会触发杀进程。

## 1.1.3 升级说明

- 配置、人格、数据库和登录目录仍与程序分离；不自动更换模型、供应商或现有上下文/输出预算。
- QQ 回复从 final-only 改为已提交正文的阶段发布，仍使用同一授权、取消与发送回执链路；不是逐 token 外发。
- 摘要上限按每个配置模型的输出能力和剩余上下文计算，最高 65536；小窗口配置会自动缩小，不预留供应商宣传的最大输出值。
- 绘图为显式配置的可选扩展，默认只允许主人；升级不会自动开放群成员或复用文字模型 Key。
- 固定 pi-ai 的兼容补丁进入原生构建与 portable 导出。缓存复用只读取已完成补丁的原始运行时；不要删除仍被新版本依赖链接引用的旧目录。

## 原生模型设置的保存与应用

DSH 设置页面“保存”仅保存草稿；“应用”排队给实例 supervisor。
supervisor 先核对工作静默及配置指纹，暂停 QQ 入口后再次检查，才重启 Web→Gateway。
新输入竞态时保留原任务；失败保留操作记录和配置备份，并尝试恢复前一配置。
新鲜 Host/通道就绪后才标记 applied，不通过 systemd/root oneshot 提权。

文件事务与实际服务验收的范围分开记录在 [VALIDATION.md](VALIDATION.md)；不沿用 Linux 历史生产记录作新链路的通过证据。
