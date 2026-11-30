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


if __name__ == "__main__":
    unittest.main(verbosity=2)
