#!/usr/bin/env python3
"""每日限免数据层：统一读写 data.json 与按月归档。

- data.json 只保留最近 7 天（含最新一天），压缩输出，顶层不再重复存 apps。
- 更早的日期按月拆到 data-YYYY-MM.json，data.json 的 archives 字段索引。
- load_data() 合并主文件与全部归档，脚本内存里仍是完整 days（去重口径不变）。
- save_data() 重新拆分写回；归档文件内容没变就不重写。
页面首屏只拉 data.json，往期/搜索时按 archives 懒加载归档文件。
"""
import datetime
import json
import re
from pathlib import Path

HERE = Path(__file__).parent
RECENT_DAYS = 7
_ARCHIVE_RE = re.compile(r"^data-(\d{4}-\d{2})\.json$")


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def load_data():
    data = json.loads((HERE / "data.json").read_text(encoding="utf-8"))
    days = {}
    for path in sorted(HERE.glob("data-*.json")):
        if not _ARCHIVE_RE.match(path.name):
            continue
        try:
            arc = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for day in arc.get("days", []):
            days[day["date"]] = day
    for day in data.get("days", []):  # 主文件优先，覆盖归档同日
        days[day["date"]] = day
    if not days and data.get("apps"):
        days[data["date"]] = {"date": data["date"],
                              "updatedAt": data.get("updatedAt", ""),
                              "apps": data["apps"]}
    data["days"] = [days[d] for d in sorted(days, reverse=True)]
    data.pop("apps", None)
    return data


def save_data(data):
    data.pop("apps", None)
    days = sorted(data.get("days", []), key=lambda d: d["date"], reverse=True)
    data["days"] = days
    if days:
        latest = days[0]
        data["date"], data["updatedAt"] = latest["date"], latest.get("updatedAt", "")
        cutoff = (datetime.date.fromisoformat(latest["date"])
                  - datetime.timedelta(days=RECENT_DAYS - 1)).isoformat()
    else:
        cutoff = "9999-12-31"
    recent = [d for d in days if d["date"] >= cutoff]
    older = [d for d in days if d["date"] < cutoff]
    by_month = {}
    for day in older:
        by_month.setdefault(day["date"][:7], []).append(day)
    archives = []
    for month in sorted(by_month, reverse=True):
        fname = f"data-{month}.json"
        payload = _dump({"month": month, "days": by_month[month]})
        path = HERE / fname
        if not path.exists() or path.read_text(encoding="utf-8") != payload:
            path.write_text(payload, encoding="utf-8")
        archives.append({"month": month, "file": fname,
                         "dates": [d["date"] for d in by_month[month]]})
    out = dict(data)
    out["days"] = recent
    out["archives"] = archives
    (HERE / "data.json").write_text(_dump(out), encoding="utf-8")
    return out
