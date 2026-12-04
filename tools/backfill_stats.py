#!/usr/bin/env python3
"""
从 AstrBot 容器日志回填 find_mom 的统计数据（stats.json）。

用法：
    sudo docker logs -t astrbot 2>&1 | python3 backfill_stats.py > stats.json

数据源是插件自己打的命中日志：
    [find_mom] 抽中 group=100000001 sender=100000002 mom=大桥彩香（Poppin'Party/山吹沙绫）remain=2
    [find_mom] 彩蛋 group=100000001 sender=100000002 mom=Liyuu（Liella!/唐可可）remain=3
`group` 和 `sender` 都是真实值，所以归属准确，不需要靠昵称反查。

输出结构与插件运行时写入的 stats.json 完全一致：
    {"<QQ>": {"moms": {"<声优名>": {"band","egg","cnt","first","last"}}, "first_seen", "last_seen"}}
"""

import json
import re
import sys
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))

# 2026-10-29T04:45:47.073123456Z [12:45:47.073] ... [find_mom] 抽中 group=1 sender=2 mom=名（band/role）remain=x
LINE = re.compile(
    r"^(?P<ts>\S+Z)\s.*?\[find_mom\] (?P<kind>抽中|彩蛋) "
    r"group=(?P<gid>\d+) sender=(?P<qq>\d+) "
    r"mom=(?P<mom>.+?)（(?P<band>[^（）]*)/(?P<role>[^（）]*)）"
)


def to_beijing(ts: str) -> str:
    """docker logs -t 的 RFC3339 纳秒时间戳 → 北京时间 YYYY-MM-DD HH:MM。"""
    base = ts.rstrip("Z").split(".")[0]
    try:
        dt = datetime.strptime(base, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    return dt.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M")


def main() -> int:
    stats: dict[str, dict] = {}
    hits = 0
    for line in sys.stdin:
        m = LINE.search(line)
        if not m:
            continue
        hits += 1
        qq = m.group("qq")
        va = m.group("mom").strip()
        band = m.group("band").strip() or "未知"
        is_egg = m.group("kind") == "彩蛋" or va in ("Liyuu", "饭田光")
        when = to_beijing(m.group("ts")) or ""

        rec = stats.setdefault(qq, {"moms": {}, "first_seen": when, "last_seen": when})
        item = rec["moms"].get(va)
        if item:
            item["cnt"] += 1
            if when:
                item["last"] = when
        else:
            rec["moms"][va] = {
                "band": band,
                "egg": is_egg,
                "cnt": 1,
                "first": when,
                "last": when,
            }
        if when:
            if not rec.get("first_seen") or when < rec["first_seen"]:
                rec["first_seen"] = when
            if when > (rec.get("last_seen") or ""):
                rec["last_seen"] = when

    json.dump(stats, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    qq_n = len(stats)
    mom_n = sum(len(v["moms"]) for v in stats.values())
    print(
        f"[backfill] 命中日志 {hits} 条 → {qq_n} 人 / {mom_n} 个不同的妈妈",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
