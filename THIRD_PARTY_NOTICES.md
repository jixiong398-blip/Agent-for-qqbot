# 第三方来源与许可边界

本文件记录来源，不替代各组件的完整许可证，也不是组合分发许可已通过的结论。

| 组件 | 来源/参考版本 | 保留的许可 |
|---|---|---|
| 原模板分发内容 | QQBot Contributors | 根级 `LICENSE`（MIT），仅适用于其覆盖的内容 |
| Hermes 衍生内容与历史归属 | Nous Research / Hermes Agent | `hermes/core/LICENSE`（MIT） |
| Soyo QQ channel | AsunaCognitionCore `@asuna/napcat-qq@0.2.0`，参考 commit `a89c945a8560e3d7bf702d0815ee91ed7b2a1363` | `hermes/core/soyo/qq/LICENSE`（GPL-3.0-only）及 `NOTICE.md` |
| Asuna UI 复用与适配 | AsunaCognitionCore commit `4b4ddfa0a56b288e85fb22dd9a2a6db80f532abc` | `hermes/core/soyo/dsh/asuna-ui/LICENSE`（GPL-3.0-only）；保留 vendor 源码与版权头 |
| Bot DSH Host 与 Dashboard 接缝（内部兼容 namespace 为 `soyo`） | 本地独立适配模块 | 各自目录 `LICENSE`（MIT） |
| 原生 DSH / Cordis / 上游 Web | `eamars/deepseek-harness` 的 `asuna/0.2.3-alpha.3`，commit `66866084ca25d67f76571c01122fe993b05dc4c2` | 保留完整对应源码、依赖与原始许可证，含 Web Chat、Renderer、Compaction Basic |
| Responses 兼容补丁所针对的 SDK | `@earendil-works/pi-ai@1.3.0` / `earendil-works/pi`，由 `@deepseek-ai/dsh-llm-pi-ai@0.2.3-alpha.3` 使用 | 保留各包 MIT 原始许可。`soyo/app/install.py` 中的 `responses-compat-v2` 处理工具终态参数回退与有限脱敏 cause 诊断；旧 1.1.0 仅保留兼容处理 |
| 预构建 Python | python-build-standalone CPython 3.12.15，20261013 | 随包保留 Python 发行物的原始许可；`application.toml` 固定资产与摘要 |
| 预构建 Node | 使用已验证固定 fork 构建的同平台运行时，版本写入 manifest | 须保留原始 Node 许可及其第三方通知 |
| 干净 NapCat 组件 | NapNeko/NapCatQQ 4.18.38 官方 Release | 固定 URL / SHA-256；依其原许可及附带 QQ 组件各自权利，不含维护者账号数据 |

AsunaCognitionCore 上游：<https://github.com/eamars/AsunaCognitionCore>。
DSH / Cordis 等外部运行依赖仍需各自的版本锁定、来源和原始许可；本次同步未导入完整
依赖树到公开工作区。安装器在私有实例中构建并记录固定源码、原始 lock 与部署根覆盖后的 lock 摘要；
实际安装/运行验证不代替组合许可及对应源码分发审查。
Live2D 的 Electron、PIXI/Cubism 与可选模型素材、NapCat/QQ 等继续适用各自归属；
源码 staging 不包含模型、QQ 登录状态或第三方离线二进制包，不能据此授予素材再分发权。
预构建包包含运行依赖，保留 fork 对应源码归档和可取得的原许可。组合分发和 QQ 二进制的许可审查仍未完成。

不能用根级 MIT 标签覆盖 GPL 组件，也不能据此宣布整个历史项目重新许可。
公开打包前还需确认组合分发、对应源码、生成产物和依赖兼容义务。

Bandori 和 Bangear 同步入口仅提供程序。网站文字、图片、人物及设备资料仍归原权利人；请自行核对站点条款与授权。仓库不提供抓取成果、私人知识库、角色模型或旧素材包处理脚本。

## 1.2.0 的分发材料与边界

- NapCat 历史源码归档仅作为来源保全，pin 见 `third_party/napcat-source.json`；独立维护源码不随 Bot 公开源码候选分发，也不由本版本编译或更换。
- 已核对的 NapCat 原许可标题为 **Limited Redistribution License for NapCat**，含非商用、来源/版权/完整许可保留和修改源码不得公开等条款；这些条款及 QQ 组件各自权利尚未完成组合分发审查。源码归档存在、摘要正确或自用授权均不是公开分发许可。
- 源码白名单不包含旧 `modules/napcat/` 运行文件、独立维护仓、登录数据和模型素材；GitHub 源码提交也必须排除这些文件，不能只依赖预构建脚本的白名单。
- GPL 组件的修改源码及构建/安装材料应与相应二进制版本一起提供并满足各自义务；固定 DSH 源码 tar 或一份 MIT 通知不能替代全部依赖的对应源码审查。
- NapCat 原始完整许可另存于 `third_party/NAPCAT-LICENSE.txt`，预构建包在 `licenses/NAPCAT-LICENSE` 保留副本；来源与版权不由 Bot 的 MIT 覆盖。
- 预构建包保留各依赖原始许可、固定 DSH 源码归档及 `licenses/SOURCE-AVAILABILITY.json`。随包依赖及其原始许可声明见 `licenses/DEPENDENCY-INVENTORY.json` 和各包内的许可文件。
