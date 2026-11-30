#!/usr/bin/env python3
"""一次性迁移：把历史记录变成指纹账本。

数据来源（都是本机已有的真实数据，不需要联网）：
  1. record-backup.md —— 34 条「番名 + 集数 + 真实文件名」的完整记录
  2. Gopeed 任务列表 —— 130 个任务，每个都能提取指纹和真实文件名

为什么要迁移：账本空着的话，所有历史文件都会被当成"没下过"，
第一轮就会把整个番剧库重下一遍。迁移让历史文件立刻被识别。

用法：
    python3 migrate_ledger.py            # 预演，只报告不写文件
    python3 migrate_ledger.py --write    # 真的写账本
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import ledger


def parse_record_md(text: str) -> list[dict[str, str]]:
    """解析记录文档里「番名 第 N 集 / RSS 标题 / 文件名」三件套。

    格式固定由服务进程生成，见 mikan_gopeed.record_done_entry。
    手工编辑过的条目解析不出来就跳过，不影响其他条目。
    """
    pattern = re.compile(
        r"## (?P<when>\S+ \S+)\n"
        r"- \*\*(?P<series>.+?) 第 (?P<episode>\d+) 集\*\*\n"
        r"(?:  - RSS 标题：(?P<title>.+?)\n)?"
        r"  - 文件：`(?P<filename>.+?)`",
        re.MULTILINE,
    )
    rows: list[dict[str, str]] = []
    for match in pattern.finditer(text):
        rows.append(match.groupdict())
    return rows


def gopeed_tasks(config: dict) -> list[dict]:
    """从 Gopeed 拿任务列表。失败就返回空列表，不阻断迁移。"""
    try:
        import mikan_gopeed as service
    except Exception as exc:
        print(f"  ⚠ 无法导入 mikan_gopeed，跳过 Gopeed 数据：{exc}")
        return []
    api = config.get("gopeed_api") or {}
    client = service.GopeedClient(
        api.get("base_url", "http://127.0.0.1:9999"),
        api.get("token", ""),
        api.get("unix_socket", ""),
        start_app=False,
    )
    try:
        tasks = client.call("GET", "/api/v1/tasks")
    except Exception as exc:
        print(f"  ⚠ 读取 Gopeed 任务失败，跳过：{exc}")
        return []
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks", [])
    return [task for task in tasks if isinstance(task, dict)]


def main() -> int:
    parser = argparse.ArgumentParser(description="建立指纹账本（迁移历史数据）")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.json"))
    parser.add_argument("--write", action="store_true", help="真的写账本文件")
    parser.add_argument("--ledger", type=Path, default=None, help="账本路径")
    args = parser.parse_args()

    base = Path(__file__).parent
    config = json.loads(args.config.read_text(encoding="utf-8"))
    ledger_path = args.ledger or Path(
        __import__("os").path.expanduser(str(config.get("ledger_path", base / "ledger.json")))
    )
    root = Path(__import__("os").path.expanduser(str(config.get("anime_root", "."))))

    book = ledger.load_ledger(ledger_path)
    before = len(book["downloads"])
    print(f"账本现有记录：{before} 条 → {ledger_path}")

    # 1) 从记录文档建立「集数 → 文件名」的对应关系
    backup = Path(__import__("os").path.expanduser(
        str(config.get("record_backup_path", base / "record-backup.md"))))
    recorded: dict[tuple[str, int], dict[str, str]] = {}
    if backup.is_file():
        try:
            for row in parse_record_md(backup.read_text(encoding="utf-8")):
                recorded[(ledger.normalize_name(row["series"]), int(row["episode"]))] = row
            print(f"从记录文档解析：{len(recorded)} 条（番名+集数+文件名）")
        except Exception as exc:
            print(f"  ⚠ 记录文档解析失败：{exc}")
    else:
        print(f"  ⚠ 记录文档不存在：{backup}")

    # 2) 从 Gopeed 任务提取指纹与真实文件名
    tasks = gopeed_tasks(config)
    print(f"从 Gopeed 读取：{len(tasks)} 个任务")

    added = 0
    skipped_no_hash = 0
    for task in tasks:
        name = str(task.get("name") or "")
        meta = task.get("meta") or {}
        url = ((meta.get("req") or {}).get("url") or "")
        infohash = ledger.infohash_from_magnet(url)
        if not infohash:
            # 任务名不是磁力来源（比如直接给 .torrent 文件），无指纹可记
            skipped_no_hash += 1
            continue
        folder = (meta.get("opts") or {}).get("path") or ""
        folder_name = Path(folder).name if folder else ""

        # 尝试把文件名对到记录文档里的某条（从而拿到集数和番名）
        episode = ledger.parse_episode(name)
        series = folder_name
        matched_row = None
        for (norm_series, ep), row in recorded.items():
            if row["filename"] == name:
                matched_row = row
                series = row["series"]
                episode = int(row["episode"])
                break

        ledger.record_download(
            book,
            infohash=infohash,
            series=series,
            folder=folder or folder_name,
            filename=name,
            episode=episode,
            title=(matched_row or {}).get("title", ""),
            task_id=str(task.get("id") or ""),
            needs_review=matched_row is None,
        )
        if folder_name:
            ledger.set_series_folder(book, series or folder_name, folder_name)
        added += 1

    # 3) 记录文档里还剩没被 Gopeed 覆盖的条目：补进去（无指纹，仅作目录映射）
    covered_files = {entry["filename"] for entry in book["downloads"].values()}
    for (_, _ep), row in recorded.items():
        if row["filename"] in covered_files:
            continue
        ledger.set_series_folder(book, row["series"], row["series"])

    print()
    print(f"新增/更新：{added} 条   无指纹跳过：{skipped_no_hash} 条")
    print(f"账本最终：{len(book['downloads'])} 条下载记录，{len(book['series'])} 个番剧")
    print(f"其中待确认（needs_review）：{sum(1 for e in book['downloads'].values() if e.get('needs_review'))} 条")

    # 迁移阶段【不做清理】：文件不存在的多半是已完结/已移出的旧番，
    # 但它们的记录证明"这个指纹下过"，删掉会导致旧番被重新下载。
    # 运行时的 prune_missing 只在明确需要自愈时调用。
    missing = [h for h, e in book["downloads"].items()
               if e.get("filename") and ledger.downloaded_file(e, root) is None]
    if missing:
        print(f"文件已不存在：{len(missing)} 条（多为已完结/已移出的旧番，保留记录）")

    if args.write:
        ledger.save_ledger(ledger_path, book)
        print(f"\n✅ 已写入 {ledger_path}")
    else:
        print("\n（预演模式，未写文件。加 --write 真的写入）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
