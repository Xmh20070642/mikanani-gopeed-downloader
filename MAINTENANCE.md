# 维护备忘（给后续维护会话看）

## 双份结构
- **运行版**：`~/Library/Application Support/mikan-gopeed/` —— launchd（com.xmh.mikan-gopeed）每 10 分钟跑这里的 mikan_gopeed.py；config.json 含真实 RSS token，绝不外传
- **开源版**：`~/Desktop/mikan-gopeed/` —— git 仓库（main 分支），远程 github.com/Xmh20070642/mikanani-gopeed-downloader（public）

## 更新代码的固定流程（用户要求：两处都必须改，不能只改一处）
1. 修改**运行版**文件
2. 测试：`python3 -m py_compile` + `python3 test_mikan_gopeed.py` + `python3 test_ledger.py` + 真跑一轮 `--once`
3. 同步到桌面仓库（发布文件清单）：
   - 代码：`mikan_gopeed.py`、`ledger.py`、`migrate_ledger.py`、`webui.py`
   - 测试：`test_mikan_gopeed.py`、`test_ledger.py`
   - 数据：`data/TSCharacters.txt`、`data/OpenCC-LICENSE.txt`（繁简转换表，Apache-2.0，随代码分发）
   - 文档与配置：`README.md`、`LICENSE`、`setup_launchd.sh`、`.gitignore`
   - ⚠️ 桌面仓库的 config.json 是独立维护的占位模板（强制跟踪），**永远不要把运行版的真实 config.json 复制过去**
   - `.github/` 模板只在桌面仓库维护
4. `cd ~/Desktop/mikan-gopeed && git add -A && git commit -m "..." && git push`（gh 已授权账号 Xmh20070642，git 凭证已接入）
5. **红线**：config.json / state.json / ledger.json / record-backup.md / gopeed-config-backup.json / rss-url 备份，任何情况下不得复制进桌面仓库或提交

## 判重架构（v2.0.0 起，改动前必读）
去重不再依赖「从标题解析集数再匹配文件名」。原因是真实事故：某番 RSS 用累计集数（第 57 集），
实际文件名用季内编号（S03E09），差 48 集，用集数匹配永远匹配不到，该番判重永久失效。

现在的分工是：
- **「下过没有」只认种子指纹**（RSS 条目链接里的 40 位就是真实 infohash，已逐条比对验证）+ 账本，且会核对文件是否仍在（文件被删则重新下载）
- **归档位置变了也能识别**：番剧整部移进「已完結/」后，按文件名在库内查索引，不会误判为没下载过
- **集数只用于归档**（放哪个文件夹、同集多组选哪个），解析失败不阻断下载，标记 `needs_review` 供人工确认
- `state.json` 保留为兼容层；`ledger.json` 是新的权威记录，权限 600
- 开关 `use_ledger`（config.json）默认可关闭，用于新旧逻辑对比排查

## 归档与新番建目录（v2.0.0）
- 新番标题与已有目录对不上时，从 Mikan 条目页取 `bangumi-title`（官方中文番名）和
  `/Home/Bangumi/<id>` 建目录，并把编号写进 `state.json` 的 `bangumi_folders`，后续直接查表
- 目录守卫只在「原目录仍存在但名字对不上」时拦截；原目录已不存在则放行重建

## 简繁与补下载（v2.0.0）
- `prefer_simplified`（默认开）：**只在同一字幕组、同一集同时发了简繁两版时才只留简体**。
  ⚠️ 绝不能不区分组就跳过繁体：ANi 是台湾组，只发 CHT（实测某番页面 10 条全为繁中），
  无条件跳过会让这些番永久漏下。组只发繁体就正常下繁体。
  `简繁内嵌` 双字幕版和未标注语言的一律放行
- `backfill_missed`（默认开）+ `backfill_interval_seconds`（默认 86400，即每天一次）：
  季度中期才订阅时，用番剧页面补齐 RSS 看不到的旧集。
  ⚠️ **补下载必须低频**：它补的是历史集，一天通常只更新一集；
  若跟着每轮巡检跑，等于每天白抓 720 次番剧页面（实测每轮 11 次请求、每天 1584 次，
  而降频后每天只多 5 次）。新集发现由 RSS 巡检负责（10 分钟一轮），不受此限制。
  上次执行时间记在 `state.json` 的 `last_backfill_ts`。
  **只取用户订阅的字幕组**（订阅组名单从当前 RSS 里的组名得出）。
  实测某番页面 76 条来自 6 个组，用户只订其中 1 个组（15 条）→ 过滤后少下 80%
  判据是「目录里没有该集的文件、也没有 .part」，不是比对标题（同集可能由别组发布）
- 补下载按 `_quality_rank` 优选：1080p 最高分，8K/4K 降档（实测 8K 资源解析超时导致建任务失败）

### 上传 GitHub 的节奏
用户明确要求：**改完不要立刻推**。先本地跑稳、等用户确认，再执行 `git push`。
（历史上曾因提交过于频繁被提出过，本条为明确约束，不可自行推送。）
若用户说「做完就上传」或「可以上传了」，才推送。

⚠️ 修改识别逻辑时不要退回「用集数判断是否已下载」，那正是历史上反复出问题的根源
（v1.2.2 / v1.3.0 / v1.3.3 三次都在修同一类误判）。

## iMessage 推送（v2.0.1 起，改动前必读）
用户反馈同一条下载通知在手机上收到 3 条。排查结论：
- 代码层面只调用一次推送（日志里每条 RECORDED 只出现一次）
- 多出来的来自 Messages 层：老写法 `send ... to buddy "<Apple ID 邮箱>"`
  让 Messages 自己挑服务，当同一账号能通过多个途径到达时会各发一份
- 修复：显式 `set targetService to 1st service whose service type = iMessage`
  再找对应 buddy，只走 iMessage 一条通道

另外补了两处（都是原来缺的）：
- **推送日志**：每次推送记 `PUSH ok/FAILED rc=<返回码>`。老版本完全不记，
  出现"收到几条"时无法判断是代码多次调用还是 Messages 转发
- **5 分钟窗口去重**：同一条内容不重复推送。兜住 wait_for_records 盯梢期间
  释放运行锁、另一轮巡检同时看到"下载完成"的竞态

## 其他既定事项
- 桌面「番剧更新记录.md」必须由服务进程（launchd 身份）创建和维护，人工/其他进程不要写它（com.apple.provenance 隔离）
- RSS token 的暴露（订阅列表只读可见）已被用户明确接受，不再作为问题提出
- 记录文档与备份：桌面为正本，服务目录 record-backup.md 为兜底
- 日志：`~/Library/Logs/mikan-gopeed.log`，自 v1.4.0 起带时间戳并按 10MB × 3 轮转
- 番剧库实际路径与 Gopeed 记录可能不同（历史上换过盘），`/Users/xmh/Movies` 与
  `/Volumes/SSD-4TB/Users/xmh/Movies` 是同一位置的两种写法（已验证 inode 相同），排查时不要误判为文件丢失
