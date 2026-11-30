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
__version__ = "1.4.0"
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


def configure_push(config: dict[str, Any]) -> None:
    """读取 push 配置：imessage_target 为空则不推送。"""
    global _push_enabled, _push_target
    push_cfg = config.get("push") or {}
    _push_enabled = bool(push_cfg.get("enabled", True))
    _push_target = str(push_cfg.get("imessage_target", "") or "").strip()


def push_imessage(message: str) -> bool:
    """通过 macOS Messages 给自己发 iMessage（iPhone 弹系统通知）。
    走 osascript 调本地 Messages.app，服务端不发起任何 URL 请求。"""
    if not _push_enabled or not _push_target:
        return False
    esc = lambda s: str(s).replace("\\", "\\\\").replace('"', '\\"')
    script = (
        'tell application "Messages" to send "'
        + esc(message)
        + '" to buddy "'
        + esc(_push_target)
        + '"'
    )
    try:
        subprocess.run(
            ["osascript", "-e", script],
            check=False, timeout=30,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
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


def resolve_item_source(item: dict[str, str]) -> tuple[str, str, str | None]:
    fallback_hash = item_hash(item)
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
            "reason": reason,
            "target": str(target) if target else "",
        })

    for item in items:
        if root_missing:
            summary["skipped"] += 1
            note(item, "failed", "番剧根目录不存在", reason="root_missing")
            continue
        title = item["title"]
        episode = extract_episode(title)
        status, matched_name, match_score = classify_match(
            title,
            folders,
            aliases,
            threshold=float(config.get("match_threshold", 0.62)),
            margin=float(config.get("match_margin", 0.08)),
        )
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
            known = state.get("series_folders", {}).get(normalize_text(series_title(title)))
            # 护栏的本意是「目录被改名/移动时别把库裂成两半」。
            # 但如果原目录本身已经不存在了（被删掉或整季移走），
            # 继续拦着就变成永久停更——真实事故：某番触发 557 次同样的警告。
            # 所以只有「原目录仍在、只是名字对不上」才拦；原目录不在就放行重建。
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
