#!/usr/bin/env python3
"""番剧下载账本：用种子指纹判断"下过没有"，用番剧编号决定"放哪里"。

设计原则（为什么这样设计，请先读这段再改代码）：

1. 「这个下过没有」只认种子指纹（infohash），不认标题。
   指纹是种子内容的数学摘要，字幕组改番名、改繁体、加特效都不会变。
   而标题解析一定会出错——真实事故：某番 RSS 写「第 57 集」，
   实际文件名是 S03E09（制作方用季内编号），差 48 集。
   用集数去匹配文件名，这一番的判重就永久失效了。

2. 集数解析只用于两件附属的事：放哪个文件夹、同集多组时选哪个版本。
   所以集数认不出来时【降级而不阻断】：照样下载，放番剧目录，
   标记 needs_review，让人在面板上确认。绝不允许"解析失败就不下"。

3. 账本必须能自愈：查指纹时要顺便确认文件还在。
   文件被删就视为没下过，重新下载。老代码的 state.json 只增不减，
   删了文件也永远不补，这是"明明没下却说下过"的另一半原因。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

LEDGER_VERSION = 1

# 视频扩展名。.part 不在其中——它是下载中的临时文件，
# 单独判断，否则"正在下载的这集"每轮都会被当成"没有这集"重复建任务。
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".m2ts", ".webm"}
PARTIAL_SUFFIX = ".part"


# ── 指纹 ──────────────────────────────────────────────────────────


def infohash_from_text(text: str) -> str | None:
    """从任意文本里取 40 位十六进制种子指纹。

    Mikan 的 RSS 条目链接形如 https://mikanani.me/Home/Episode/<40位>，
    实测这三段 40 位就是种子的真实 infohash（逐条下载种子比对过）。
    因此不需要为了判重去解析标题，也不用额外请求。
    """
    pattern = r"(?<![0-9a-fA-F])([0-9a-fA-F]{40})(?![0-9a-fA-F])"
    match = re.search(pattern, text or "")
    return match.group(1).lower() if match else None


def infohash_from_magnet(magnet: str) -> str | None:
    match = re.search(r"btih:([0-9a-fA-F]{40})", magnet or "", re.IGNORECASE)
    return match.group(1).lower() if match else None


# ── 账本读写 ──────────────────────────────────────────────────────


def empty_ledger() -> dict[str, Any]:
    return {"version": LEDGER_VERSION, "downloads": {}, "series": {}}


def load_ledger(path: Path) -> dict[str, Any]:
    """读账本。损坏时改名保留现场，不静默丢弃——账本丢了等于判重全失效。"""
    if not path.exists():
        return empty_ledger()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        broken = path.with_suffix(path.suffix + ".corrupt")
        try:
            path.replace(broken)
        except Exception:
            pass
        return empty_ledger()
    if not isinstance(value, dict):
        return empty_ledger()
    value.setdefault("version", LEDGER_VERSION)
    value.setdefault("downloads", {})
    value.setdefault("series", {})
    return value


def save_ledger(path: Path, ledger: dict[str, Any]) -> None:
    """原子写，并且设成 600：账本里有番剧目录结构，属于本机私有信息。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(temp, 0o600)
    except Exception:
        pass
    temp.replace(path)


def record_download(
    ledger: dict[str, Any],
    *,
    infohash: str,
    series: str,
    folder: str,
    filename: str,
    episode: int | None,
    title: str,
    task_id: str = "",
    needs_review: bool = False,
) -> None:
    """登记一次下载。filename 是真实落盘名——这是以后判断"文件还在不在"的依据。"""
    ledger["downloads"][infohash.lower()] = {
        "series": series,
        "folder": folder,
        "filename": filename,
        "episode": episode,
        "title": title,
        "task_id": task_id,
        "needs_review": bool(needs_review),
        "recorded_ts": time.time(),
    }


def lookup(ledger: dict[str, Any], infohash: str) -> dict[str, Any] | None:
    return ledger["downloads"].get((infohash or "").lower())


# ── 文件存在性校验（账本自愈的关键） ──────────────────────────────


_filename_index: dict[str, Path] = {}
_index_root: str = ""


def _build_index(root: Path) -> dict[str, Path]:
    """建立「文件名 → 路径」索引，用于归档后仍能找到文件。

    为什么要缓存：番剧库有几千个文件，每条记录都 rglob 一次会很慢
    （一轮上百条记录就是几百次全盘扫描）。索引只建一次，
    根目录或文件发生明显变化时才重建。
    """
    global _filename_index, _index_root
    key = str(root)
    if _filename_index and _index_root == key:
        return _filename_index
    index: dict[str, Path] = {}
    if root.is_dir():
        for path in root.rglob("*"):
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
                index.setdefault(path.name, path)
    _filename_index = index
    _index_root = key
    return index


def invalidate_index() -> None:
    """文件发生增减后清空索引（下载完成、删除记录时调用）。"""
    global _filename_index, _index_root
    _filename_index = {}
    _index_root = ""


def downloaded_file(entry: dict[str, Any], root: Path | str) -> Path | None:
    """返回这条记录对应的真实文件路径；文件不在了返回 None。

    找不到文件就是"应该重新下载"的信号。老代码缺这一步，
    所以删掉一集之后它永远认为下过了。

    为什么还要查索引：用户会定期把完结的番剧整个移到「已完結/」子目录。
    账本记的是移动前的路径，如果只认那个路径，一移动就判定"文件不存在"
    → 把整部番重新下一遍。所以找不到时按文件名在库里再查一次。
    """
    filename = entry.get("filename") or ""
    if not filename:
        return None

    folder = Path(os.path.expanduser(entry.get("folder") or ""))
    if not folder.is_absolute():
        folder = Path(os.path.expanduser(str(root))) / folder
    candidate = folder / filename
    if candidate.is_file():
        return candidate

    base = Path(os.path.expanduser(str(root)))
    if not base.is_dir():
        return None
    return _build_index(base).get(filename)


def is_downloaded(ledger: dict[str, Any], infohash: str, root: Path | str) -> bool:
    entry = lookup(ledger, infohash)
    return bool(entry) and downloaded_file(entry, root) is not None


def prune_missing(ledger: dict[str, Any], root: Path | str) -> list[str]:
    """清掉文件已不存在的记录，返回被清掉的指纹列表。

    只清"有 filename 但文件没了"的条目；没记 filename 的（迁移进来的
    老记录可能缺）保留，因为无法判断，宁可保守。
    """
    removed: list[str] = []
    for infohash, entry in list(ledger["downloads"].items()):
        if not entry.get("filename"):
            continue
        if downloaded_file(entry, root) is None:
            removed.append(infohash)
            del ledger["downloads"][infohash]
    return removed


# ── 番剧身份（决定放哪个文件夹） ──────────────────────────────────


def series_key(series: str) -> str:
    """番剧在账本里的键。用归一化后的番名，避免繁简/空格差异产生重复条目。"""
    return normalize_name(series)


def set_series_folder(ledger: dict[str, Any], series: str, folder: str, bangumi_id: str = "") -> None:
    key = series_key(series)
    node = ledger["series"].setdefault(key, {"name": series, "folders": []})
    node["name"] = node.get("name") or series
    if bangumi_id:
        node["bangumi_id"] = bangumi_id
    if folder and folder not in node["folders"]:
        node["folders"].append(folder)


def folder_for_series(ledger: dict[str, Any], series: str) -> str | None:
    node = ledger["series"].get(series_key(series))
    if not node:
        return None
    folders = node.get("folders") or []
    return folders[0] if folders else None


# ── 繁简与名称归一化 ─────────────────────────────────────────────

_TRADITIONAL_MAP: dict[str, str] | None = None


def load_traditional_map(data_dir: Path | None = None) -> dict[str, str]:
    """加载 OpenCC 的 TSCharacters 表（繁→简）。

    为什么用内置数据文件而不用 opencc 库：
    这个项目承诺零第三方依赖（launchd 直接调系统 python3）。
    表是纯数据，4149 条，Apache-2.0，放在 data/ 下即可。
    老代码只手写了 30 个字，导致「轉生貴族憑鑑定技能」
    转换后还剩「貴憑鑑」，繁体标题直接认不出番剧。
    """
    global _TRADITIONAL_MAP
    if _TRADITIONAL_MAP is not None:
        return _TRADITIONAL_MAP
    table: dict[str, str] = {}
    candidates = []
    if data_dir:
        candidates.append(Path(data_dir) / "TSCharacters.txt")
    candidates.append(Path(__file__).with_name("data") / "TSCharacters.txt")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) >= 2:
                    table[parts[0]] = parts[1]
        except Exception:
            continue
        if table:
            break
    _TRADITIONAL_MAP = table
    return table


def normalize_name(text: str) -> str:
    """把番名归一化成可比较的形式：繁转简、去标点空格、小写。"""
    import unicodedata

    table = load_traditional_map()
    converted = "".join(table.get(char, char) for char in (text or ""))
    converted = unicodedata.normalize("NFKC", converted).casefold()
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", converted)


# ── 集数解析（只用于归档，不用于判重） ───────────────────────────


def parse_episode(title: str) -> int | None:
    """从标题解析集数。解析失败返回 None——调用方必须能接受 None。

    为什么把 SxxEyy 放在前面：真实标题「某番 S03E04」老代码完全识别不了
    （返回 None），补上后至少能归档。但即使全部失效也不影响是否下载。
    """
    patterns = [
        r"(?i)(?<![a-z])s\d{1,2}e(\d{1,4})(?:v\d+)?",  # S03E04
        r"\s[-–—]\s*(\d{1,4})(?:v\d+)?\s*[\[\(]",
        r"\s[-–—]\s*(\d{1,4})(?:v\d+)?\s*$",
        r"第\s*(\d{1,4})\s*(?:话|話|集)",
        r"(?i)\bep?\s*(\d{1,3})(?:v\d+)?\b",
        r"[\[\(](\d{1,3})(?:v\d+)?[\]\)]",
    ]
    for pattern in patterns:
        match = re.search(pattern, title or "")
        if match:
            return int(match.group(1))
    return None


# ── 目录内查重（兜底，只用于手工放入的文件） ─────────────────────


def partial_files(folder: Path) -> set[str]:
    """目录里正在下载的临时文件，用于避免重复建任务。"""
    if not folder.is_dir():
        return set()
    return {
        path.name[: -len(PARTIAL_SUFFIX)]
        for path in folder.rglob("*" + PARTIAL_SUFFIX)
        if path.is_file()
    }


def is_being_downloaded(folder: Path, filename: str) -> bool:
    return filename in partial_files(folder)


def video_files(folder: Path) -> Iterable[Path]:
    """目录下所有已完成的视频文件（不含 .part）。"""
    if not folder.is_dir():
        return []
    return (
        path
        for path in folder.rglob("*")
        if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
    )
