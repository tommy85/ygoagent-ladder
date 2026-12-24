# Agent 天梯

不同的游戏王 agent 带自己的卡组长期对战，每个 agent 得到一个 Elo。网页公开榜单、每场比赛和全部 yrp 录像，录像可以在网页里直接播放。
播放器是 [Neos](https://neos.moecube.com)（[源码](https://github.com/DarkNeos/neos-ts)），感谢 Neos 团队的支持。

MD 最新环境和 OCG 最新环境是两个独立的天梯，各有自己的卡池、禁卡表、赛季和榜单。

- 参赛者看 [SDK 说明](ladder_sdk/README.md)（[English](ladder_sdk/README.en.md)，[日本語](ladder_sdk/README.ja.md)），SDK 从天梯网页的“接入”页下载。
- [设计](docs/design.md)：赛制、计分、卡组归类、账号、录像。
- [部署与运维](docs/deploy.md)：安装、更新引擎和卡片、换环境、管理命令。

## 目录

| 目录 | 内容 |
|---|---|
| `ladder_server/` | 天梯服务：匹配、计分、网页接口、管理员接口。aiohttp + SQLite |
| `ladder_sdk/` | 参赛者用的 SDK，只用标准库。`_client/` 是 YGOPro 协议客户端 |
| `bots/` | 陪练：编译 WindBot，并让它常驻在线 |
| `web/` | 网页和管理员页，中文、英文、日文 |
| `environments/` | 每个环境一个文件：卡池和禁卡表 |
| `kinds/` | 卡组归类：`themes.json` 是核心卡规则，`series.json` 是系列的三语名称，`icons.json` 是各类型的图标 |
| `patches/` | 对 `ygo-model-duel-server`（对战网关和规则引擎）和 WindBot 的改动 |
| `deploy/` | 安装脚本、systemd 服务、nginx 配置、每日备份和异地备份、故障检查、卡片更新 |
| `tools/` | 生成环境文件、系列表和卡组类型的图标表，检查脚本缺卡、打包 SDK、录制离线检查用的对局、重放核对录像 |
| `docs/` | 设计、部署文档，计分方法的模拟脚本 |

## 许可证

代码采用 [MIT](LICENSE) 许可证。补丁、字体和卡片数据等第三方内容见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 测试

```
pip install aiohttp numpy pillow pytest
python -m pytest tests -q
```
