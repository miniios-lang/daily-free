#!/usr/bin/env python3
"""越狱进展自动采集：独立板块数据 jb.json。

来源（白名单，一手优先）:
  - GitHub 工具仓库 releases.atom（Dopamine / palera1n / Nugget / Liter8 /
    TrollStore）：一手，分类「工具发布」
  - 媒体 RSS 关键词过滤（iDownloadBlog 全站 / MacRumors / 9to5Mac 搜索源）：
    媒体，分类按关键词判「漏洞进展 / 签名窗口」
  - ipsw.me API 签名状态（iPhone 11）：状态变化才生成「签名窗口」条目
不采: ONE Jailbreak（Cloudflare 拦截机房 IP）、X 账号（无稳定接口）、
Reddit（RSS 不可用）、任何非白名单的假越狱站。
去重: 按 url 与标题归一化；无新增不改文件。请求节流与退避复用 collect.fetch。

用法: python3 jb_collect.py [--dry-run]
"""
import datetime
import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

import collect as C

HERE = Path(__file__).parent
ATOM = {"a": "http://www.w3.org/2005/Atom"}

REPOS = [
    ("opa334/Dopamine", "Dopamine", "越狱工具更新"),
    ("palera1n/palera1n", "palera1n", "A8–A11 设备越狱工具更新"),
    ("leminlimez/Nugget", "Nugget", "开监督模式等系统定制工具更新"),
    ("Xplo8E/Liter8", "Liter8", "A13 tethered 工具更新"),
    ("opa334/TrollStore", "TrollStore", "永久签名安装工具更新"),
]
FEEDS = [
    ("iDownloadBlog", "https://www.idownloadblog.com/feed/"),
    ("MacRumors", "https://feeds.macrumors.com/MacRumors-All"),
    ("9to5Mac", "https://9to5mac.com/?s=jailbreak&feed=rss2"),
]
KEYWORDS = re.compile(
    r"jailbreak|dopamine|palera1n|trollstore|usbliter8|kernel exploit|"
    r"untethered|sileo|越狱", re.I)
SIGNING_WORDS = re.compile(r"signing|unsigned|stops signing|签名|停签", re.I)
SKIP_WORDS = re.compile(r"tweak|wallpaper|theme|icon pack", re.I)
SIGN_DEVICE = "iPhone12,1"  # iPhone 11
MAX_ITEMS = 200


def norm_title(t):
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (t or "").lower())


def strip_html(s, limit=140):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def from_github():
    out = []
    for repo, name, zh in REPOS:
        try:
            text = C.fetch(f"https://github.com/{repo}/releases.atom")
            root = ET.fromstring(text)
        except Exception as ex:
            print(f"[跳过] {repo} releases: {ex}", file=sys.stderr)
            continue
        for e in root.findall("a:entry", ATOM)[:5]:
            title = (e.findtext("a:title", namespaces=ATOM) or "").strip()
            updated = (e.findtext("a:updated", namespaces=ATOM) or "")[:10]
            link_el = e.find("a:link", ATOM)
            url = link_el.get("href") if link_el is not None else ""
            if not title or not url:
                continue
            cutoff = (datetime.date.today() - datetime.timedelta(days=180)).isoformat()
            if updated < cutoff:
                continue
            out.append({
                "date": updated, "cat": "工具发布", "cred": "一手",
                "title": f"{name} {title}" if name.lower() not in title.lower() else title,
                "summary": zh, "source": f"GitHub · {repo}", "url": url,
            })
    return out


def from_feeds():
    out = []
    for source, url in FEEDS:
        try:
            root = ET.fromstring(C.fetch(url))
        except Exception as ex:
            print(f"[跳过] {source} RSS: {ex}", file=sys.stderr)
            continue
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = item.findtext("description") or ""
            if not title or not link:
                continue
            if not KEYWORDS.search(title):
                continue
            if SKIP_WORDS.search(title):
                continue
            try:
                date = parsedate_to_datetime(
                    item.findtext("pubDate")).date().isoformat()
            except Exception:
                continue
            cutoff = (datetime.date.today() - datetime.timedelta(days=14)).isoformat()
            if date < cutoff:
                continue
            cat = "签名窗口" if SIGNING_WORDS.search(title) else "漏洞进展"
            out.append({
                "date": date, "cat": cat, "cred": "媒体", "title": title,
                "summary": strip_html(desc), "source": source, "url": link,
            })
    return out


def signing_state():
    """ipsw.me 查 iPhone 11 当前签名版本集合；失败返回 None。"""
    try:
        data = json.loads(C.fetch(
            f"https://api.ipsw.me/v4/device/{SIGN_DEVICE}?type=ipsw"))
    except Exception as ex:
        print(f"[跳过] ipsw.me 签名: {ex}", file=sys.stderr)
        return None
    signed = sorted({f["version"] for f in data.get("firmwares", [])
                     if f.get("signed")})
    return signed


def main():
    dry = "--dry-run" in sys.argv
    path = HERE / "jb.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data.get("items", [])
    seen_url = {i["url"] for i in items}
    seen_title = {norm_title(i["title"]) for i in items}
    today = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))).date().isoformat()

    new = []
    for cand in from_github() + from_feeds():
        if cand["url"] in seen_url or norm_title(cand["title"]) in seen_title:
            continue
        seen_url.add(cand["url"])
        seen_title.add(norm_title(cand["title"]))
        new.append(cand)

    signed = signing_state()
    if signed is not None:
        old = data.get("signing", {}).get(SIGN_DEVICE)
        if old is not None and old != signed:
            new.append({
                "date": today, "cat": "签名窗口", "cred": "一手",
                "title": f"iPhone 11 签名版本变化：{', '.join(signed) or '无'}",
                "summary": f"此前签名：{', '.join(old) or '无'}",
                "source": "ipsw.me", "url": f"https://ipsw.me/{SIGN_DEVICE}/",
            })
        data.setdefault("signing", {})[SIGN_DEVICE] = signed

    if not new and not dry:
        # 签名状态首次记录也要落盘
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        print("越狱进展：无新增")
        return
    for cand in new:
        print(f"[新增] {cand['date']} {cand['cat']} {cand['title']}")
    if dry:
        print(f"dry-run：共 {len(new)} 条新增，未写文件")
        return
    items = sorted(new + items, key=lambda i: i["date"], reverse=True)
    data["items"] = items[:MAX_ITEMS]
    data["updatedAt"] = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print(f"越狱进展：新增 {len(new)} 条，共 {len(data['items'])} 条")


if __name__ == "__main__":
    main()
