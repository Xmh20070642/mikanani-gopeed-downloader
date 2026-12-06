# mikan-gopeed

macOS 本地的 Mikan 追番自动下载服务：监听你的 Mikan 订阅 RSS，有更新就自动提取磁力链、调用 [Gopeed](https://github.com/GopeedLab/gopeed) 桌面版下载，并把每一集按「番剧目录 → 时间 + 标题」归档、记录到桌面的 Markdown 文档里。

> ⚠️ 仅供个人学习与自动化研究。请支持正版，资源版权归原作者所有。

## 功能

- **RSS 轮询**：每 10 分钟（可配）读取 Mikan `MyBangumi` 订阅，只处理新增条目
- **磁力提取三级回退**：条目页面抓 `magnet:` → 下载 `.torrent` 计算 infohash 拼磁力 → 最后才把 torrent 直链交给 Gopeed
- **番剧目录匹配**：繁简转换、别名表、相似度匹配（阈值可调），对不上时自动建新目录；两个候选无法区分时宁可不下并弹通知
- **四重去重**：本地状态文件、infohash、RSS GUID、番剧目录内同集文件，绝不重复下载
- **下载状态跟踪**：任务创建后服务会持续盯梢，下载完成后约 15~30 秒内自动把记录写进桌面文档；超大文件超出等待上限（`record_wait_seconds`，默认 15 分钟）时由下一轮巡检兜底，记录不丢。失败自动重试（默认 3 次）并弹 macOS 通知
- **本地网页面板**：`http://127.0.0.1:8787`（仅本机可访问）——状态总览、**巡检明细**（每条 RSS 条目的去向一目了然）、更新记录、一键手动刷新 RSS；未下载条目带【立即下载】按钮，点选即下；季度初订阅新番后无需等待后台巡检
- **iMessage 手机推送**：下载完成/失败自动推送到 iPhone（Messages 自发自收，手机免装 App）
- **双保险**：记录文档在服务目录有一份实时备份，桌面文件出意外可自动重建

## 环境要求

- macOS（依赖 launchd、`osascript` 通知、Gopeed 桌面版）
- [Gopeed 桌面版](https://github.com/GopeedLab/gopeed/releases)（已验证 dev 版；TCP API 不需要开启，服务走它本地 socket 的 `/forward` 通道）
- 系统 Python 3.9+（`/usr/bin/python3` 即可，无第三方依赖，只用标准库）

## 快速开始

```bash
git clone https://github.com/Xmh20070642/mikanani-gopeed-downloader.git && cd mikan-gopeed

# 1. 编辑 config.json，填入你的 RSS 订阅链接和番剧根目录
vim config.json

# 2. 先空跑一轮看看会做什么（不会真的下载）
python3 mikan_gopeed.py --once --dry-run --verbose

# 3. 手动跑一轮（真的下载）
python3 mikan_gopeed.py --once --verbose

# 4. 没问题后安装 launchd 服务（下载巡检每 10 分钟一轮 + 本地网页面板，登录自启）
./setup_launchd.sh

# 5. 打开面板：浏览器访问 http://127.0.0.1:8787（可在面板里一键手动刷新）
```

启动 Gopeed 不是必须的：服务发现 Gopeed 没在运行时会自动 `open -a Gopeed` 拉起它。

## 获取 RSS 订阅链接

在 [Mikan](https://mikanani.me) 登录后进入「我的 Bangumi」订阅页面，复制 RSS 订阅链接（形如 `https://mikanani.me/RSS/MyBangumi?token=...`）。**这个链接等于账号凭证，不要外传、不要提交进仓库。**

## 已验证环境与已知限制

- 仅在 macOS + Gopeed 桌面版（2026-03 dev 构建）验证过。Gopeed 上游若改动 `/forward` 转发通道或任务状态字符串（`done`/`error`），需要同步适配。
- 季数识别支持「第X季」和标题末尾的独立数字（如「碧蓝之海 3」），不支持 `S2` / `Season 2` / 罗马数字写法——这类番剧请在 `aliases` 里补上 RSS 标题写法。
- 繁简转换表只覆盖常见字，没覆盖到的字同样用 `aliases` 兜底。
- 记录文档和通知文案是中文；`completed_dir_name`、`record_path` 等可按自己习惯配置。
- 两个候选目录打分接近时该条目会被搁置（不下载、每轮通知），直到你在 `aliases` 里消歧。

## 配置说明

所有路径都支持 `~` 展开。完整键位见 `config.json`（仓库自带的就是占位模板）：

| 键 | 说明 |
|---|---|
| `rss_url` | Mikan 订阅链接（含 token，注意保密） |
| `anime_root` | 番剧根目录，只匹配它下面的一级子目录 |
| `completed_dir_name` | 完结番剧所在目录名，匹配时跳过（默认 `已完結`） |
| `state_path` | 去重状态文件 |
| `record_path` | 更新记录 Markdown（一般放桌面） |
| `record_backup_path` | 记录的备份位置 |
| `pending_path` | 下载中任务的跟踪文件 |
| `max_task_attempts` | 单集下载失败的最大尝试次数 |
| `record_wait_seconds` | 任务创建后盯梢下载完成的最长等待时间（默认 900 秒） |
| `webui_port` | 本地网页面板端口（默认 8787，仅监听 127.0.0.1） |
| `webui_icon` | 面板图标源图（默认 `icon.png`，放在服务目录；重启面板后生效） |
| `push.imessage_target` | iMessage 推送目标（自己的 Apple ID 邮箱或手机号；留空=不推送） |
| `push.enabled` | 是否启用手机推送（默认 true） |
| `poll_interval_seconds` | 常驻模式的轮询间隔（launchd 模式下不生效，间隔由 plist 定） |
| `match_threshold` / `match_margin` | 标题匹配的相似度阈值 / 决胜差距 |
| `gopeed_api.unix_socket` | Gopeed 桌面版本地 socket 路径 |
| `gopeed_api.base_url` / `token` | 备用：Gopeed TCP API（需要在 Gopeed 设置里手动开启） |
| `gopeed_api.start_app` / `app_name` | Gopeed 未运行时是否自动拉起 |
| `aliases` | 番剧目录名 → RSS 标题写法的别名表 |

番剧目录匹配是「最贴近」策略：繁简、别名、相似度综合打分，不要求完全一致；分差太小时视为歧义，跳过并通知，不会猜。

## 安全护栏

服务对"番剧库被移动/改名"这类不会报错但后果严重的操作做了防护，两者都会弹通知并跳过下载，绝不自作主张：

- **根目录不存在**（整库被移动/删除）：拒绝重建目录树，跳过本轮下载。移动番剧库后请同步更新 `anime_root`。
- **系列目录疑似改名**：每个系列下载过的目录都会被记住；当某系列突然匹配不到任何目录时，拒绝自动建新文件夹（防止库裂成两半）。在 `aliases` 里补上新目录名后即恢复。

## 更换 Mikan token

RSS 链接等同于 Mikan 账号凭证。若需要更换：在 Mikan「我的 Bangumi」页面重新生成订阅链接（旧链接立即失效），然后把 `config.json` 里 `rss_url` 的**整个值**替换为新链接。更换完成前服务会每小时提醒一次拉取失败，已有记录不受影响。

## 卸载

```bash
launchctl bootout gui/$(id -u)/com.mikan-gopeed
launchctl bootout gui/$(id -u)/com.mikan-gopeed-webui
rm ~/Library/LaunchAgents/com.mikan-gopeed.plist ~/Library/LaunchAgents/com.mikan-gopeed-webui.plist
```

## 版本历史

- **v2.0.1**：**修 iMessage 通知重复发送**——用户反馈同一条下载通知在手机上收到 3 条。排查发现代码只调用一次推送（日志证实），多出来的来自 Messages 层：老写法 `send ... to buddy "<Apple ID 邮箱>"` 让 Messages 自己挑服务，同一账号能通过多个途径到达时会各发一份。改为显式指定 `service type = iMessage`，只走一条通道；同时补上推送日志（`PUSH ok/FAILED`，此前完全没有日志，是排查盲区）和 5 分钟窗口去重，兜住盯梢期间释放运行锁导致的竞态
- **v2.0.0**（当前）：**判重改用种子指纹，不再靠标题猜集数**，并补齐一批实际使用中暴露的功能。核心变化：
  - **判重**：「下过没有」只认 RSS 条目链接里的种子指纹（实测 3/3 与真实 infohash 一致）+ 核对文件是否仍在，删了会自动补下；集数只用于归档，解析失败不再阻断下载
  - **归档改名/移动后仍正确识别**：番剧整部移进「已完結/」后不会被判成"没下载过"而重下一遍（按文件名在库内查索引，建索引 0.04 秒，之后查询走缓存）
  - **新番用官方番名建目录**：季度初期刚订阅、标题与已有目录对不上时，从 Mikan 条目页取官方中文番名和番剧编号建目录，不再因标题写法差异建出重复文件夹
  - **只下简体**：同一字幕组、同一集同时发了简繁两版时只下简体；**只发繁体的字幕组（如台湾的 ANi）照常下繁体**，不会被漏掉；`简繁内嵌` 双字幕版和未标注语言的版本正常放行
  - **补下载漏掉的集数**（每天检查一次，不占用常规巡检）：季度中期才订阅的番，RSS 里看不到之前播过的集，自动从番剧页面补齐。**只取你订阅的字幕组**（实测某番页面 76 条来自 6 个组，只订 1 个组时少下 80%），优先 1080p、避开 8K 这类易解析超时的资源，正在下载的集不会重复排任务
  - **其他修复**：繁简转换换成 OpenCC 完整表（4148 条，修繁体标题认不出番剧）、番名不再被吃掉开头数字（`2.5次元的诱惑`、`3年Z班`）、支持 `S03E04` 编号、`.part` 不再被当成"没有这集"、目录守卫在原目录已不存在时放行重建（修复某番触发 557 次警告的永久停更）、已完成任务不再占用哈希去重、日志带时间戳并按 10MB×3 轮转、面板显示每条跳过原因和待确认的旧记录
  - **新增配置**：`use_ledger`（可切回旧逻辑对比排查）、`prefer_simplified`（只下简体）、`backfill_missed`（补下载漏集）
- **v1.3.3**：**修集数误判家族**——文件名里 `8bit`/`10bit` 的数字、`5.1`/`2.0` 音轨、`H.264`、`Season 2`/`第2季`、日期点段都曾被当成集数，导致某集被谎报"已下载"（例如"第 8 集"指向一个 `- 05` 的文件）；现在只认独立集数（`05v2`/`08END`/`E01` 式命名仍识别）；清理被谎报的去重标记并自动补下载
- **v1.3.2**：修复深色模式下顶部导航条呈灰白横幅；修复「立即刷新 RSS」按钮长时间转圈——现在扫描完成即恢复按钮（几秒内），下载盯梢转入后台继续；盯梢期间释放运行锁，手动刷新/定时巡检不再被下载中的盯梢阻塞；新增回归测试
- **v1.3.1**：面板界面优化——巡检明细并入更新记录下方的轻量列表（状态灰字跟随标题、下载按钮靠右）；界面随系统深色模式自动切换
- **v1.3.0**：**修"第 4 集永远被误判已存在"的匹配 bug**（.mp4 扩展名里的数字曾命中集数正则）；面板新增**巡检明细**（每条去向徽章 + 【立即下载】按钮，误判从此可见可救）；新增 **iMessage 手机推送**（完成/失败推送到 iPhone）
- **v1.2.0**：新增**本地网页面板**（`http://127.0.0.1:8787`，仅本机可访问）——状态总览、更新记录展示、一键手动刷新 RSS；支持自定义面板图标（把图片命名为 `icon.png` 放到服务目录）；安全上默认仅监听本机回环 + Host 校验 + 刷新令牌，杜绝 DNS rebinding 与跨站伪造
- **v1.1.0**：任务创建后服务持续盯梢，下载完成约 15~30 秒内即写入记录（原先依赖 10 分钟巡检，平均延迟 5 分钟）；修复失败重试机制——失败任务现在会自动从 Gopeed 清理后重新创建，最多尝试 `max_task_attempts` 次；新增 `record_wait_seconds` 配置键
- **v1.0.0**：首个公开发布版本

## 实现里踩过的坑（对后来者有用）

- **Gopeed 桌面版的 `/forward` 通道有编码 bug**：Dart 侧逐字节解码请求 JSON，中文路径会被读成乱码，任务会下到一个乱码文件夹。本项目对所有请求负载做纯 ASCII 转义（`\uXXXX`）绕开它。
- **Gopeed 的 TCP API 默认不开**，桌面版只暴露 `~/Library/Application Support/com.gopeed.gopeed/gopeed_host.sock`，通过它 `/forward` 转发标准 REST API。
- **Gopeed 解析磁力有约 60 秒的内部超时**：引擎刚启动、DHT 未预热时解析容易失败，重试即可。
- **macOS 给每个文件打「由哪个 App 创建」的 provenance 标记**：A 进程创建的文件，launchd 拉起的 B 进程可能被拒访（`Operation not permitted`）。所以桌面记录文件必须由服务进程自己创建和维护，其他进程（包括终端里的人工操作）不要替它写这个文件。
- 服务的 `resolve` 请求里不要带 `selectFiles`（那是 create 的参数）；真正选文件要靠 `rid` + create 的 `opts.selectFiles`。

## 故障排查

- 服务日志：`~/Library/Logs/mikan-gopeed.log`（launchd 模式）
- 手动跑一轮看细节：`python3 mikan_gopeed.py --once --verbose`
- 只想看看会做什么：加 `--dry-run`
- 记录文档没更新？先确认 Gopeed 任务列表里任务已完成，再看日志有没有 `RECORDED`
- 桌面记录文件可以用 TextEdit 等常见编辑器直接编辑，服务会在你的修改基础上插入新记录（已实测）。若某天日志出现 `record write failed`，删掉桌面文件即可，服务会从备份自动重建，历史不会丢
- 单元测试：`python3 test_mikan_gopeed.py`

## 问题反馈与交流

遇到报错或行为异常：[提交 Issue](https://github.com/Xmh20070642/mikanani-gopeed-downloader/issues/new?template=bug_report.md)，按模板附上诊断信息（⚠️ 贴日志前抹掉 `token=` 后面的内容）。

安装配置疑问、用法讨论：[Discussions 交流区](https://github.com/Xmh20070642/mikanani-gopeed-downloader/discussions)。

> 不需要也不建议私下留邮箱联系——Issues 和 Discussions 会把回复通知到你自己的 GitHub 邮箱，同时讨论过程能帮到后来的人。

## License

[MIT](LICENSE)
