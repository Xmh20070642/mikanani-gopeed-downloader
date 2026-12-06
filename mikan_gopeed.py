#!/usr/bin/env python3
"""Mikan RSS to Gopeed automation with conservative duplicate protection."""

from __future__ import annotations

import argparse
import difflib
import fcntl
import hashlib
import html
import json
import os
import re
import subprocess
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterable

import ledger as ledger_mod


VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".m2ts", ".webm"}
__version__ = "2.0.1"
USER_AGENT = f"mikan-gopeed/{__version__}"

def _build_traditional_map() -> dict[int, str]:
    """繁→简转换表。用 OpenCC 的 TSCharacters 数据（data/TSCharacters.txt），
    不再手写几十个字。

    为什么必须用完整表：老版本只映射了 30 个字，
    「轉生貴族憑鑑定技能扭轉人生」转换后还剩「轉生貴族憑鑑定技能扭转人生」——
    貴、憑、鑑 都没转，繁体标题因此认不出已有目录，会被当成新番。
    数据是纯文本、Apache-2.0，不引入任何第三方库。
    """
    table = ledger_mod.load_traditional_map()
    if not table:
        return {}
    # str.translate 需要「码点 → 字符串」的映射
    return {ord(char): replacement for char, replacement in table.items()}


TRADITIONAL_MAP: dict[int, str] = _build_traditional_map()

CN_NUM = {
    "零": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
}

CN_SEASON = {
    1: "一",
    2: "二",
    3: "三",
    4: "四",
    5: "五",
    6: "六",
    7: "七",
    8: "八",
    9: "九",
    10: "十",
    11: "十一",
    12: "十二",
}


_log_path: Path | None = None
_LOG_MAX_BYTES = 10 * 1024 * 1024
_LOG_KEEP = 3


def configure_log(path: Path | None) -> None:
    """设置日志文件。写文件时自带时间戳并按大小轮转。

    为什么要自己写日志而不靠 launchd 重定向：
    plist 的 StandardOutPath 只会无限追加，实测已经涨到 13.8MB / 65528 行，
    而且每行没有时间，出问题无法定位是哪一轮、什么时候。
    """
    global _log_path
    _log_path = Path(path) if path else None


def _rotate_log(path: Path) -> None:
    """超过上限就轮转：.log → .log.1 → .log.2 …，最多保留 _LOG_KEEP 份。"""
    try:
        if not path.exists() or path.stat().st_size < _LOG_MAX_BYTES:
            return
        for index in range(_LOG_KEEP - 1, 0, -1):
            older = path.with_suffix(path.suffix + f".{index}")
            newer = path.with_suffix(path.suffix + f".{index + 1}")
            if older.exists():
                older.replace(newer)
        path.replace(path.with_suffix(path.suffix + ".1"))
    except Exception:
        pass


def write_log(message: str) -> None:
    """带时间戳写日志文件。失败不影响主流程。"""
    if _log_path is None:
        return
    try:
        _rotate_log(_log_path)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        _log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(_log_path, "a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {sanitize_token(message)}\n")
    except Exception:
        pass


def log(message: str, *, verbose: bool = True) -> None:
    if verbose:
        print(message, flush=True)
        write_log(message)


def curl_bytes(
    url: str,
    *,
    method: str = "GET",
    payload: Any = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    unix_socket: str = "",
) -> bytes:
    cmd = ["curl", "-fsSL", "-A", USER_AGENT, "--max-time", str(timeout)]
    if unix_socket:
        cmd.extend(["--unix-socket", unix_socket])
    cmd.extend(["-X", method])
    for key, value in (headers or {}).items():
        cmd.extend(["-H", f"{key}: {value}"])
    if payload is not None:
        # ensure_ascii=True：Gopeed 的 /forward 通道按字节解码 JSON，非 ASCII 会被读成乱码，
        # 所以负载必须全用 \uXXXX 转义，保持传输层纯 ASCII
        cmd.extend(
            [
                "-H",
                "Content-Type: application/json",
                "--data-binary",
                json.dumps(payload),
            ]
        )
    cmd.append(url)
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"curl failed for {sanitize_token(url)}: {sanitize_token(detail)}")
    return result.stdout


def sanitize_token(text: str) -> str:
    # RSS URL 内嵌 Mikan token，避免随错误信息写进日志
    return re.sub(r"(token=)[^&\s]+", r"\1<redacted>", text, flags=re.IGNORECASE)


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def child_text(item: ET.Element, name: str) -> str:
    for child in item.iter():
        if local_name(child.tag) == name and child.text:
            return child.text.strip()
    return ""


def parse_rss(raw: bytes) -> list[dict[str, str]]:
    root = ET.fromstring(raw)
    items: list[dict[str, str]] = []
    for item in root.findall(".//item"):
        torrent_url = ""
        for child in item.iter():
            if local_name(child.tag) == "enclosure":
                torrent_url = child.attrib.get("url", "").strip()
                break
        items.append(
            {
                "title": child_text(item, "title"),
                "link": child_text(item, "link"),
                "guid": child_text(item, "guid"),
                "torrent_url": torrent_url,
            }
        )
    return items


def extract_magnet_links(text: str) -> list[str]:
    decoded = html.unescape(text)
    links = re.findall(r"magnet:\?[^\s\"'<>]+", decoded, flags=re.IGNORECASE)
    cleaned = [link.rstrip(".,;)]}") for link in links]
    return list(dict.fromkeys(cleaned))


def _bdecode(raw: bytes, index: int, info_span: dict[str, tuple[int, int]]) -> tuple[Any, int]:
    marker = raw[index : index + 1]
    if marker == b"i":
        end = raw.index(b"e", index)
        return int(raw[index + 1 : end]), end + 1
    if marker == b"l":
        values: list[Any] = []
        index += 1
        while raw[index : index + 1] != b"e":
            value, index = _bdecode(raw, index, info_span)
            values.append(value)
        return values, index + 1
    if marker == b"d":
        values: dict[Any, Any] = {}
        index += 1
        while raw[index : index + 1] != b"e":
            key, index = _bdecode(raw, index, info_span)
            value_start = index
            value, index = _bdecode(raw, index, info_span)
            if key == b"info" and "span" not in info_span:
                info_span["span"] = (value_start, index)
            values[key] = value
        return values, index + 1
    colon = raw.index(b":", index)
    length = int(raw[index:colon])
    start = colon + 1
    return raw[start : start + length], start + length


def torrent_info(raw: bytes) -> tuple[str, list[str]]:
    info_span: dict[str, tuple[int, int]] = {}
    decoded, _ = _bdecode(raw, 0, info_span)
    if "span" not in info_span:
        raise ValueError("torrent has no info dictionary")
    start, end = info_span["span"]
    infohash = hashlib.sha1(raw[start:end]).hexdigest()

    trackers: list[str] = []
    if isinstance(decoded, dict):
        announce = decoded.get(b"announce")
        if isinstance(announce, bytes):
            trackers.append(announce.decode("utf-8", "replace"))
        announce_list = decoded.get(b"announce-list")
        if isinstance(announce_list, list):
            for group in announce_list:
                if isinstance(group, list):
                    trackers.extend(v.decode("utf-8", "replace") for v in group if isinstance(v, bytes))
                elif isinstance(group, bytes):
                    trackers.append(group.decode("utf-8", "replace"))
    return infohash, list(dict.fromkeys(trackers))


def magnet_from_torrent(raw: bytes) -> tuple[str, str]:
    infohash, trackers = torrent_info(raw)
    parts = [f"magnet:?xt=urn:btih:{infohash}"]
    for tracker in trackers:
        parts.append("&tr=" + urllib.parse.quote(tracker, safe=""))
    return "".join(parts), infohash


def extract_episode(title: str) -> int | None:
    patterns = [
        # S03E04 式编号：老代码完全识别不了，返回 None 会导致无法归档。
        # 注意必须放在 "- 04" 之前，否则 "S03E04" 里的 03 可能被误取。
        r"(?i)(?<![a-z])s\d{1,2}e(\d{1,4})(?:v\d+)?",
        r"\s[-–—]\s*(\d{1,4})(?:v\d+)?\s*[\[\(]",
        r"\s[-–—]\s*(\d{1,4})(?:v\d+)?\s*$",
        r"第\s*(\d{1,4})\s*(?:话|話|集)",
        r"(?i)\bep?\s*(\d{1,3})(?:v\d+)?\b",
        r"[\[\(](\d{1,3})(?:v\d+)?[\]\)]",
    ]
    for pattern in patterns:
        match = re.search(pattern, title)
        if match:
            return int(match.group(1))
    return None


def strip_episode(title: str) -> str:
    cleaned = re.sub(r"\[[^\]]+\]", " ", title)
    cleaned = re.sub(r"\s[-–—]\s*\d{1,4}(?:v\d+)?\b.*$", "", cleaned)
    cleaned = re.sub(r"第\s*\d{1,4}\s*(?:话|話|集)", " ", cleaned)
    cleaned = re.sub(r"(?i)\bep?\s*\d{1,3}(?:v\d+)?\b", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip(" -–—")


def chinese_density(text: str) -> int:
    return sum("\u4e00" <= char <= "\u9fff" for char in text)


def series_title(title: str) -> str:
    # 1) 移除全部括号组（半角 [] 与全角 【】，后者多为字幕组名）与集数尾缀 → 括号外文本
    outside = re.sub(r"【[^】]*】", " ", title)
    outside = re.sub(r"\[[^\]]*\]", " ", outside)
    outside = strip_episode(outside)
    # 2) 候选：括号外文本按 / 拆分的片段 + 含 / 的 [] 组内子段
    #    （兼容【字幕组】[番名A / 番名B / 罗马字] 双括号标题，取中日文密度最高者）
    candidates = []
    for part in outside.split("/"):
        part = part.strip()
        if chinese_density(part) > 0:
            candidates.append(part)
    for group in re.findall(r"\[([^\]]+)\]", title):
        if "/" not in group:
            continue
        for part in group.split("/"):
            part = part.strip()
            if chinese_density(part) >= 2:
                candidates.append(part)
    if not candidates:
        return re.sub(r"\s+", " ", outside).strip() or title.strip()
    selected = max(candidates, key=lambda part: (chinese_density(part), len(part)))
    selected = re.sub(r"^(?:TV|Web|BD|OVA|OAD)\s+", "", selected, flags=re.IGNORECASE)
    # 剥掉番名前面的英文原名（如 "GRAND BLUE 碧蓝之海" → "碧蓝之海"），
    # 但【只剥以空格分隔的完整英文词】，不能碰番名自带的数字。
    # 区分依据是"有没有空格"：
    #   "GRAND BLUE 碧蓝之海" 有空格 → 剥；得到 "碧蓝之海"（这是想要的）
    #   "2.5次元的诱惑"       无空格 → 保留；曾因无脑剥离变成 "次元的诱惑"
    #   "3年Z班"              无空格 → 保留；曾是 "年Z班"
    #   "86"                  无空格 → 保留
    selected = re.sub(r"^[A-Za-z0-9._-]+(?:\s+[A-Za-z0-9._-]+)*\s+(?=[\u4e00-\u9fff])", "", selected)
    return selected.strip() or title.strip()


def season_number(text: str) -> int | None:
    translated = text.translate(TRADITIONAL_MAP)
    match = re.search(r"第\s*([一二三四五六七八九十\d]+)\s*季", translated)
    if match:
        token = match.group(1)
        return int(token) if token.isdigit() else CN_NUM.get(token)
    match = re.search(r"(?:^|\s)([1-9]|1[0-2])(?:\s|$)", translated)
    return int(match.group(1)) if match else None


def normalize_text(text: str) -> str:
    translated = unicodedata.normalize("NFKC", text).translate(TRADITIONAL_MAP).casefold()

    def replace_cn_season(match: re.Match[str]) -> str:
        token = match.group(1)
        value = int(token) if token.isdigit() else CN_NUM.get(token)
        return f"s{value}" if value is not None else match.group(0)

    translated = re.sub(r"第\s*([一二三四五六七八九十\d]+)\s*季", replace_cn_season, translated)
    translated = re.sub(r"\s+([1-9]|1[0-2])\s*$", r"s\1", translated)
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", translated)


def similarity(left: str, right: str) -> float:
    if left == right:
        return 1.0
    if left and right and (left in right or right in left):
        return max(0.82, min(len(left), len(right)) / max(len(left), len(right)))
    return difflib.SequenceMatcher(None, left, right).ratio()


def classify_match(
    title: str,
    folders: list[str],
    aliases: dict[str, list[str]],
    *,
    threshold: float = 0.62,
    margin: float = 0.08,
) -> tuple[str, str, float]:
    """返回 (status, folder, score)，status 为 "matched"、"new" 或 "ambiguous"。"""
    target = normalize_text(series_title(title))
    target_season = season_number(series_title(title))
    scored: list[tuple[str, float]] = []
    for folder in folders:
        folder_season = season_number(folder)
        if target_season is not None and folder_season is not None and target_season != folder_season:
            continue
        names = [folder, *aliases.get(folder, [])]
        score = max(similarity(target, normalize_text(name)) for name in names)
        scored.append((folder, score))
    if not scored:
        return "new", "", 0.0
    scored.sort(key=lambda item: (-item[1], item[0]))
    best, best_score = scored[0]
    if best_score >= threshold:
        decisive = best_score >= 1.0 or len(scored) == 1 or best_score - scored[1][1] >= margin
        return ("matched" if decisive else "ambiguous"), best, best_score
    return "new", "", best_score


def new_folder_name(title: str) -> str:
    name = series_title(title)
    season = season_number(name)
    if season is not None:
        name = re.sub(r"第\s*[一二三四五六七八九十\d]+\s*季", "", name)
        name = re.sub(r"(?:^|\s)([1-9]|1[0-2])(?:\s|$)", " ", name)
        season_label = CN_SEASON.get(season, str(season))
        name = f"{name.strip()} 第{season_label}季"
    name = re.sub(r"[\\/:*?\"<>|]", "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:120] or "未命名番剧"


def episode_file(folder: Path, episode: int | None) -> Path | None:
    if episode is None:
        return None
    # 只认独立集数（在去扩展名的文件名主体里匹配）：
    # - 紧贴字母数字的不算：8bit 的 8、10bit 的 10、S03 的 03、1080P 的 10
    # - 小数不算：AAC 2.0 / DDP 5.1 音轨、H.264 编码
    # - 日期点段不算：[2026.08.05]
    # - 季标记不算：Season 2、第2季、8月
    # 算命中的特例：E01 / S03E04 紧贴 E 的集数；05v2 视为第 5 集；08END 视为第 8 集
    pattern = re.compile(
        rf"(?:(?<![0-9A-Za-z.])(?<!season )|(?<=[Ee]))"
        rf"0*{episode}(?:v\d+|end)?(?![0-9A-Za-z])(?!\.\d)(?![季月])",
        re.IGNORECASE,
    )
    for path in folder.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        stem = path.name[: -len(path.suffix)] if path.suffix else path.name
        if pattern.search(stem):
            return path
    return None


def _quality_rank(title: str) -> int:
    """资源优选评分：同一集多组发布时选更合适的。

    为什么不用"最高清"：实测 8K（4320p）那条在冷门时段解析超时、
    建任务直接失败；1080p 最稳。所以 1080p 给最高分，
    更高分辨率反而降一档，720p 更低。
    """
    text = title.upper()
    if "8K" in text or "4320" in text:
        return 2          # 体积大、易超时
    if "2160" in text or "4K" in text:
        return 3
    if "1080" in text:
        return 5          # 最稳，优先
    if "720" in text:
        return 4
    return 3              # 未标注分辨率，中等


def partial_episode(folder: Path, episode: int | None) -> bool:
    """这一集是不是正在下载（存在对应的 .part 文件）。

    为什么要单独判断：补下载时如果只看已完成文件，正在下的那集
    会被当成"还没有"，于是重复排一次任务。实测转生贵族第 1-5 集
    正在下载时被重复排了 5 个任务。
    """
    if episode is None or not folder.is_dir():
        return False
    pattern = re.compile(
        rf"(?:(?<![0-9A-Za-z.])(?<!season )|(?<=[Ee]))"
        rf"0*{episode}(?:v\d+|end)?(?![0-9A-Za-z])(?!\.\d)(?![季月])",
        re.IGNORECASE,
    )
    for path in folder.rglob("*" + ledger_mod.PARTIAL_SUFFIX):
        if not path.is_file():
            continue
        # 去掉 .part 后再去扩展名，得到文件名主体
        base = path.name[: -len(ledger_mod.PARTIAL_SUFFIX)]
        stem = base[: -len(Path(base).suffix)] if Path(base).suffix else base
        if pattern.search(stem):
            return True
    return False


def episode_downloading(folder: Path, filename: str) -> bool:
    """这一集是不是正在下载（存在 .part 文件）。

    为什么要单独判断：Gopeed 下载中会生成 `<文件名>.part`。
    老逻辑只看 VIDEO_EXTENSIONS，.part 不在其中，于是"正在下的这集"
    每轮都被判成"没有这集"，可能重复建任务。
    判定用文件名前缀匹配，因为 .part 的完整名是「文件名 + .part」。
    """
    if not folder.is_dir():
        return False
    target = filename.strip()
    if not target:
        return False
    return any(
        path.name == target + ledger_mod.PARTIAL_SUFFIX
        for path in folder.rglob("*" + ledger_mod.PARTIAL_SUFFIX)
        if path.is_file()
    )


def item_hash(item: dict[str, str]) -> str | None:
    for value in item.values():
        match = re.search(r"(?<![0-9a-fA-F])([0-9a-fA-F]{40})(?![0-9a-fA-F])", value)
        if match:
            return match.group(1).lower()
    return None


def item_keys(item: dict[str, str]) -> list[str]:
    return [
        item.get("guid", ""),
        item_hash(item) or "",
        f"{series_title(item['title'])}|{extract_episode(item['title'])}",
    ]


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"seen": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        broken = path.with_suffix(".json.corrupt")
        try:
            path.replace(broken)
        except Exception:
            pass
        notify(f"去重状态文件损坏已重建：{path.name}（{exc}）")
        return {"seen": {}}
    value.setdefault("seen", {})
    return value


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def save_state(path: Path, state: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2))


def mark_seen(state: dict[str, Any], item: dict[str, str], action: str) -> None:
    for key in filter(None, item_keys(item)):
        state["seen"][key] = action


def is_seen(state: dict[str, Any], item: dict[str, str]) -> bool:
    return any(key in state["seen"] for key in filter(None, item_keys(item)))


RECORD_HEADER = """# 番剧更新记录

由「番剧自动下载」服务自动维护：RSS 有更新且下载完成后，新记录会加在最上面（时间 + 标题）。
本文件可以直接编辑。

"""


def load_pending(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception as exc:
        notify(f"下载跟踪文件损坏已重置：{path.name}（{exc}）")
        return {}


def save_pending(path: Path, pending: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(pending, ensure_ascii=False, indent=2))


def make_pending_entry(
    item: dict[str, str], target: Path, episode: int | None, files: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "title": item["title"],
        "series": target.name,
        "episode": episode,
        "target": str(target),
        "created_ts": time.time(),
        "expected_files": [str(f.get("name", "")) for f in files][:5],
        "keys": item_keys(item),
    }


def prepend_record(path: Path, lines: list[str], backup_path: Path | None = None) -> None:
    # 桌面文件必须由服务进程（launchd 身份）创建和读写：其他进程创建的文件带
    # com.apple.provenance 属性，服务进程访问会被 macOS 拒绝。读不到时退回备份。
    text = None
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else None
    except Exception:
        text = None
    if text is None and backup_path is not None and backup_path.exists():
        text = backup_path.read_text(encoding="utf-8")
    if text is None:
        text = RECORD_HEADER
    cut = text.find("\n## ")
    head = text if cut < 0 else text[: cut + 1]
    body = "" if cut < 0 else text[cut + 1 :]
    section = ("\n".join(lines).rstrip() + "\n\n") if lines else ""
    merged = head + section + body
    atomic_write_text(path, merged)
    if backup_path is not None:
        try:
            atomic_write_text(backup_path, merged)
        except Exception:
            pass


def new_video_files_since(target: Path, since_ts: float) -> list[str]:
    if not target.exists():
        return []
    names = [
        path.name
        for path in target.rglob("*")
        if path.is_file()
        and path.suffix.lower() in VIDEO_EXTENSIONS
        and path.stat().st_mtime >= since_ts - 30
    ]
    return sorted(dict.fromkeys(names))


def record_done_entry(
    record_path: Path, entry: dict[str, Any], backup_path: Path | None = None
) -> None:
    when = time.strftime("%Y-%m-%d %H:%M")
    disk = new_video_files_since(Path(entry["target"]), entry["created_ts"])
    names = list(dict.fromkeys(disk + [n for n in entry.get("expected_files", []) if n]))
    episode = entry.get("episode")
    title_part = f"{entry['series']} 第 {episode} 集" if episode is not None else entry["series"]
    lines = [f"## {when}", f"- **{title_part}**"]
    if entry.get("title"):
        lines.append(f"  - RSS 标题：{entry['title']}")
    for name in names[:3]:
        lines.append(f"  - 文件：`{name}`")
    prepend_record(record_path, lines, backup_path)


def make_ledger_hook(book: dict[str, Any], root: Path):
    """构造"下载完成时回填账本"的回调。

    为什么必须回填真实文件名：账本判断"文件还在不在"靠的就是这个名字。
    任务创建时只知道 RSS 标题，真实落盘名可能与标题完全不同
    （例如 RSS 的「第 57 集」落地叫 S03E09），必须从 Gopeed 拿。
    """

    def hook(entry: dict[str, Any], task: dict[str, Any]) -> None:
        task_name = str(task.get("name") or "")
        if not task_name:
            return
        meta = task.get("meta") or {}
        url = ((meta.get("req") or {}).get("url") or "")
        infohash = ledger_mod.infohash_from_magnet(url)
        if not infohash:
            # 老任务可能是 .torrent 直链，没有指纹；按标题里的 key 兜底
            keys = entry.get("keys") or []
            infohash = next((k for k in keys if re.fullmatch(r"[0-9a-fA-F]{40}", k or "")), "")
        if not infohash:
            return
        existing = ledger_mod.lookup(book, infohash) or {}
        folder = Path(entry["target"]).name
        ledger_mod.record_download(
            book,
            infohash=infohash,
            series=entry.get("series") or existing.get("series") or folder,
            folder=folder,
            filename=task_name,
            episode=entry.get("episode"),
            title=entry.get("title") or existing.get("title") or "",
            task_id=str(task.get("id") or ""),
            needs_review=existing.get("needs_review", False),
        )
        ledger_mod.set_series_folder(book, entry.get("series") or folder, folder)
        log(f"LEDGER recorded {infohash[:12]}… -> {task_name[:50]}", verbose=True)

    return hook


def check_pending_downloads(
    client: "GopeedClient",
    pending_path: Path,
    record_path: Path,
    state: dict[str, Any],
    *,
    max_attempts: int = 3,
    verbose: bool = False,
    backup_path: Path | None = None,
    ledger_hook: Any = None,
) -> None:
    pending = load_pending(pending_path)
    if not pending:
        return
    try:
        tasks = client.call("GET", "/api/v1/tasks")
    except Exception as exc:
        log(f"pending download check skipped: {exc}", verbose=verbose)
        return
    index = {}
    for task in tasks if isinstance(tasks, list) else tasks.get("tasks", []):
        if isinstance(task, dict) and task.get("id"):
            index[task["id"]] = task
    for task_id, entry in list(pending.items()):
        status = (index.get(task_id) or {}).get("status")
        target = Path(entry["target"])
        if status == "done":
            try:
                record_done_entry(record_path, entry, backup_path)
            except Exception as exc:
                log(f"ERROR record write failed for {entry['title']!r}: {exc}", verbose=True)
                notify(f"番剧更新记录写入失败，下轮自动重试：{entry['title']}")
                continue
            # 下载完成才知道真实落盘名。回填账本后，"文件还在不在"
            # 才有判断依据——这是账本能自愈的前提。
            if ledger_hook is not None:
                try:
                    ledger_hook(entry, index.get(task_id) or {})
                except Exception as exc:
                    log(f"WARN ledger hook failed for {entry['title']!r}: {exc}", verbose=True)
            del pending[task_id]
            log(f"RECORDED download of {entry['title']!r} into {record_path.name}", verbose=verbose)
            ep = entry.get("episode")
            label = f"{entry['series']} 第 {ep} 集" if ep is not None else entry["series"]
            push_imessage(f"✅ {label} 下载完成")
        elif status == "error":
            # 失败任务必须从 Gopeed 删除，否则它的 btih 会一直占据哈希去重名单，
            # 下一轮的重新创建会被挡住，"重试"永远不会真正发生
            try:
                client.call("DELETE", f"/api/v1/tasks/{task_id}?force=true", timeout=30)
            except Exception as exc:
                log(f"ERROR deleting failed task {task_id}: {exc}", verbose=True)
            attempts = state.setdefault("download_attempts", {})
            series_key = (entry.get("keys") or ["", "", task_id])[-1]
            n = attempts.get(series_key, 0) + 1
            if n >= max_attempts:
                for key in filter(None, entry.get("keys", [])):
                    state["seen"][key] = "failed"
                attempts.pop(series_key, None)
                notify(f"番剧多次下载失败，已放弃本轮更新：{entry['title']}")
                push_imessage(f"❌ {entry['title']} 多次下载失败（已试 {n} 次），请手动处理")
            else:
                attempts[series_key] = n
                for key in filter(None, entry.get("keys", [])):
                    state["seen"].pop(key, None)
                notify(f"番剧下载失败（第 {n}/{max_attempts} 次），下轮自动重试：{entry['title']}")
            log(f"TASK ERROR {entry['title']!r} attempts={n}", verbose=True)
            del pending[task_id]
        elif task_id not in index:
            # 任务在 Gopeed 里消失了：若文件已落地则照常记录，否则视为用户主动删除
            disk = new_video_files_since(target, entry["created_ts"])
            if disk:
                entry["expected_files"] = disk
                try:
                    record_done_entry(record_path, entry, backup_path)
                except Exception as exc:
                    log(f"ERROR record write failed for {entry['title']!r}: {exc}", verbose=True)
                else:
                    log(f"RECORDED vanished-task download of {entry['title']!r}", verbose=verbose)
            else:
                log(f"pending task vanished without files: {entry['title']!r}", verbose=True)
            del pending[task_id]
        save_pending(pending_path, pending)


class GopeedClient:
    def __init__(
        self,
        base_url: str,
        token: str = "",
        unix_socket: str = "",
        *,
        start_app: bool = True,
        app_name: str = "Gopeed",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.unix_socket = str(Path(unix_socket).expanduser()) if unix_socket else ""
        self.start_app = start_app
        self.app_name = app_name

    def call(self, method: str, path: str, payload: Any = None, *, timeout: int = 30) -> Any:
        transports = ["socket", "http"] if self.unix_socket else ["http"]
        errors: list[str] = []
        raw = b""
        for transport in transports:
            if transport == "socket" and not Path(self.unix_socket).exists():
                errors.append("socket: not found")
                continue
            try:
                raw = self._transport(transport, method, path, payload, timeout=timeout)
                break
            except Exception as exc:
                errors.append(f"{transport}: {exc}")
        else:
            raise RuntimeError(" | ".join(errors))
        result = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(result, dict) and result.get("code", 0) != 0:
            raise RuntimeError(f"Gopeed API error: {result.get('msg') or result.get('code')}")
        return result.get("data", result) if isinstance(result, dict) else result

    def _transport(self, transport: str, method: str, path: str, payload: Any, *, timeout: int = 30) -> bytes:
        # 桌面版 Gopeed 默认不开 TCP API，只暴露本地 socket 的 /forward 转发通道
        if transport == "socket":
            return curl_bytes(
                "http://localhost/forward",
                method="POST",
                payload={"method": method, "path": path.lstrip("/"), "data": payload, "query": {}},
                timeout=timeout,
                unix_socket=self.unix_socket,
            )
        headers = {"X-Api-Token": self.token} if self.token else {}
        return curl_bytes(
            self.base_url + "/" + path.lstrip("/"),
            method=method,
            payload=payload,
            headers=headers,
            timeout=timeout,
        )

    def info(self, timeout: int = 10) -> Any:
        return self.call("GET", "/api/v1/info", timeout=timeout)

    def resolve(self, url: str, target: Path) -> dict[str, Any]:
        return self.call(
            "POST",
            "/api/v1/resolve",
            {"req": {"url": url}, "opts": {"path": str(target)}},
            timeout=150,
        )

    def create(self, url: str, target: Path, rid: str, select_files: list[int]) -> str:
        payload: dict[str, Any] = {"opts": {"path": str(target), "selectFiles": select_files}}
        if rid:
            payload["rid"] = rid
        else:
            payload["req"] = {"url": url, "labels": {"source": "mikan-rss"}}
        return self.call("POST", "/api/v1/tasks", payload, timeout=60)

    def task_hashes(self) -> set[str]:
        """Gopeed 里【未完成】任务的指纹。

        为什么只算未完成：已完成的任务代表"下过了"，但文件可能被用户删掉
        或移走。老版本把 done 任务也算进来，导致删掉文件后永远下不回来
        （实测 Gopeed 里 125 个 done 任务的哈希一直占着去重名单）。
        现在"下过没有"交给账本按真实文件判断，任务哈希只负责
        "是不是正在下/排队中"，避免重复建任务。
        """
        try:
            tasks = self.call("GET", "/api/v1/tasks")
        except Exception:
            return set()
        hashes: set[str] = set()

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                for nested in value.values():
                    walk(nested)
            elif isinstance(value, list):
                for nested in value:
                    walk(nested)
            elif isinstance(value, str):
                for match in re.findall(r"btih:([0-9a-fA-F]{40})", value, flags=re.IGNORECASE):
                    hashes.add(match.lower())

        for task in tasks if isinstance(tasks, list) else tasks.get("tasks", []):
            if isinstance(task, dict) and task.get("status") == "done":
                continue
            walk(task)
        return hashes


def find_resource_files(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        files = value.get("files")
        if isinstance(files, list) and all(isinstance(item, dict) and "name" in item for item in files):
            return files
        for nested in value.values():
            found = find_resource_files(nested)
            if found:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = find_resource_files(nested)
            if found:
                return found
    return []


def video_indexes(files: Iterable[dict[str, Any]]) -> list[int]:
    indexes: list[int] = []
    for index, item in enumerate(files):
        name = str(item.get("name", ""))
        if Path(name).suffix.lower() in VIDEO_EXTENSIONS:
            indexes.append(index)
    return indexes


_notifications: list[str] = []


def notify(message: str) -> None:
    # 聚合到本轮结束时统一发送，避免一次循环弹多条通知
    _notifications.append(message)


def flush_notifications() -> None:
    if not _notifications:
        return
    combined = "\n".join(dict.fromkeys(_notifications))
    _notifications.clear()
    if len(combined) > 400:
        combined = combined[:400] + "…"
    # ensure_ascii=False：AppleScript 字符串不解析 \uXXXX，必须直接用中文
    script = f'display notification {json.dumps(combined, ensure_ascii=False)} with title "番剧自动下载"'
    subprocess.run(
        ["osascript", "-e", script],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


_push_enabled = False
_push_target = ""
_pushed_recently: dict[str, float] = {}
PUSH_DEDUPE_SECONDS = 300


def configure_push(config: dict[str, Any]) -> None:
    """读取 push 配置：imessage_target 为空则不推送。"""
    global _push_enabled, _push_target
    push_cfg = config.get("push") or {}
    _push_enabled = bool(push_cfg.get("enabled", True))
    _push_target = str(push_cfg.get("imessage_target", "") or "").strip()


def push_imessage(message: str) -> bool:
    """通过 macOS Messages 给自己发 iMessage（iPhone 弹系统通知）。
    走 osascript 调本地 Messages.app，服务端不发起任何 URL 请求。

    为什么必须显式指定 iMessage service：
    老写法 `send ... to buddy "<地址>"` 让 Messages 自己去挑服务。
    当目标地址（Apple ID 邮箱）能通过多个途径到达时（iMessage 账号 +
    同一 Apple ID 绑定的其它地址），Messages 会为每个匹配各发一次，
    于是同一条通知在手机上出现多条。显式取 service type = iMessage
    再找对应 buddy，只发一次。

    为什么加去重：wait_for_records 盯梢期间会释放运行锁，
    另一轮巡检可能同时看到同一个"下载完成"并各自推送。用
    message 文本做 5 分钟窗口的去重键，避免这种情况重复弹通知。

    为什么加日志：老版本推送完全不写日志，出现"收到几条"的问题时
    无法判断是代码发了多次、还是 Messages 转发成了多条。
    """
    if not _push_enabled or not _push_target:
        return False

    # 5 分钟内同一条内容不重复推送（跨进程靠时间戳文件无法共享，
    # 这里只防同一进程内的重复；跨进程由 pending 的删除顺序保证）
    now = time.time()
    last = _pushed_recently.get(message)
    if last is not None and (now - last) < PUSH_DEDUPE_SECONDS:
        log(f"PUSH skipped (duplicate within {PUSH_DEDUPE_SECONDS}s): {message[:50]}", verbose=True)
        return True
    _pushed_recently[message] = now
    # 清理过期键，避免长期运行后无限增长
    for key in [k for k, ts in _pushed_recently.items() if now - ts > PUSH_DEDUPE_SECONDS]:
        _pushed_recently.pop(key, None)

    esc = lambda s: str(s).replace("\\", "\\\\").replace('"', '\\"')
    script = (
        'tell application "Messages"\n'
        '  set targetService to 1st service whose service type = iMessage\n'
        '  set targetBuddy to buddy "'
        + esc(_push_target)
        + '" of targetService\n'
        '  send "'
        + esc(message)
        + '" to targetBuddy\n'
        'end tell'
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            check=False, timeout=30,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        ok = result.returncode == 0
        log(
            f"PUSH {'ok' if ok else 'FAILED'} rc={result.returncode}: {message[:60]}",
            verbose=True,
        )
        if not ok:
            detail = result.stderr.decode("utf-8", "replace").strip()[:200]
            log(f"PUSH error detail: {detail}", verbose=True)
        return ok
    except Exception as exc:
        log(f"PUSH exception: {exc}", verbose=True)
        return False


def gopeed_ready(client: GopeedClient, *, allow_launch: bool, verbose: bool) -> bool:
    try:
        client.info()
        return True
    except Exception as exc:
        log(f"Gopeed API unavailable: {exc}", verbose=verbose)
    if not allow_launch or not client.start_app:
        return False
    log(f"launching {client.app_name} via open -a ...", verbose=verbose)
    subprocess.run(
        ["open", "-a", client.app_name],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(15):
        time.sleep(2)
        try:
            client.info()
            log("Gopeed API is ready after launch", verbose=verbose)
            return True
        except Exception:
            continue
    return False


_bangumi_cache: dict[str, dict[str, str]] = {}


# 简繁标记。真实数据里的写法：
# 简体：CHS / 简日 / 简体 / GB；繁体：CHT / 繁日 / 繁体 / BIG5。
# 判断顺序：先看简体标记，再看繁体。因为「简繁内嵌」这类双字幕版含简体，应放行。
ZH_TRAD_MARKERS = ("繁", "CHT", "BIG5", "Trad", "TRAD")
ZH_SIMP_MARKERS = ("简", "CHS", "GB", "Simp", "SIMP")


def subtitle_variant(title: str) -> str:
    """判断标题是简体(simp)、繁体(trad)还是未知(unknown)。"""
    upper = title.upper()
    has_simp = any(marker.upper() in upper for marker in ZH_SIMP_MARKERS)
    if has_simp:
        return "simp"
    has_trad = any(marker.upper() in upper for marker in ZH_TRAD_MARKERS)
    if has_trad:
        return "trad"
    return "unknown"


def is_traditional_only(title: str) -> bool:
    """仅看这一条标题是否有"只有繁体"的标记。"""
    return subtitle_variant(title) == "trad"


def subtitle_group(title: str) -> str:
    """取字幕组名（标题最前面的 [xx] 或 【xx】）。取不到返回空字符串。"""
    match = re.match(r"^[\[【]([^\]】]+)[\]】]", title or "")
    return match.group(1).strip() if match else ""


def prefer_simplified_within(
    candidates: list[dict[str, str]],
) -> list[dict[str, str]]:
    """同一部番、同一集有多条候选时，只在【同组同集重复发布】的范围内优选简体。

    为什么不是无条件跳过繁体：
    ANi 是台湾字幕组，只发繁体（实测某番页面里 ANi 的 10 条全是 CHT）。
    无条件跳过繁体会让这些番永久漏下。正确做法是：
      - 同一组同一集既发了简体又发了繁体 → 只留简体
      - 该组只发繁体 → 正常下载繁体
      - 不同组之间不做简繁取舍（那是"选哪个组"的问题，另有规则）
    返回筛选后的候选列表，保持原有顺序。
    """
    # 按 (组, 集) 分组，找出每组里有简体版本的
    groups_with_simp: set[tuple[str, int | None]] = set()
    for candidate in candidates:
        variant = subtitle_variant(candidate.get("title", ""))
        if variant != "simp":
            continue
        key = (subtitle_group(candidate.get("title", "")), extract_episode(candidate.get("title", "")))
        groups_with_simp.add(key)

    kept: list[dict[str, str]] = []
    for candidate in candidates:
        title = candidate.get("title", "")
        variant = subtitle_variant(title)
        if variant != "trad":
            kept.append(candidate)
            continue
        key = (subtitle_group(title), extract_episode(title))
        # 同组同集已经有简体版本 → 跳过这条繁体
        if key in groups_with_simp:
            continue
        kept.append(candidate)
    return kept


def fetch_bangumi_episodes(bangumi_id: str) -> list[dict[str, str]]:
    """列出番剧页面上所有已发布的剧集（含标题、条目链接、磁力）。

    为什么需要：季度中期才订阅的番剧，RSS 只保留最近几条，
    之前播过的集数在订阅里根本不出现，只能手动补。
    番剧页面（/Home/Bangumi/<id>）列出了该番全部发布记录，
    按它补齐即可，不需要人一集集去找。

    返回按发布顺序（页面从上到下），失败返回空列表，不影响正常流程。
    """
    if not bangumi_id:
        return []
    try:
        page = curl_bytes(f"https://mikanani.me/Home/Bangumi/{bangumi_id}", timeout=25)
        text = page.decode("utf-8", "replace")
    except Exception:
        return []

    episodes: list[dict[str, str]] = []
    # 每行结构：<a class="magnet-link-wrap" href="/Home/Episode/<hash>">标题</a>
    # 同一行还带 magnet 的 data-clipboard-text
    pattern = re.compile(
        r'<a class="magnet-link-wrap"[^>]*href="/Home/Episode/([0-9a-fA-F]{40})"[^>]*>(.*?)</a>',
        re.S,
    )
    for match in pattern.finditer(text):
        episode_hash, raw_title = match.group(1), match.group(2)
        title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        title = re.sub(r"\s+", " ", title)
        if not title:
            continue
        episodes.append({
            "title": title,
            "link": f"https://mikanani.me/Home/Episode/{episode_hash}",
            "guid": title,
            "torrent_url": "",
        })
    return episodes


def fetch_bangumi_info(link: str) -> dict[str, str]:
    """从条目页取官方番名和番剧编号。

    为什么要取：季度初期刚订阅的新番，RSS 标题里的番名往往和用户
    已有的文件夹对不上（字幕组写法五花八门）。Mikan 条目页里有
    `bangumi-title`（官方中文番名）和 `/Home/Bangumi/<id>`（番剧编号），
    用官方名建目录，比从标题里猜要准得多。
    这个页面本来每轮就为取磁力而抓，不增加额外请求。

    失败返回空字典，调用方退回标题解析——绝不能因为拿不到而阻断下载。
    """
    if link in _bangumi_cache:
        return _bangumi_cache[link]
    try:
        page = curl_bytes(link, timeout=20).decode("utf-8", "replace")
    except Exception:
        _bangumi_cache[link] = {}
        return {}
    info: dict[str, str] = {}
    match = re.search(r'<p class="bangumi-title">(.*?)</p>', page, re.S)
    if match:
        name = html.unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip()
        name = re.sub(r"\s+", " ", name)
        if name:
            info["name"] = name
    id_match = re.search(r"/Home/Bangumi/(\d+)", page)
    if id_match:
        info["bangumi_id"] = id_match.group(1)
    _bangumi_cache[link] = info
    return info


def resolve_item_source(item: dict[str, str]) -> tuple[str, str, str | None]:
    page_error = ""
    if item["link"]:
        try:
            links = extract_magnet_links(curl_bytes(item["link"]).decode("utf-8", "replace"))
            if links:
                match = re.search(r"btih:([0-9a-fA-F]{40})", links[0], flags=re.IGNORECASE)
                return links[0], "magnet", match.group(1).lower() if match else fallback_hash
        except Exception as exc:
            page_error = str(exc)
    if item["torrent_url"]:
        try:
            magnet, infohash = magnet_from_torrent(curl_bytes(item["torrent_url"]))
            return magnet, "torrent-infohash", infohash
        except Exception as exc:
            page_error = f"{page_error}; torrent: {exc}"
    if item["torrent_url"]:
        return item["torrent_url"], "torrent-url", fallback_hash
    raise RuntimeError(f"no magnet or torrent source: {page_error}")


_run_lock = None


def acquire_run_lock(state_path: Path) -> bool:
    # launchd 不会并发拉起同一 label，但手动 --once 可能撞上定时轮次；
    # 拿不到锁就直接放弃本轮，避免两个进程互相覆盖 state/pending。
    global _run_lock
    handle = open(state_path.with_suffix(".lock"), "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _run_lock = handle
    return True


def release_run_lock() -> None:
    # 常驻进程（如网页面板）在每轮刷新结束后需要显式释放，否则同进程内后续刷新拿不到锁
    global _run_lock
    if _run_lock:
        try:
            _run_lock.close()
        except Exception:
            pass
        _run_lock = None


def wait_for_records(
    client: "GopeedClient",
    pending_path: Path,
    record_path: Path,
    state: dict[str, Any],
    backup_path: Path,
    *,
    max_wait: int = 900,
    poll_interval: int = 15,
    max_attempts: int = 3,
    verbose: bool = False,
    state_path: Path | None = None,
    ledger_hook: Any = None,
) -> bool:
    """任务创建后在同一进程内盯梢：每 poll_interval 秒检查一次，
    全部下载完成并写入记录后返回 True；超时交给下一轮巡检兜底。
    传入 state_path 时睡眠期间释放运行锁并落盘 state、醒后重读，
    这样手动刷新和定时巡检不必等盯梢结束；返回时仍持有锁。"""
    deadline = time.time() + max(max_wait, 0)
    while True:
        try:
            check_pending_downloads(
                client,
                pending_path,
                record_path,
                state,
                max_attempts=max_attempts,
                verbose=verbose,
                backup_path=backup_path,
                ledger_hook=ledger_hook,
            )
        except Exception as exc:
            log(f"ERROR pending check failed (will retry): {exc}", verbose=True)
        if not load_pending(pending_path):
            return True
        if time.time() >= deadline:
            log(f"record wait timeout after {max_wait}s; falling back to next cycle", verbose=verbose)
            return False
        if state_path is None:
            time.sleep(poll_interval)
            continue
        # 先落盘再放锁小睡；拿回锁后重读，避免用旧快照覆盖别的轮次写入的去重状态
        save_state(state_path, state)
        release_run_lock()
        time.sleep(poll_interval)
        while not acquire_run_lock(state_path):
            time.sleep(1)
        fresh = load_state(state_path)
        state.clear()
        state.update(fresh)


def create_task_for(
    item: dict[str, str],
    target: Path,
    episode: int | None,
    client: "GopeedClient",
    state: dict[str, Any],
    state_path: Path,
    pending_path: Path,
    *,
    source: str | None = None,
) -> str:
    """解析资源并在 Gopeed 创建任务，登记去重状态与下载跟踪。返回 task_id。"""
    if source is None:
        source, _, _ = resolve_item_source(item)
    resolved = client.resolve(source, target)
    files = find_resource_files(resolved)
    if not files:
        raise RuntimeError("resource contains no downloadable files")
    selected = video_indexes(files)
    if not selected:
        selected = list(range(len(files)))
    rid = resolved.get("id", "") if isinstance(resolved, dict) else ""
    task_id = client.create(source, target, rid, selected)
    target.mkdir(parents=True, exist_ok=True)
    mark_seen(state, item, "created")
    state.setdefault("series_folders", {})[normalize_text(series_title(item["title"]))] = target.name
    save_state(state_path, state)  # 立即落盘，防止并发周期重复创建同一集
    pending = load_pending(pending_path)
    pending[str(task_id)] = make_pending_entry(item, target, episode, files)
    save_pending(pending_path, pending)
    return str(task_id)


def force_download_item(item: dict[str, str], config: dict[str, Any]) -> dict[str, Any]:
    """面板『立即下载』：清除该条目已见标记并强制创建任务。"""
    def _p(key: str, default: str) -> Path:
        value = os.path.expanduser(str(config.get(key, default)))
        return Path(value) if os.path.isabs(value) else Path(__file__).with_name(value)

    state_path = _p("state_path", "state.json")
    pending_path = _p("pending_path", "record-pending.json")
    root = Path(os.path.expanduser(config.get("anime_root", ".")))
    state = load_state(state_path)
    keys = [k for k in item_keys(item) if k]
    for key in keys:
        state["seen"].pop(key, None)
    state.get("download_attempts", {}).pop(keys[-1] if keys else "", None)
    save_state(state_path, state)

    episode = extract_episode(item["title"])
    folders = [q.name for q in root.iterdir() if q.is_dir() and q.name != config.get("completed_dir_name", "已完結")] if root.exists() else []
    status, matched_name, _ = classify_match(item["title"], folders, config.get("aliases") or {})
    target_name = matched_name if status == "matched" else new_folder_name(item["title"])
    target = root / target_name

    api_cfg = config.get("gopeed_api", {})
    client = GopeedClient(
        api_cfg.get("base_url", "http://127.0.0.1:9999"),
        api_cfg.get("token", ""),
        api_cfg.get("unix_socket", ""),
        start_app=False,
    )
    try:
        task_id = create_task_for(item, target, episode, client, state, state_path, pending_path)
        return {"ok": True, "task_id": task_id, "message": f"已创建下载：{item['title'][:40]}"}
    except Exception as exc:
        return {"ok": False, "message": f"创建失败：{exc}"}


def run_once(
    config: dict[str, Any],
    *,
    dry_run: bool,
    verbose: bool,
    on_scanned: Any = None,
) -> int:
    rss_url = config["rss_url"]
    root = Path(os.path.expanduser(config["anime_root"]))
    configure_log(Path(os.path.expanduser(str(
        config.get("log_path", Path.home() / "Library/Logs/mikan-gopeed.log")))))
    aliases = {str(key): list(value) for key, value in config.get("aliases", {}).items()}
    configure_push(config)
    state_path = Path(os.path.expanduser(
        config.get("state_path", Path(__file__).with_name("state.json"))))
    if not acquire_run_lock(state_path):
        log("another mikan-gopeed instance is running; skipping this cycle", verbose=True)
        return 0
    record_path = Path(os.path.expanduser(
        config.get("record_path", Path(__file__).with_name("番剧更新记录.md"))))
    backup_path = Path(os.path.expanduser(
        config.get("record_backup_path", Path(__file__).with_name("record-backup.md"))))
    pending_path = Path(os.path.expanduser(
        config.get("pending_path", Path(__file__).with_name("record-pending.json"))))

    # ── 指纹账本（默认关闭，跑稳后再打开） ───────────────────────
    # use_ledger=false 时完全走原来的逻辑，行为与 v1.3.3 一致。
    # 这样出问题能立刻切回旧逻辑对比，不用回退代码。
    use_ledger = bool(config.get("use_ledger", False))
    # 只下载简体：同一集有简/繁两个版本时，跳过只有繁体标记的条目。
    # 默认开启；无语言标记的条目不跳过（很多组不标，误杀代价更大）。
    prefer_simplified = bool(config.get("prefer_simplified", True))
    # 补下载：订阅较晚时会漏掉之前播过的集，用番剧页补齐。
    # 默认开启；关掉可节省网络请求（每轮只为已在追的番抓一次页面）。
    backfill_enabled = bool(config.get("backfill_missed", True))
    ledger_path = Path(os.path.expanduser(str(
        config.get("ledger_path", Path(__file__).with_name("ledger.json")))))
    book = ledger_mod.load_ledger(ledger_path) if use_ledger else ledger_mod.empty_ledger()
    ledger_dirty = False
    if use_ledger:
        log(f"ledger loaded: {len(book['downloads'])} downloads, "
            f"{len(book['series'])} series", verbose=verbose)

    state = load_state(state_path)
    completed_name = config.get("completed_dir_name", "已完結")
    # 护栏：根目录不存在说明番剧库可能被移动/删除。此时绝不能自动重建目录树，
    # 否则会悄悄生成一套"影子库"并把后续更新下进去。跳过下载并提醒。
    root_missing = not root.exists()
    if root_missing:
        notify(f"番剧根目录不存在，本轮跳过下载：{root}（移动过番剧库请更新 config.json 的 anime_root）")
        log(f"ERROR anime root does not exist: {root}", verbose=True)
        folders = []
    else:
        folders = [
            path.name
            for path in root.iterdir()
            if path.is_dir() and path.name != completed_name
        ]

    api_cfg = config.get("gopeed_api", {})
    client = GopeedClient(
        api_cfg.get("base_url", "http://127.0.0.1:9999"),
        api_cfg.get("token", ""),
        api_cfg.get("unix_socket", ""),
        start_app=api_cfg.get("start_app", True),
        app_name=api_cfg.get("app_name", "Gopeed"),
    )
    api_available = gopeed_ready(client, allow_launch=not dry_run, verbose=verbose)
    if not api_available:
        log("Gopeed API is not reachable; tasks can only be skipped this round", verbose=True)
    gopeed_hashes = client.task_hashes() if api_available else set()

    rss_error = ""
    try:
        items = parse_rss(curl_bytes(rss_url))
    except Exception as exc:
        rss_error = sanitize_token(str(exc))
        log(f"ERROR RSS fetch/parse failed (will retry next cycle): {rss_error}", verbose=True)
        if time.time() - state.get("last_rss_notify", 0) > 3600:
            notify("RSS 拉取失败，下轮自动重试（若刚更换 token 请检查 rss_url）")
            state["last_rss_notify"] = time.time()
        items = []
    summary = {
        "items": len(items),
        "skipped": 0,
        "created": 0,
        "would_create": 0,
        "errors": 0,
    }
    log(f"RSS items: {len(items)}", verbose=verbose)

    outcomes: list[dict[str, Any]] = []

    def note(
        item: dict[str, str],
        status: str,
        detail: str = "",
        target: Path | None = None,
        reason: str = "",
    ) -> None:
        """记录一条条目的去向。reason 是结构化的"为什么"，供面板筛选。

        为什么要 reason：老版本面板只说"已标记处理过"，
        看不出到底是账本命中、文件名命中还是护栏拦住。
        真实事故里用户只能翻日志才知道第 8 集为什么没下。
        """
        outcomes.append({
            "title": item.get("title", ""),
            "guid": item.get("guid", ""),
            "series": series_title(item.get("title", "")),
            "episode": extract_episode(item.get("title", "")),
            "status": status,
            "detail": detail,
            "reason": reason or ("backfill" if item.get("_backfill") else ""),
            "target": str(target) if target else "",
        })

    # ── 补下载：季度中期才订阅的番，RSS 里看不到之前播过的集 ──────
    # 番剧页面列出了该番全部发布记录，但它包含【所有字幕组】的版本。
    # 用户只想要自己订阅的那些组，否则整部番会被别的组重下一遍
    # （实测某番页面 76 条里，用户订阅的组只占一小部分）。
    # 所以：先确定订阅组名单，再只从番剧页面里挑这些组的条目。
    #
    # 频率限制：补下载是「补齐漏掉的历史集」，不是发现新集——
    # 新集由上面每轮的 RSS 巡检负责（10 分钟一次，不受此处影响）。
    # 番剧页面一天最多更新一集，每 10 分钟抓一次等于 143/144 次白抓。
    # 实测每轮 11 次请求、每天 1584 次；降频后每天只多 5 次。
    backfill_due = False
    if backfill_enabled and not root_missing and not dry_run:
        interval = max(3600, int(config.get("backfill_interval_seconds", 86400)))
        last_backfill = float(state.get("last_backfill_ts", 0) or 0)
        backfill_due = (time.time() - last_backfill) >= interval
        if not backfill_due:
            log(
                f"backfill skipped: last run {int((time.time()-last_backfill)/3600)}h ago "
                f"(interval {interval//3600}h)",
                verbose=verbose,
            )

    if backfill_due:
        # 订阅组 = 当前 RSS 里出现的组名（RSS 就是用户订阅的列表）
        subscribed_groups = {
            subtitle_group(entry.get("title", ""))
            for entry in items
            if subtitle_group(entry.get("title", ""))
        }
        if subscribed_groups:
            log(f"subscribed groups: {sorted(subscribed_groups)}", verbose=verbose)

            tracked: dict[str, str] = {}   # bangumi_id -> 目录名
            for entry in items:
                if not entry.get("link"):
                    continue
                info = fetch_bangumi_info(entry["link"])
                bid = info.get("bangumi_id", "")
                if not bid:
                    continue
                folder = (state.get("bangumi_folders") or {}).get(bid, "")
                if not folder:
                    name_key = normalize_text(info.get("name", ""))
                    raw_folder = next(
                        (e.get("folder") for e in book["downloads"].values()
                         if e.get("folder") and normalize_text(e.get("series") or "") == name_key),
                        "",
                    )
                    # 账本里的 folder 可能是绝对路径，也可能只是目录名。
                    # 必须统一取目录名，否则 root/"绝对路径" 会拼成错误路径。
                    folder = Path(raw_folder).name if raw_folder else ""
                # 目录可能被改名，用官方番名在现有目录里再找一次
                if not (folder and (root / folder).is_dir()):
                    official = info.get("name", "")
                    current_folders = [
                        p.name for p in root.iterdir()
                        if p.is_dir() and p.name != completed_name
                    ]
                    if official and current_folders:
                        guess_status, guess_folder, _ = classify_match(
                            official, current_folders, aliases)
                        if guess_status == "matched" and (root / guess_folder).is_dir():
                            folder = guess_folder
                            log(f"backfill folder resolved by name: {official!r} -> {folder!r}",
                                verbose=verbose)
                if folder and (root / folder).is_dir():
                    tracked[bid] = folder

            for bid, folder in tracked.items():
                try:
                    published = fetch_bangumi_episodes(bid)
                except Exception as exc:
                    log(f"backfill skipped for {bid}: {exc}", verbose=True)
                    continue
                target_dir = root / folder

                # 只保留订阅组发布的条目。这一步是"别把整个番剧库塞满"的关键。
                mine = [
                    entry for entry in published
                    if subtitle_group(entry.get("title", "")) in subscribed_groups
                ]
                picked: dict[int, dict[str, str]] = {}
                for entry in mine:
                    episode_no = extract_episode(entry["title"])
                    if episode_no is None:
                        continue
                    current = picked.get(episode_no)
                    if current is None or _quality_rank(entry["title"]) > _quality_rank(current["title"]):
                        picked[episode_no] = entry

                # 同组同集有简繁两版时只留简体（组只发繁体则保留繁体）
                ranked = prefer_simplified_within(list(picked.values()))
                picked = {
                    extract_episode(e["title"]): e
                    for e in ranked if extract_episode(e["title"]) is not None
                }

                added = 0
                for episode_no, entry in sorted(picked.items()):
                    # 判断"这集有没有"看实际文件，不能只比对标题
                    if episode_file(target_dir, episode_no) is not None:
                        continue
                    if partial_episode(target_dir, episode_no):
                        continue
                    entry_hash = item_hash(entry)
                    if entry_hash and ledger_mod.lookup(book, entry_hash):
                        continue
                    entry["_backfill"] = "1"
                    items.append(entry)
                    added += 1
                if added:
                    log(f"BACKFILL {folder}: queued {added} missed episode(s) "
                        f"(from {len(mine)} subscribed-group posts)", verbose=True)

        # 只有真的跑完才记录时间：中途异常时不记，下轮会重试
        state["last_backfill_ts"] = time.time()
        log("backfill completed; next run in "
            f"{max(3600, int(config.get('backfill_interval_seconds', 86400)))//3600}h",
            verbose=verbose)

    # ── 简繁优选：同一组同一集既有简体又有繁体时，只下简体 ──────
    # 必须在这里统一处理：要看到同集全部候选才能判断哪个组只发繁体。
    # 无条件跳过繁体会让 ANi（台湾组，只发 CHT）的番永久漏下。
    if prefer_simplified:
        items = prefer_simplified_within(items)

    for item in items:
        if root_missing:
            summary["skipped"] += 1
            note(item, "failed", "番剧根目录不存在", reason="root_missing")
            continue
        title = item["title"]
        episode = extract_episode(title)
        # 已知番剧编号优先：上一轮用官方番名建好的目录，这一轮直接查表，
        # 不再依赖标题匹配（字幕组每集写法可能都不一样）。
        known_folder_by_id = ""
        bangumi_id = ""
        if use_ledger and item.get("link"):
            cached = fetch_bangumi_info(item["link"])
            bangumi_id = cached.get("bangumi_id", "")
            if bangumi_id:
                known_folder_by_id = (state.get("bangumi_folders") or {}).get(bangumi_id, "")

        if known_folder_by_id and (root / known_folder_by_id).is_dir():
            target_name, score = known_folder_by_id, 1.0
            status = "matched"
            matched_name = known_folder_by_id
            log(f"BANGUMI ID HIT {bangumi_id} -> {known_folder_by_id!r}", verbose=True)
        else:
            status, matched_name, match_score = classify_match(
                title,
                folders,
                aliases,
                threshold=float(config.get("match_threshold", 0.62)),
                margin=float(config.get("match_margin", 0.08)),
            )

        # 简繁优选不在这里做（需要看到同集全部候选才能判断），
        # 已在进入循环前统一处理，见 prefer_simplified_within。

        if status == "ambiguous":
            summary["errors"] += 1
            log(
                f"AMBIGUOUS {title!r}: closest candidates tie near {matched_name!r} "
                f"({match_score:.2f}); refusing to guess, skipping",
                verbose=True,
            )
            if not dry_run:
                notify(f"番剧目录匹配歧义，未下载：{title}")
            note(item, "ambiguous", f"候选目录接近：{matched_name}", reason="match_ambiguous")
            continue
        if status == "new":
            # 季度初期刚订阅的新番，标题里的番名常与用户已有文件夹对不上。
            # 先尝试用 Mikan 条目页的官方番名（更接近人认得的名字），
            # 用它匹配已有目录；匹配不到就用官方名建新目录。
            # 取不到官方名就退回从标题解析——绝不因为拿不到而阻断下载。
            official = fetch_bangumi_info(item["link"]) if item.get("link") else {}
            official_name = official.get("name", "")
            official_folder = ""

            if official_name and not dry_run:
                official_status, official_folder, _ = classify_match(
                    official_name, folders, aliases,
                    threshold=float(config.get("match_threshold", 0.62)),
                    margin=float(config.get("match_margin", 0.08)),
                )
                if official_status == "matched":
                    log(
                        f"OFFICIAL MATCH {official_name!r} -> {official_folder!r} "
                        f"(title-based match had failed)",
                        verbose=True,
                    )
                    target_name, score = official_folder, 1.0
                else:
                    # 用官方番名建目录，并记住这个番剧编号 →
                    # 下次同一部番更新时直接查表，不再依赖标题。
                    target_name = new_folder_name(official_name)
                    score = 0.0
                    if official.get("bangumi_id"):
                        state.setdefault("bangumi_folders", {})[official["bangumi_id"]] = target_name
                    if target_name not in folders:
                        folders.append(target_name)
                    log(
                        f"OFFICIAL NEW FOLDER {official_name!r} -> {target_name!r} "
                        f"(bangumi_id={official.get('bangumi_id', '-')})",
                        verbose=True,
                    )
            else:
                known = state.get("series_folders", {}).get(normalize_text(series_title(title)))
                # 护栏的本意是「目录被改名/移动时别把库裂成两半」。
                # 但如果原目录本身已经不存在了（被删掉或整季移走），
                # 继续拦着就变成永久停更——真实事故：某番触发 557 次同样的警告。
                known_exists = bool(known) and (root / known).is_dir()
                if known and known_exists and not dry_run:
                    summary["errors"] += 1
                    log(
                        f"GUARD {title!r}: series previously downloaded to {known!r}, "
                        f"which still exists but no longer matches; refusing to auto-create a new folder",
                        verbose=True,
                    )
                    notify(f"番剧目录可能被改名或移动（原：{known}），本轮未下载：{series_title(title)}")
                    note(item, "guard", f"原目录：{known}", reason="guard")
                    continue
                if known and not known_exists:
                    log(
                        f"GUARD released: previous folder {known!r} no longer exists; "
                        f"recreating for {series_title(title)!r}",
                        verbose=True,
                    )
                target_name, score = new_folder_name(title), 0.0
        else:
            target_name, score = matched_name, match_score
        target = root / target_name
        # ── 指纹判重（use_ledger 开启时优先） ────────────────────
        # 为什么指纹优先：RSS 链接里的 40 位就是种子指纹，字幕组改番名
        # 改繁体都不影响。用集数匹配文件名一定会遇到「RSS 说第 57 集、
        # 文件是 S03E09」这种编号体系不同的情况，导致永久漏下。
        if use_ledger:
            item_infohash = item_hash(item)
            if item_infohash:
                entry = ledger_mod.lookup(book, item_infohash)
                if entry:
                    still_there = ledger_mod.downloaded_file(entry, root)
                    if still_there:
                        summary["skipped"] += 1
                        log(f"SKIP ledger hit: {title!r} -> {still_there}", verbose=verbose)
                        note(item, "downloaded", str(still_there), reason="ledger_hit")
                        continue
                    # 记录在但文件没了：删记录，继续往下走 → 重新下载（自愈）
                    del book["downloads"][item_infohash]
                    ledger_dirty = True
                    log(f"LEDGER file missing, will redownload: {title!r}", verbose=True)

        existing = episode_file(target, episode) if target.exists() else None
        # 先做零成本去重（本地文件 / 状态文件），稳态下不再对 Mikan 重复抓取
        if existing:
            summary["skipped"] += 1
            log(f"SKIP existing file: {title!r} -> {existing}", verbose=verbose)
            note(item, "downloaded", str(existing), reason="file_exists")
            if not dry_run:
                mark_seen(state, item, "existing-file")
                state.setdefault("series_folders", {})[normalize_text(series_title(title))] = target_name
                state.get("download_attempts", {}).pop(item_keys(item)[-1], None)
                if use_ledger:
                    # 手工放进来的文件也登记，这样下次能用指纹判断
                    existing_hash = item_hash(item)
                    if existing_hash:
                        ledger_mod.record_download(
                            book,
                            infohash=existing_hash,
                            series=series_title(title),
                            folder=target_name,
                            filename=existing.name,
                            episode=episode,
                            title=title,
                        )
                        ledger_dirty = True
            continue
        # 正在下载的集不要重复创建任务（.part 文件存在即视为进行中）
        if target.exists():
            expected_name = ""
            if use_ledger:
                entry_now = ledger_mod.lookup(book, item_hash(item) or "")
                expected_name = (entry_now or {}).get("filename", "")
            if expected_name and episode_downloading(target, expected_name):
                summary["skipped"] += 1
                log(f"SKIP downloading (.part exists): {title!r}", verbose=verbose)
                note(item, "downloading", "正在下载中", reason="partial_exists")
                continue

        if is_seen(state, item):
            summary["skipped"] += 1
            log(f"SKIP local state: {title!r} -> {target_name!r}", verbose=verbose)
            note(item, "seen", "已标记处理过（若实际未下载请点立即下载）", reason="state_seen")
            continue

        try:
            source, source_kind, infohash = resolve_item_source(item)
        except Exception as exc:
            summary["errors"] += 1
            log(f"ERROR {title}: {exc}", verbose=True)
            notify(f"番剧源解析失败：{title}")
            note(item, "failed", f"源解析失败：{exc}", reason="source_error")
            continue

        log(
            f"ITEM {title!r} -> {target_name!r} episode={episode} "
            f"match={score:.2f} source={source_kind} btih={infohash or '-'}",
            verbose=verbose,
        )

        if infohash and infohash in gopeed_hashes:
            summary["skipped"] += 1
            log("SKIP Gopeed task hash", verbose=verbose)
            note(item, "seen", "Gopeed 已有同哈希任务", reason="task_hash")
            if not dry_run:
                mark_seen(state, item, "gopeed-task")
            continue

        if dry_run:
            summary["would_create"] += 1
            log(f"DRY-RUN would create task in {target}", verbose=True)
            note(item, "pending", "dry-run 不创建任务", target, reason="dry_run")
            continue

        if not api_available:
            summary["errors"] += 1
            log(f"ERROR cannot create task; Gopeed API is unavailable: {title}", verbose=True)
            notify(f"Gopeed API 不可用，未下载：{title}")
            note(item, "failed", "Gopeed API 不可用", target, reason="gopeed_down")
            continue

        try:
            created_task_id = create_task_for(
                item, target, episode, client, state, state_path, pending_path, source=source)
            summary["created"] += 1
            log(f"CREATED Gopeed task for {title!r} -> {target}", verbose=True)
            note(item, "downloading", "已创建任务", target, reason="created")
            if use_ledger and infohash:
                # 任务一创建就登记指纹，避免同轮或下轮再次判断时重复创建。
                # filename 先留空：真正落盘名要等下载完成才知道，
                # 完成时由 check_pending_downloads 补上。
                ledger_mod.record_download(
                    book,
                    infohash=infohash,
                    series=series_title(title),
                    folder=target_name,
                    filename="",
                    episode=episode,
                    title=title,
                    task_id=str(created_task_id),
                    needs_review=episode is None,
                )
                ledger_mod.set_series_folder(book, series_title(title), target_name)
                ledger_dirty = True
        except Exception as exc:
            summary["errors"] += 1
            log(f"ERROR Gopeed task creation failed for {title!r}: {exc}", verbose=True)
            notify(f"Gopeed 任务创建失败：{title}")
            note(item, "failed", f"创建失败：{exc}", target, reason="create_error")

    # 记录本轮每条条目的去向，供面板展示（固定路径，无请求可控输入）
    try:
        scan_file = Path(os.path.expanduser(
            config.get("scan_path", str(Path(__file__).with_name("last_scan.json")))))
        atomic_write_text(scan_file, json.dumps(
            {"time": time.time(), "items": outcomes}, ensure_ascii=False, indent=2))
    except Exception as exc:
        log(f"ERROR writing scan results: {exc}", verbose=True)

    if on_scanned is not None:
        try:
            on_scanned(summary)
        except Exception:
            pass

    if not dry_run:
        if api_available:
            try:
                # 先处理上一轮遗留，再盯梢本轮新任务直到完成（或超时）
                check_pending_downloads(
                    client,
                    pending_path,
                    record_path,
                    state,
                    max_attempts=max(1, int(config.get("max_task_attempts", 3))),
                    verbose=verbose,
                    backup_path=backup_path,
                    ledger_hook=make_ledger_hook(book, root) if use_ledger else None,
                )
                wait_for_records(
                    client,
                    pending_path,
                    record_path,
                    state,
                    backup_path,
                    max_wait=max(0, int(config.get("record_wait_seconds", 900))),
                    max_attempts=max(1, int(config.get("max_task_attempts", 3))),
                    verbose=verbose,
                    state_path=state_path,
                    ledger_hook=make_ledger_hook(book, root) if use_ledger else None,
                )
            except Exception as exc:
                log(f"ERROR pending check failed (will retry next cycle): {exc}", verbose=True)
                notify(f"下载记录更新失败（下轮自动重试）：{exc}")
        # check_pending 会改 state（失败重试/放弃），必须在它之后再持久化
        save_state(state_path, state)
    if use_ledger and ledger_dirty:
        try:
            ledger_mod.save_ledger(ledger_path, book)
        except Exception as exc:
            log(f"ERROR ledger save failed: {exc}", verbose=True)
            notify(f"下载账本写入失败（不影响下载）：{exc}")
    flush_notifications()
    log(f"SUMMARY {json.dumps(summary, ensure_ascii=False)}", verbose=True)
    if rss_error:
        return 1
    return 1 if summary["errors"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Download new Mikan RSS items with Gopeed")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.json"))
    parser.add_argument("--once", action="store_true", help="run one polling cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="report actions without creating tasks or changing state")
    parser.add_argument("--verbose", action="store_true", help="show per-item matching and dedupe details")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))

    if args.once:
        return run_once(config, dry_run=args.dry_run, verbose=args.verbose)

    interval = max(60, int(config.get("poll_interval_seconds", 600)))
    try:
        while True:
            run_once(config, dry_run=args.dry_run, verbose=args.verbose)
            time.sleep(interval)
    except KeyboardInterrupt:
        log("stopped by user", verbose=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
