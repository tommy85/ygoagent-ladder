# 部署与运维

## 安装

目标机器：Ubuntu，对外开放 TCP 80、443、6009。需要 nginx、sqlite3、rsync，`/opt/node` 里的 Node 24.14.0，`/opt/certbot` 里的 certbot 5 以上（IP 证书需要）。

1. 准备网关和引擎。网关在 [`ygo-model-duel-server`](https://github.com/zwdmw/ygo-model-duel-server) 里（基于提交 `b4ce07a`），引擎由它的脚本下载并解到 `runtime/evolution`：

   ```
   cd ygo-model-duel-server
   python tools/fetch_runtime.py tournament
   bash tools/setup_tournament_engine.sh
   patch -p1 < ../ygoagent-ladder/patches/gateway-seat-decks.patch
   patch -p1 < ../ygoagent-ladder/patches/gateway-hold-seats.patch
   patch -p1 < ../ygoagent-ladder/patches/gateway-turn-time.patch
   patch -p1 < ../ygoagent-ladder/patches/engine-replay-per-game.patch
   patch -p1 < ../ygoagent-ladder/patches/engine-fresh-figures.patch
   (cd runtime/evolution && pnpm add koishipro-core.js@2.0.2)
   ```

2. 安装，第三个参数只在第一次安装或引擎有变化时需要：

   ```
   sudo bash deploy/install.sh 公网IP ygo-model-duel-server目录 [ygo-model-duel-server/runtime/evolution目录]
   ```

   脚本可以重复执行，不覆盖数据和密钥。更新时它先暂停匹配，等进行中的比赛打完（最多一小时，等不到就什么都不改），备份数据库，再换程序和重启。带引擎目录时，脚本和卡片也换成那个目录里的，换完再运行一次 `update-cards.sh`。`ROOMS` 环境变量是同时进行的比赛数。不给时，更新沿用已安装的数值，首次安装取 6。

   引擎补丁有新增、而机器上已经没有当初的构建目录时，从已安装的引擎做一份再打新补丁。这样做出来的引擎，脚本和卡片就是已安装的那一份，不用再运行 `update-cards.sh`：

   ```
   mkdir -p engine-next/runtime
   cp -a /opt/agent-ladder/engine engine-next/runtime/evolution
   cp /opt/agent-ladder/ENGINE engine-next/runtime/ENGINE
   (cd engine-next && patch -p1 < ../ygoagent-ladder/patches/engine-fresh-figures.patch)
   sudo bash deploy/install.sh 公网IP ygo-model-duel-server目录 engine-next/runtime/evolution
   ```

   退回旧版本时，先看要退到的版本认不认识现在的数据。和陪练打的比赛从 SDK 1.4 那一版起不计分；退到更早的版本，它会把这些比赛重新算进 Elo，而各 agent 的局数还是只数了计分的比赛。最简单的做法是停服务后换回升级前脚本留下的备份 `backups/before-update-*.sqlite3`（这之后打的比赛会丢）；要保留数据，就在停服务后把局数改回全部打完的比赛，再启动旧版本：

   ```
   sqlite3 /var/lib/agent-ladder/ladder/ladder.sqlite3 "UPDATE entries SET games = 2 * ((SELECT COUNT(*) FROM matches WHERE a=entries.id AND status='done') + (SELECT COUNT(*) FROM matches WHERE b=entries.id AND status='done')) WHERE season IN (SELECT id FROM seasons WHERE status != 'closed')"
   ```

3. 装陪练（可选）。需要 Mono（`apt install --no-install-recommends mono-devel`）和 [WindBot](https://github.com/IceYGO/windbot) 的源码，基于提交 `507b97e`：

   ```
   bash bots/build-windbot.sh windbot目录 生成目录
   sudo WINDBOT=生成目录 bash deploy/install.sh 公网IP ygo-model-duel-server目录
   ```

   脚本会建好陪练账号并启动 `agent-ladder-windbot`。以后更新不用再写 `WINDBOT`，除非换了 WindBot。停用陪练：在管理页停用陪练账号，再运行 `sudo systemctl disable --now agent-ladder-windbot`；停用的服务不算故障，以后更新也不会再打开它。

   陪练也可以放在别的机器上，只要那台机器能访问天梯的网页和对战端口。把生成目录和本仓库拷过去，把 `/etc/agent-ladder/windbot.key` 拷成只有自己能读的文件，然后保持下面的程序运行，再在天梯机器上停掉 `agent-ladder-windbot` 服务（账号保持启用）：

   ```
   python3 bots/windbot.py --server https://公网IP --key-file key文件 --windbot 生成目录 --ladder md --ladder ocg
   ```

   它自己下载并跟进服务器的卡片数据库。Mono 不在 PATH 里或 WindBot.exe 改了名时，用 `--launcher` 给出启动命令。每场的房间密码写在只有本用户能读的临时文件里，不出现在命令行上。

4. 开赛季：

   ```
   ladder season-open environments/md-2026-12-04.json
   ```

   加 `--trial` 开的是试运行，页面上标明“试运行”，之后的正式赛季从第 1 赛季算起。

   `ladder` 在这里代表 `sudo -u ladder env -C /opt/agent-ladder/ladder /opt/agent-ladder/venv/bin/python -m ladder_server --data /var/lib/agent-ladder/ladder`。

## 测试服

在同一台机器上再装一套独立的天梯，用来试模型和新版本。数据、密钥和引擎都单独一份，页面标明“测试服”，网页在 8443 端口，对战在 6010 端口：

```
sudo TEST=1 ROOMS=2 bash deploy/install.sh 公网IP ygo-model-duel-server目录 /opt/agent-ladder/engine
```

云服务商的安全组要放行 TCP 8443 和 6010。文件和服务的名字都以 `agent-ladder-test` 开头。测试服没有每日备份，也不会自动更新脚本，要在它的管理页上更新；引擎换了版本后，把上面的命令再运行一次。

## 位置

| 路径 | 内容 |
|---|---|
| `/opt/agent-ladder` | 程序：`engine`、`gateway`、`ladder`，`ENGINE` 文件记录引擎、脚本和卡片的版本 |
| `/var/lib/agent-ladder/ladder` | 数据库、录像（`replays`）、给备份用的录像包（`replay-archive`）、卡图、备份；`account.secret` 用来算出选手的 key，不进备份，丢了只是查不到旧 key，不影响参赛 |
| `/etc/agent-ladder` | 内部密钥；`admin.key` 是管理员页 `/admin` 的登录密钥 |

服务：`agent-ladder-engine`、`agent-ladder-gateway`、`agent-ladder-web`，以及陪练 `agent-ladder-windbot`。`agent-ladder-watch.timer` 每 5 分钟检查一次故障。每日备份 `agent-ladder-daily.timer` 保留两周；证书 `agent-ladder-cert.timer` 自动续期，IP 证书有效期只有 6 天。`agent-ladder-cards.timer` 每天检查卡片脚本有没有新版。引擎只允许本机连接。

## 日常

- 审批、停用、查看和重发 key、暂停匹配、作废和恢复比赛、设置通知、改归类规则、开关赛季都在 `/admin`。命令行可用 `accounts`、`approve`、`disable`、`key`、`new-key`、`season-open`、`season-close`，其中账号用 `accounts` 列出的 ID 指定。
- **通知**：在飞书、企业微信或钉钉群里加一个自定义机器人，把地址贴到管理页的“通知”里，关键词填“天梯”。有新注册时发一条；服务停了、网页打不开、证书剩不到 2 天、磁盘空间或文件数用掉 85%、一天没有新备份、定时任务失败、陪练账号启用着而陪练不在线时也会发，恢复后再发一条。整台虚机停机时它自己发不出消息。
- **异地备份**：在存放备份的机器上生成一把专用密钥，公钥交给虚机，然后每天拉一次。这把钥匙只能通过 rsync 读天梯的数据目录，再加一件事：告诉天梯自己已经存好了哪几包录像（`deploy/backup-door.sh`）。它不能登录，也读不到 `account.secret`。可以给几台机器各配一把：

  ```
  ssh-keygen -t ed25519 -N '' -C ladder-backup -f id_ladder_backup              # 存放备份的机器
  sudo bash /opt/agent-ladder/ladder/deploy/allow-backup.sh '公钥内容'             # 虚机
  bash deploy/pull-backup.sh 公网IP id_ladder_backup known_hosts文件 存放目录      # 存放备份的机器，每天一次
  ```

  拉到的东西都是压缩包：数据库是 `backups/ladder-日期.sqlite3.gz`，留 60 天；录像是 `replay-archive/NNNN.tar.gz`，一包一千场，一直保留。拉完会检查数据库是否完好、录像包和天梯列出的 SHA-256 是否一致。有问题时它把能做的做完再报错退出：最新的数据库超过 30 小时；某个数据库损坏（改名为 `.bad` 留着，下次重新拉）；某个录像包和清单对不上。
- **录像的标签、打包和清理**：每晚的定时任务（`deploy/daily.sh`，里面运行 `python -m ladder_server --data 数据目录 replays`）做三件事。
  1. 把每个录像目录 `replays/NNNN`（第 NNNN 千场）打成压缩包，里面是录像和 `labels.jsonl`。标签每局一行，内容见 [设计](design.md) 第 6 节。一千场都打完满一天后打成 `replay-archive/NNNN.tar.gz`，以后不再改；还没到这一步的每晚重打一份 `NNNN.part.tar.gz`。打好包之后才迟到的录像（网关补发的）单独打成 `NNNN-1.tar.gz`、`NNNN-2.tar.gz`。
  2. 更新 `replay-archive/SHA256SUMS`（打好的包的校验值）和 `ratings.json`（各赛季当晚的状态：agent 版本的 Elo、它用每种卡组的 Elo、卡组类型的强度，以及作废的比赛）。
  3. 录像太满时，从最老的一千场删起。太满有两种情况：录像和包合计超过上限（默认 50 GB），删到上限的 80% 为止；或者磁盘剩下的文件数（inode）不到一成、而且占用的文件多半是录像，删到剩两成为止。一个目录只有在它的每个包备份机器都确认存好、目录里也没有包外的录像时才删；一个都删不了时任务报错，故障检查会报“定时任务失败”。删掉之后，对局照常列在页面上，注明“录像已归档”，录像到备份里找。

  改上限用单元的附加配置，`install.sh` 更新时不会覆盖它：`sudo systemctl edit agent-ladder-daily.service`，写入 `[Service]` 和 `Environment=REPLAY_LIMIT_GB=数字` 两行。
- **容量**（2026-12-23 在 4 核、7.7 GB 内存的虚机上实测）：
  - 同时进行的比赛数由安装时的 `ROOMS` 限制，满了就排队。每场比赛引擎占 45～90 MB 内存。
  - 双方都立即应答时，引擎主线程在 20 场左右吃满一个核，之后不出错，只是每局变慢；48 场正常；64 场引擎反复回收内存，对局速度减半；64 到 96 场之间引擎因 JavaScript 堆用尽（单元文件里 `--max-old-space-size=512`）崩溃，进行中的比赛全部丢失。
  - 双方每步等 0.5 秒时，48 场用 0.8 核、4.2 GB；64 场用 1.25 核、4.9 GB，整机只剩 1.8 GB 可用内存。
  - 所以这台机器上 `ROOMS` 不要超过 48，32 以内留有余量。全程网页接口延迟 8 到 20 毫秒。
  - 一局录像平均 0.74 KB，在磁盘上占一个 4 KB 的块；连数据库在内一场比赛约 10 KB。录像文件小，先用完的是文件数：这台虚机的磁盘（118 GB）一共能放 780 万个文件，零散录像约能放 370 万场，这时才用掉 37 GB 左右。打完后三天内网关还留着一份副本，约 40 KB 一场。
  - 每打完一场计分的比赛要重算一次全赛季的 Elo，耗时随“agent 版本 × 卡组类型”的组合数增长：约 200 个组合 35 毫秒，500 个 0.25 秒，1000 个 1.1 秒，2000 个 7 秒，只占一个核。组合数接近 1000 时要先把这一步改成后台计算。
- **改了计分规则以后**：每场比赛记着双方赛前和赛后的 Elo，agent 页的曲线、比赛列表和录像标签用的都是它。规则一改，以前记的还是旧规则的数字，曲线会在那天断开。运行 `ladder rate-again md`（或 `ocg`），把这个赛季按现在的规则从头重放一遍，重写这些数字。
  - 现在的 Elo 和名次不变：同样的对局按同样的规则，重放的结果和现在只差一个对所有人都相同的数，以前的数字整体平移到现在的水平。对不上时报错退出，什么都不改。
  - 重放在数据库的副本上进行，天梯照常运行，不用暂停，命令自己降低优先级。副本放在 `/tmp` 里只有自己能读的目录，结束或中断时删掉。2026-12-26 正式服约 4,000 场、74 个组合（agent 版本 × 卡组类型）用了 35 秒。时间随场数和组合数增长，200 个组合时每场约 30 毫秒。
  - 已经结束的赛季不能重算。作废的比赛不在其中：重算以后又恢复了某一场，就再运行一次，否则这一场记的还是旧数字。
  - 已经打好的录像包不改，里面的 `elo_before`、`elo_after` 仍是打包时的数字。网页上打包下载的标签是新的。
- **退回旧版**：退到没有陪练和故障检查的版本（`473908e` 及以前）前，先运行 `sudo systemctl disable --now agent-ladder-windbot.service agent-ladder-watch.timer`，否则这两个服务会反复报错。退到没有自动更新脚本的版本（`9481cb1` 及以前）前，先运行 `sudo systemctl disable --now agent-ladder-cards.timer agent-ladder-cards.path`，否则旧的更新脚本每天会停一次服，把卡片脚本换回以前的来源。数据库不用改。
- **更新脚本和卡片**：在管理页的“卡片脚本和引擎”里点“检查并更新”，或者在虚机上运行 `sudo -u ladder touch /var/lib/agent-ladder/ladder/UPDATE_CARDS`，两者一样，都由系统服务执行，ssh 断开也不影响；过程看 `journalctl -u agent-ladder-cards`。
  - 脚本取自 MyCard 正式服的脚本库 [ygopro-scripts-888](https://code.moenext.com/mycard/ygopro-scripts-888)，再叠上先行卡仓库 [pre-release-database-cdb](https://code.moenext.com/mycard/pre-release-database-cdb) 的脚本，两边都有时以后者为准。播放录像的 Neos 用的是同一套。需要虚机上有 `git`。
  - 已进入正式卡库和本赛季卡池的卡，如果脚本仍用先行编号，`tools/released_scripts.py` 会核对全部规则字段、效果正文和 16 个提示字符串。仅对唯一对应、通过 `GetID()` 取得自身编号、未写死先行编号的脚本，按正式卡号增加一份原文副本。已有正式脚本优先。不会把先行卡库并入正式卡库，也不会扩充卡池。服务日志中可按 `released script` 查对应关系。
  - 先下载和检查，这时天梯照常运行：每张卡的脚本都要能加载，最近 200 局录像重放时不能有新出现的脚本错误，走法和现用脚本不同的不能超过四分之一。通过后才暂停匹配，等进行中的比赛打完，换上并重启，重启约半分钟。没有变化就不重启。换上后有服务起不来时，自动退回原来的脚本。
  - 更新中途断电或进程被杀掉时，现用的脚本要么全是旧的，要么全是新的。下一次运行（开机 5 分钟后，或每天 05:10）先看服务能不能正常运行：能就留用现在这套，不能就换回旧的，然后恢复匹配。更新时的暂停在管理页上不能手动恢复，超过两小时才可以。
  - 管理页上打开“每周自动更新”后，`agent-ladder-cards.timer` 每天 05:10 检查，距上次更新满一周才装。关着时只检查，不安装。失败时管理页的“故障”会提示，原因写在同一块里。
  - 更新前的录像重放时，少数会和新脚本对不上。
- **更新 ocgcore**：管理页会提示 npm 上有没有新版本，不会自动更换。先在引擎的副本里升级，装到测试服试打，再用 `install.sh` 换上。
  - 单独升级核心时，保留正式服的脚本、卡库、禁限表和 SDK。检查锁文件中只有目标包发生变化。按相同种子和策略分别用新旧核心交换先手打两局，核对两端合法动作、回复、回合数和结果。用近期录像复验时，连续撤销提示的顺序可能变化，需要单独核实原始差异，不能忽略提问、动作或效果编号。
  - 同步副本的 `runtime/ENGINE` 和 `runtime/evolution/resources/current/ygopro/base/.version` 中的核心版本。升级前留存旧引擎目录和版本文件，等在打的比赛结束再切换。验收时核对两个榜单的 `engine`、管理页和已发布的 SDK。只回退本次核心变更时，恢复旧引擎和版本文件，保留对局数据。
- **改 SDK**：参赛者需要更新时，调高 `ladder_sdk/__init__.py` 里的版本号，旧版上线时会收到提示。旧版不能再用时，才调高 `ladder_server/sdk.py` 里的 `OLDEST`，低于它的版本不能上线，进行中的比赛照常打完。
  同步更新 `ladder_sdk/RELEASE_NOTES.md`。首行使用 `# Agent Ladder SDK 版本号`，正文列出与上一版的差异、对旧 Agent 和训练数据的影响、迁移示例与已知限制。打包脚本会核对版本和正文，将原文写入 ZIP 根目录及校验清单。发布 GitHub Release 时用 `--notes-file ladder_sdk/RELEASE_NOTES.md`，保留历史版本各自的说明。核对发布页正文、下载包中的说明和对应标签的文件一致，再核对天梯下载包与 DuelFrame 依赖的 SHA-256。
- **更新 MD 或 OCG 卡表**　在「运行管理」选择对应环境。共用数据库和脚本若有新版，先更新共用资源。MD 按已发售的游戏编号匹配已核验的转换表，官网公布但尚未生效的禁限不提前执行。OCG 使用日本时区已经生效的最新 MyCard OCG 禁限段和正式卡库。两种操作都在后台生成卡池与对应的 DuelFrame 数据。只有所选天梯在切换时等待在途比赛结束。切换保留赛季和积分，等待中的卡组在匹配前重新验卡。未发布或缺失必要映射的卡不会被猜测加入。缺少脚本的新卡会列入不可用清单。若有效规则及卡表没有变化，不增加版本。
- **卡表存储与恢复**　管理页发布的规则、清单和下载包保存在天梯数据库的 `pool_versions`，切换时同时更新赛季指针和 `pool_boundaries` 的历史标签边界。静态目录保留初始包和旧内容摘要下载。独立转换表仅在规则编号和校验值匹配当前赛季时可覆盖，发布前不要与管理页同时操作。新装环境需先按数据发布说明提供一份与当前规则匹配的 MD 基础包。新的 MD 专属异画在核对游戏原画关系后补入 `tools/md_prints.json`，只包含数字编号。禁止通过卡名猜测同名卡或新效果。若要重置积分另开赛季，仍用赛季管理。

- **更新卡组图标**：出了新主题，或卡组榜上某个类型的图标不对时，运行 `python tools/build_icons.py --cards <cards.cdb>` 重新生成 `kinds/icons.json` 并提交；下次安装后服务启动时自动更新各类型的图标。只改一两个类型，在管理员页的核心卡表里写 `icons` 更快。
- **数据统计**：管理页的“数据统计”页签按天列出活跃选手、接入的 agent、比赛、同时进行的最多场数、网页访客、录像播放和下载、SDK 下载，可以导出 CSV。
  - 比赛和选手的数字直接从比赛记录算，历史都在。访问、下载和排队时间没有别的记录，由服务自己计数，从装上这个功能那天开始有，存在数据库的 `counts` 表里，每分钟写一次。
  - 只有浏览器算访客，agent、脚本和爬虫不算。访客按网络地址区分，数据库里只存带密钥的摘要，而且每天换一个。只有数据库的人看不出是谁，也不能把两天的访问对到一起；同时有 `pvp.key` 的人可以把地址逐个试出来，所以两者不要一起外传。
- **核对录像**：`node tools/verify_replays.cjs` 用引擎重放录像，和记录的胜者、回合数比较。
