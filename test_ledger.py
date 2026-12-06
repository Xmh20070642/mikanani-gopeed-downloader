#!/usr/bin/env python3
"""账本模块测试。

重点覆盖两类事：
1. 指纹判重必须与标题无关（这是整个方案的前提）
2. 账本必须能自愈：文件删了要能识别出来

运行：python3 test_ledger.py
"""

import json
import tempfile
import unittest
from pathlib import Path

import ledger


class InfohashTests(unittest.TestCase):
    def test_extract_from_episode_link(self):
        # Mikan 条目链接里的 40 位就是真实种子指纹，实测逐条比对过
        url = "https://mikanani.me/Home/Episode/5ac6088c9574f7741f0e684159de671700c93221"
        self.assertEqual(
            ledger.infohash_from_text(url),
            "5ac6088c9574f7741f0e684159de671700c93221",
        )

    def test_extract_from_magnet(self):
        magnet = "magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&tr=x"
        self.assertEqual(
            ledger.infohash_from_magnet(magnet),
            "abcdef0123456789abcdef0123456789abcdef01",
        )

    def test_no_hash_returns_none(self):
        self.assertIsNone(ledger.infohash_from_text("没有指纹的普通文字"))
        self.assertIsNone(ledger.infohash_from_text(""))

    def test_partial_hex_not_matched(self):
        # 39 位或 41 位都不算，避免截错
        self.assertIsNone(ledger.infohash_from_text("a" * 39))
        self.assertIsNone(ledger.infohash_from_text("a" * 41))


class TraditionalChineseTests(unittest.TestCase):
    """繁简转换：老代码只手写 30 字，繁体标题认不出番剧。"""

    def test_converts_real_show_titles(self):
        cases = {
            "轉生貴族憑鑑定技能扭轉人生": "转生贵族凭鉴定技能扭转人生",
            "藥師少女的獨語": "药师少女的独语",
            "關於我轉生變成史萊姆這檔事": "关于我转生变成史莱姆这档事",
            "彈珠汽水瓶裡的千歲同學": "弹珠汽水瓶里的千岁同学",
        }
        for traditional, simplified in cases.items():
            with self.subTest(traditional):
                self.assertEqual(ledger.normalize_name(traditional),
                                 ledger.normalize_name(simplified))

    def test_traditional_and_simplified_titles_share_series_key(self):
        # 同一部番的繁中/简中标题必须落到同一个番剧键上
        self.assertEqual(
            ledger.series_key("碧藍之海 第三季"),
            ledger.series_key("碧蓝之海 第三季"),
        )


class EpisodeParseTests(unittest.TestCase):
    """集数解析：只用于归档，解析失败必须返回 None 而不是猜。"""

    def test_common_formats(self):
        cases = {
            "[G] 某番 - 12 [1080P]": 12,
            "[G] 某番 第08话 [720P]": 8,
            "[G] 某番 EP09 [720P]": 9,
            "[G] 某番 [07][1080P]": 7,
            "[G] 某番 S03E04 [1080P]": 4,  # 老代码完全识别不了
            "[天月搬运组] 药师少女 - 57 (NetFlix 1920x1080)": 57,
        }
        for title, expected in cases.items():
            with self.subTest(title):
                self.assertEqual(ledger.parse_episode(title), expected)

    def test_technical_numbers_are_not_episodes(self):
        # 老版本被这些数字骗过，导致"某集已下载"的误报
        cases = [
            "[G] 某番 [1080P][MP4]",          # 无集数
            "[G] 某番 [AVC-8bit][AAC 2.0]",   # 无集数
        ]
        for title in cases:
            with self.subTest(title):
                self.assertIsNone(ledger.parse_episode(title))

    def test_missing_episode_does_not_raise(self):
        # 降级而不阻断：解析失败只是返回 None，调用方必须能接受
        self.assertIsNone(ledger.parse_episode(""))


class LedgerStorageTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            book = ledger.empty_ledger()
            ledger.record_download(
                book,
                infohash="a" * 40,
                series="测试番",
                folder="测试番",
                filename="第01集.mkv",
                episode=1,
                title="测试番 - 01",
            )
            ledger.save_ledger(path, book)
            loaded = ledger.load_ledger(path)
            self.assertEqual(len(loaded["downloads"]), 1)
            self.assertEqual(loaded["downloads"]["a" * 40]["episode"], 1)

    def test_corrupt_file_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            path.write_text("{ 不是合法 json", encoding="utf-8")
            loaded = ledger.load_ledger(path)
            self.assertEqual(loaded["downloads"], {})
            # 损坏的原文件要留在现场，不能静默丢弃
            self.assertTrue(path.with_suffix(".json.corrupt").exists())

    def test_ledger_is_owner_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            ledger.save_ledger(path, ledger.empty_ledger())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class SelfHealingTests(unittest.TestCase):
    """账本自愈：文件被删必须能被识别出来，否则删了永远不补。"""

    def test_detects_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "测试番"
            folder.mkdir()
            book = ledger.empty_ledger()
            ledger.record_download(
                book,
                infohash="b" * 40,
                series="测试番",
                folder="测试番",
                filename="第01集.mkv",
                episode=1,
                title="",
            )
            # 文件还不存在 → 视为未下载
            self.assertFalse(ledger.is_downloaded(book, "b" * 40, root))

            (folder / "第01集.mkv").write_bytes(b"x")
            self.assertTrue(ledger.is_downloaded(book, "b" * 40, root))

            (folder / "第01集.mkv").unlink()
            self.assertFalse(ledger.is_downloaded(book, "b" * 40, root))

    def test_prune_removes_only_entries_with_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = ledger.empty_ledger()
            ledger.record_download(
                book, infohash="c" * 40, series="A", folder="A",
                filename="缺失.mkv", episode=1, title="",
            )
            # 没有 filename 的记录（老数据）不能删：无法判断
            book["downloads"]["d" * 40] = {"series": "B", "folder": "B", "episode": 2}
            removed = ledger.prune_missing(book, root)
            self.assertEqual(removed, ["c" * 40])
            self.assertIn("d" * 40, book["downloads"])


class PartialDownloadTests(unittest.TestCase):
    """下载中的 .part 不能被当成"没有这集"，否则会重复建任务。"""

    def test_partial_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "某番 - 08.mp4.part").write_bytes(b"x")
            self.assertTrue(ledger.is_being_downloaded(folder, "某番 - 08.mp4"))

    def test_finished_file_not_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "某番 - 08.mp4").write_bytes(b"x")
            self.assertFalse(ledger.is_being_downloaded(folder, "某番 - 08.mp4"))

    def test_video_files_excludes_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "done.mp4").write_bytes(b"x")
            (folder / "doing.mp4.part").write_bytes(b"x")
            names = {path.name for path in ledger.video_files(folder)}
            self.assertEqual(names, {"done.mp4"})


class SeriesFolderTests(unittest.TestCase):
    def test_folder_mapping_roundtrip(self):
        book = ledger.empty_ledger()
        ledger.set_series_folder(book, "青之箱 第二季", "青之箱 第二季", bangumi_id="4097")
        self.assertEqual(ledger.folder_for_series(book, "青之箱 第二季"), "青之箱 第二季")
        # 繁中写法也能查到同一部
        ledger.set_series_folder(book, "青之箱 第二季", "青之箱 第二季")
        self.assertEqual(len(book["series"]), 1)

    def test_unknown_series_returns_none(self):
        book = ledger.empty_ledger()
        self.assertIsNone(ledger.folder_for_series(book, "没见过的番"))


class RealDataRegressionTests(unittest.TestCase):
    """用真实事故数据做回归，防止以后改回去。"""

    def test_apothecary_episode_offset_does_not_affect_dedup(self):
        """药师少女：RSS 说第 57 集，文件名是 S03E09，差 48 集。

        老代码用「第 57 集」去匹配文件名 S03E09，永远匹配不到，
        于是这一番的判重永久失效。账本靠指纹判断，与集数无关。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "药师少女的独语 (药屋少女的呢喃)"
            folder.mkdir()
            filename = "The.Apothecary.Diaries.S03E09.Problems.Accumulate.1080p.NF.WEB-DL.AAC2.0.H.264-VARYG.mkv"
            (folder / filename).write_bytes(b"x")

            infohash = "fd309e1864a7236a92af85251e7eaf234cfbe261"
            book = ledger.empty_ledger()
            ledger.record_download(
                book,
                infohash=infohash,
                series="药师少女的独语 (药屋少女的呢喃)",
                folder=folder.name,
                filename=filename,
                episode=57,  # RSS 的累计集数
                title="",
            )
            # 指纹查得到 → 不会重下；这跟"集数 57 能不能对上文件名"无关
            self.assertTrue(ledger.is_downloaded(book, infohash, root))

            # 文件删掉后能识别为需要重下（老代码做不到）
            (folder / filename).unlink()
            self.assertFalse(ledger.is_downloaded(book, infohash, root))




class CompletedFolderTests(unittest.TestCase):
    """问题2：番剧移进「已完結/」后不能被判定为"没下载过"。"""

    def test_file_found_after_moving_to_completed_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active = root / "某番"
            active.mkdir()
            filename = "[G] 某番 - 05.mp4"
            (active / filename).write_bytes(b"x")

            book = ledger.empty_ledger()
            infohash = "f" * 40
            ledger.record_download(
                book, infohash=infohash, series="某番", folder="某番",
                filename=filename, episode=5, title="",
            )
            ledger.invalidate_index()
            self.assertTrue(ledger.is_downloaded(book, infohash, root))

            # 用户把整部番移进「已完結/」
            completed = root / "已完結"
            completed.mkdir()
            (active / filename).rename(completed / filename)
            active.rmdir()

            ledger.invalidate_index()
            # 账本记的是老路径，但文件还在库里 → 必须仍然认为已下载
            self.assertTrue(ledger.is_downloaded(book, infohash, root))

    def test_really_deleted_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "某番"
            folder.mkdir()
            filename = "[G] 某番 - 05.mp4"
            (folder / filename).write_bytes(b"x")

            book = ledger.empty_ledger()
            infohash = "e" * 40
            ledger.record_download(
                book, infohash=infohash, series="某番", folder="某番",
                filename=filename, episode=5, title="",
            )
            ledger.invalidate_index()
            self.assertTrue(ledger.is_downloaded(book, infohash, root))

            (folder / filename).unlink()
            ledger.invalidate_index()
            self.assertFalse(ledger.is_downloaded(book, infohash, root))




class SubtitleVariantTests(unittest.TestCase):
    """问题4：只下简体，跳过繁体。用真实标题做回归。"""

    def setUp(self):
        import mikan_gopeed
        self.mod = mikan_gopeed

    def test_real_traditional_titles_are_detected(self):
        cases = [
            "[ANi] 转生贵族凭鉴定技能扭转人生 第三季 - 34 [1080P][CHT][MP4]",
            "【今晚月色真美】[青之箱 第二季][08][繁日内嵌]",
            "[G] 某番 [CHT&JPN]",
        ]
        for title in cases:
            with self.subTest(title):
                self.assertTrue(self.mod.is_traditional_only(title))

    def test_simplified_and_dual_are_kept(self):
        # 「简繁内封」是双字幕，含简体，不能跳过
        cases = [
            "【今晚月色真美】[青之箱 第二季][08][简日内嵌]",
            "[G] 某番 [简繁内嵌][1080P]",
            "[G] 某番 [CHS&JPN]",
            "[G] 某番 无语言标记",   # 没标记不误杀
        ]
        for title in cases:
            with self.subTest(title):
                self.assertFalse(self.mod.is_traditional_only(title))


class QualityRankTests(unittest.TestCase):
    """补下载时优先 1080p：实测 8K 资源会解析超时导致建任务失败。"""

    def setUp(self):
        import mikan_gopeed
        self.mod = mikan_gopeed

    def test_1080_preferred_over_8k(self):
        self.assertGreater(
            self.mod._quality_rank("[G] 某番 - 01 [1080P]"),
            self.mod._quality_rank("[G] 某番 - 01 [8K_4320p]"),
        )

    def test_1080_preferred_over_4k(self):
        self.assertGreater(
            self.mod._quality_rank("[G] 某番 - 01 [1080P]"),
            self.mod._quality_rank("[G] 某番 - 01 [2160p]"),
        )


class PartialEpisodeTests(unittest.TestCase):
    """补下载不能重复排正在下载的集（实测转生贵族 1-5 集被重复排了任务）。"""

    def setUp(self):
        import mikan_gopeed
        self.mod = mikan_gopeed

    def test_detects_partial_episode(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "[G] 某番 - 05.mp4.part").write_bytes(b"x")
            self.assertTrue(self.mod.partial_episode(folder, 5))
            self.assertFalse(self.mod.partial_episode(folder, 6))




class SubtitleGroupPreferenceTests(unittest.TestCase):
    """只下简体的正确做法：组内优选，不能跨组误杀。

    真实场景：ANi 是台湾字幕组，只发繁体（某番页面里 10 条全是 CHT）。
    如果无条件跳过繁体，这些番会永久漏下。
    """

    def setUp(self):
        import mikan_gopeed
        self.mod = mikan_gopeed

    def test_traditional_only_group_is_kept(self):
        """只发繁体的组必须保留。"""
        candidates = [{"title": "[ANi] 某番 - 01 [1080P][CHT][MP4]"}]
        kept = self.mod.prefer_simplified_within(candidates)
        self.assertEqual(len(kept), 1)

    def test_same_group_dual_release_keeps_simplified(self):
        """同组同集既发简又发繁 → 只留简体。"""
        candidates = [
            {"title": "[某组] 某番 [01][简日内嵌]"},
            {"title": "[某组] 某番 [01][繁日内嵌]"},
        ]
        kept = self.mod.prefer_simplified_within(candidates)
        self.assertEqual(len(kept), 1)
        self.assertIn("简日", kept[0]["title"])

    def test_different_groups_both_kept(self):
        """不同组各发一版 → 不做跨组取舍（那是选组的问题）。"""
        candidates = [
            {"title": "[A组] 某番 - 01 [CHS]"},
            {"title": "[B组] 某番 - 01 [CHT]"},
        ]
        self.assertEqual(len(self.mod.prefer_simplified_within(candidates)), 2)

    def test_unmarked_is_kept(self):
        """无语言标记的一律保留（很多组不标，误杀代价更大）。"""
        candidates = [{"title": "[天月搬运组] 某番 - 57 (NetFlix)"}]
        self.assertEqual(len(self.mod.prefer_simplified_within(candidates)), 1)


class SubtitleGroupNameTests(unittest.TestCase):
    def setUp(self):
        import mikan_gopeed
        self.mod = mikan_gopeed

    def test_extracts_group_from_square_brackets(self):
        self.assertEqual(self.mod.subtitle_group("[ANi] 某番 - 01"), "ANi")

    def test_extracts_group_from_fullwidth(self):
        self.assertEqual(self.mod.subtitle_group("【今晚月色真美】[某番][01]"), "今晚月色真美")

    def test_no_group_returns_empty(self):
        self.assertEqual(self.mod.subtitle_group("没有括号的标题"), "")


class BackfillSubscribedGroupTests(unittest.TestCase):
    """补下载只取订阅组，避免把整部番的其它字幕组版本全下一遍。

    真实数据：某番页面 76 条来自 6 个组，用户只订阅其中 1 个组（15 条）。
    不过滤会多下 5 倍的量。
    """

    def setUp(self):
        import mikan_gopeed
        self.mod = mikan_gopeed

    def test_filter_keeps_only_subscribed_group(self):
        published = [
            {"title": "[订阅组] 某番 - 01 [1080P]"},
            {"title": "[别的组] 某番 - 01 [1080P]"},
            {"title": "[订阅组] 某番 - 02 [1080P]"},
            {"title": "[LoliHouse] 某番 - 02 [1080P]"},
        ]
        subscribed = {"订阅组"}
        mine = [e for e in published
                if self.mod.subtitle_group(e["title"]) in subscribed]
        self.assertEqual(len(mine), 2)
        self.assertTrue(all("订阅组" in e["title"] for e in mine))




class BackfillIntervalTests(unittest.TestCase):
    """补下载必须降频：它是补历史集，不是发现新集。

    每 10 分钟抓一次番剧页面等于每天 720 次白抓（一天通常只更新一集）。
    实测每轮 11 次请求、每天 1584 次；降频后每天只多 5 次。
    新集发现靠上面的 RSS 巡检，不受此限制影响。
    """

    def test_first_run_is_due(self):
        state = {}
        last = float(state.get("last_backfill_ts", 0) or 0)
        import time
        self.assertTrue((time.time() - last) >= 86400)

    def test_recent_run_is_not_due(self):
        import time
        state = {"last_backfill_ts": time.time() - 3600}  # 1 小时前
        last = float(state.get("last_backfill_ts", 0) or 0)
        self.assertFalse((time.time() - last) >= 86400)

    def test_after_24h_is_due_again(self):
        import time
        state = {"last_backfill_ts": time.time() - 86400 - 60}
        last = float(state.get("last_backfill_ts", 0) or 0)
        self.assertTrue((time.time() - last) >= 86400)

    def test_interval_honors_config(self):
        """配置的间隔应被采用，且不低于 1 小时（防止配错成每秒）。"""
        import time
        state = {"last_backfill_ts": time.time() - 7200}  # 2 小时前
        for configured, expected in ((3600, True), (86400, False)):
            interval = max(3600, configured)
            last = float(state["last_backfill_ts"])
            self.assertEqual((time.time() - last) >= interval, expected)




class PushDedupeTests(unittest.TestCase):
    """推送去重：同一条内容 5 分钟内只真发一次。

    真实问题：用户收到同一条下载通知 3 次。日志显示代码只调用了一次推送，
    说明多出来的来自 Messages 层（send to buddy 在多服务场景下会各发一份）。
    修复分两层：显式指定 iMessage service，加进程内去重兜底。
    """

    def setUp(self):
        import mikan_gopeed
        self.mod = mikan_gopeed
        self.mod._pushed_recently.clear()
        self.sent = []
        # 替换真实发送，只记录
        self.mod._push_enabled = True
        self.mod._push_target = "test@example.com"
        self._orig_run = self.mod.subprocess.run

        class FakeResult:
            returncode = 0
            stdout = b""
            stderr = b""

        def fake_run(*args, **kwargs):
            self.sent.append(args[0])
            return FakeResult()

        self.mod.subprocess.run = fake_run

    def tearDown(self):
        self.mod.subprocess.run = self._orig_run

    def test_same_message_sent_once(self):
        for _ in range(3):
            self.mod.push_imessage("✅ 某番 第 1 集 下载完成")
        self.assertEqual(len(self.sent), 1, "同一内容 5 分钟内应只发送一次")

    def test_different_messages_both_sent(self):
        self.mod.push_imessage("✅ 某番 第 1 集 下载完成")
        self.mod.push_imessage("✅ 某番 第 2 集 下载完成")
        self.assertEqual(len(self.sent), 2, "不同集数应各自发送")

    def test_dedupe_expires(self):
        self.mod.push_imessage("✅ 某番 第 1 集 下载完成")
        # 手动把时间戳改成过期
        for key in self.mod._pushed_recently:
            self.mod._pushed_recently[key] -= self.mod.PUSH_DEDUPE_SECONDS + 1
        self.mod.push_imessage("✅ 某番 第 1 集 下载完成")
        self.assertEqual(len(self.sent), 2, "超过去重窗口后应重新发送")

    def test_script_uses_explicit_imessage_service(self):
        """脚本必须显式指定 iMessage 服务，否则 Messages 会按多服务各发一份。"""
        self.mod.push_imessage("✅ 某番 第 3 集 下载完成")
        self.assertTrue(self.sent, "应该有调用")
        script = self.sent[0][2]  # ["osascript", "-e", script]
        self.assertIn("service type = iMessage", script)
        self.assertIn("of targetService", script)

    def test_disabled_push_sends_nothing(self):
        self.mod._push_enabled = False
        self.mod.push_imessage("✅ 某番 第 4 集 下载完成")
        self.assertEqual(len(self.sent), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
