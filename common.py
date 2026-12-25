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
    for day in data.get("days", []):
        for app in day.get("apps", []):
            for key in [k for k in app if k.startswith("_")]:
                app.pop(key, None)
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

# ---------- 去重：近 7 天（含今日）不重复收 ----------
DEDUP_WINDOW_DAYS = 7


def _norm_url(u):
    u = (u or "").strip()
    u = re.sub(r"^https?://", "", u, flags=re.I)
    u = u.split("#")[0].rstrip("/").lower()
    return u


def redeem_code_of(url, app=None):
    """兑换码标识：App Store redeem 的 code 参数 / 条目 redeemCode /
    promies promotion UUID / AppHunt slug。没有返回空串。"""
    u = url or ""
    m = re.search(r"[?&]code=([^&#]+)", u)
    if m:
        return m.group(1)
    m = re.search(r"promies\.net/promotion/([0-9a-fA-F-]{36})", u)
    if m:
        return "promies:" + m.group(1).lower()
    m = re.search(r"apphunt\.app/app/([^/?#]+)", u)
    if m:
        return "apphunt:" + m.group(1).lower()
    if app and app.get("redeemCode"):
        return str(app["redeemCode"])
    return ""


def dedup_keys(url, app=None):
    """条目的稳定去重键集合。提取不到专用键时用规范化链接兜底，
    绝不返回空键（空键进已见集合会误杀后续全部条目）。"""
    u = url or (app or {}).get("claimUrl") or ""
    keys = set()
    m = re.search(r"(?:/id|id=)(\d{6,})", u)
    aid = m.group(1) if m else str((app or {}).get("appId") or "")
    if aid:
        keys.add("app:" + aid)
    m = re.search(r"testflight\.apple\.com/join/([A-Za-z0-9]+)", u)
    if m:
        keys.add("tf:" + m.group(1))
    m = re.match(r"https?://github\.com/([^/]+/[^/#?]+)", u)
    if m:
        keys.add("gh:" + m.group(1).removesuffix(".git").lower())
    m = re.search(r"store\.steampowered\.com/app/(\d+)", u)
    if m:
        keys.add("steam:" + m.group(1))
    m = re.search(r"store\.epicgames\.com/(?:[a-z]{2}(?:-[A-Z]{2})?/)?(?:p|product|bundles)/([^/?#]+)", u)
    if m:
        keys.add("epic:" + m.group(1).lower())
    m = re.search(r"play\.google\.com/store/apps/details\?id=([A-Za-z0-9._]+)", u)
    if m:
        keys.add("play:" + m.group(1))
    code = redeem_code_of(u, app)
    if code.startswith(("promies:", "apphunt:")):
        keys.add(code)
    if not keys and u:
        keys.add("web:" + _norm_url(u.split("?")[0]))
    return keys


def in_dedup_window(day_date, ref_date, window=DEDUP_WINDOW_DAYS):
    """day_date 是否落在 ref_date 的近 window 天（含 ref 当天）内。"""
    try:
        d = datetime.date.fromisoformat(str(day_date)[:10])
        r = datetime.date.fromisoformat(str(ref_date)[:10])
    except ValueError:
        return False
    return 0 <= (r - d).days < window


def find_recent_dup(data, url, ref_date, app=None, window=DEDUP_WINDOW_DAYS):
    """近 window 天（含 ref 当天）内是否已收录同一条目。
    命中返回 (日期, 已有条目)，未命中返回 None。
    例外：往期条目与新条目都是兑换链接且兑换码不同（新码）时不算重复；
    同日重复不例外（promies/AppHunt 原地升级在各自脚本里先行处理）。"""
    keys = dedup_keys(url, app)
    if not keys:
        return None
    new_code = redeem_code_of(url, app)
    for day in data.get("days", []):
        if not in_dedup_window(day.get("date"), ref_date, window):
            continue
        for a in day.get("apps", []):
            if not (keys & dedup_keys(a.get("claimUrl"), a)):
                continue
            if new_code and str(day.get("date"))[:10] < str(ref_date)[:10] \
                    and new_code != redeem_code_of(a.get("claimUrl"), a):
                continue  # 新兑换码，允许重新收
            return day.get("date"), a
    return None

