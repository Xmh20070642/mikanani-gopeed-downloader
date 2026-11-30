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

## 判重架构（v1.4.0 起，改动前必读）
去重不再依赖「从标题解析集数再匹配文件名」。原因是真实事故：某番 RSS 用累计集数（第 57 集），
实际文件名用季内编号（S03E09），差 48 集，用集数匹配永远匹配不到，该番判重永久失效。

现在的分工是：
- **「下过没有」只认种子指纹**（RSS 条目链接里的 40 位就是真实 infohash，已逐条比对验证）+ 账本，且会核对文件是否仍在（文件被删则重新下载）
- **集数只用于归档**（放哪个文件夹、同集多组选哪个），解析失败不阻断下载，标记 `needs_review` 供人工确认
- `state.json` 保留为兼容层；`ledger.json` 是新的权威记录，权限 600
- 开关 `use_ledger`（config.json）默认可关闭，用于新旧逻辑对比排查

⚠️ 修改识别逻辑时不要退回「用集数判断是否已下载」，那正是历史上反复出问题的根源
（v1.2.2 / v1.3.0 / v1.3.3 三次都在修同一类误判）。

## 其他既定事项
- 桌面「番剧更新记录.md」必须由服务进程（launchd 身份）创建和维护，人工/其他进程不要写它（com.apple.provenance 隔离）
- RSS token 的暴露（订阅列表只读可见）已被用户明确接受，不再作为问题提出
- 记录文档与备份：桌面为正本，服务目录 record-backup.md 为兜底
- 日志：`~/Library/Logs/mikan-gopeed.log`，自 v1.4.0 起带时间戳并按 10MB × 3 轮转
- 番剧库实际路径与 Gopeed 记录可能不同（历史上换过盘），`/Users/xmh/Movies` 与
  `/Volumes/SSD-4TB/Users/xmh/Movies` 是同一位置的两种写法（已验证 inode 相同），排查时不要误判为文件丢失
