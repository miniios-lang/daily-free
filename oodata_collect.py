#!/usr/bin/env python3
"""oodata 每日限免自动采集：抓 https://apps.oodata.net/rss.xml 当天新帖，
提取官方 App Store / 兑换 / Epic / Steam 游戏 / Google Play 链接合并进 data.json 当天批次。

跳过规则:
  - 吐槽帖: 没有官方应用/兑换链接 (只有开发者页、纯文字吐槽等)
  - 汇总帖: 标题含汇总/合集/清单/回顾等, 或一篇含 4 个以上不同应用
  - 推广链接: 只认 apps.apple.com 应用/兑换、Epic/Steam 游戏与 play.google.com 官方链接, kee.so/t.me/promies.net
    等第三方跳转与推广域名一律不采
  - 兑换链接: 核实应用本体价格 (iTunes Lookup 国区/美区), 价格不是 0 的跳过不收
类型判定: 标题 #内购限免/#IAP -> 内购限免; #本体限免/#LTF -> 本体限免;
  带兑换链接 -> 兑换链接 (同时标内购的按内购限免收, 领取链接用兑换链接)。
去重: 与当天批次已有条目按 claimUrl 和应用 ID 去重; 无新增不改文件。

用法: python3 oodata_collect.py [--dry-run] [--date YYYY-MM-DD]
"""
import datetime, html, json, re, sys
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import collect as C

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
RSS = "https://apps.oodata.net/rss.xml"
NS = {"c": "http://purl.org/rss/1.0/modules/content/"}
SUMMARY_WORDS = ("汇总", "合集", "清单", "回顾", "往日", "昨日限免", "今日限免汇总", "限免汇总")

APP_RE = re.compile(r"^https://apps\.apple\.com/(?:[a-z]{2}/)?app/(?:[^/]+/)?id(\d+)")
REDEEM_RE = re.compile(r"^https://apps\.apple\.com/redeem/?\?id=(\d+)&code=([A-Za-z0-9]+)")
EPIC_RE = re.compile(r"^https://store\.epicgames\.com/(?:[a-z]{2}-[A-Z]{2}/)?p/([a-z0-9][a-z0-9-]*)")
STEAM_RE = re.compile(r"^https://store\.steampowered\.com/app/(\d+)")
PLAY_RE = re.compile(r"^https://play\.google\.com/store/apps/details\?id=([A-Za-z0-9._]+)")


def fetch_posts():
    raw = C.fetch(RSS)
    root = ET.fromstring(raw.encode("utf-8"))
    posts = []
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone(TZ)
        body = it.findtext("c:encoded", namespaces=NS) or it.findtext("description") or ""
        links = [html.unescape(u) for u in re.findall(r'href="([^"]+)"', html.unescape(body))]
        posts.append(dict(title=title, link=link, pub=pub, links=links,
                          hints=extract_hints(body)))
    return posts


def extract_hints(body):
    """从帖子正文提取每个链接前的中文说明: {url: 中文说明}
    正文格式: 应用名 中文说明 #标签 链接 应用名2 中文说明2 链接2 ..."""
    text = re.sub(r"<[^>]+>", " ", html.unescape(body or ""))
    text = re.sub(r"\s+", " ", text)
    hints = {}
    parts = re.split(r"(https?://\S+)", text)
    for i in range(1, len(parts), 2):
        url = parts[i].rstrip("）)。,，")
        seg = parts[i - 1] if i >= 1 else ""
        seg = seg.split("oO Links")[0]
        seg = re.sub(r"#[A-Za-z\u4e00-\u9fff]+", " ", seg)
        seg = re.sub(r"\[[^\]]*\]", " ", seg)
        seg = seg.replace("Redeem 限量兑换", " ").replace("Auto-Unlock 自动解锁", " ")
        seg = seg.split("...")[-1]  # 去掉站点标题前缀「限免应用 & ...」
        m = re.search(r"[\u4e00-\u9fff].*$", seg)
        if m:
            hint = re.sub(r"\s+", " ", m.group(0)).strip(" -·：:")
            if hint:
                hints[url] = hint
                # 同一应用的兑换/应用链接互通说明
                aid = re.search(r"(?:/id|id=)(\d{6,})", url)
                if aid:
                    hints.setdefault("id:" + aid.group(1), hint)
    return hints


def classify(post):
    """返回 (条目链接列表[(url,类型)], 跳过原因或None)"""
    apps, redeems, games, plays = {}, {}, {}, {}
    for u in post["links"]:
        m = EPIC_RE.match(u)
        if m:
            games["epic:" + m.group(1)] = f"https://store.epicgames.com/p/{m.group(1)}"
            continue
        m = STEAM_RE.match(u)
        if m:
            games["steam:" + m.group(1)] = f"https://store.steampowered.com/app/{m.group(1)}"
            continue
        m = PLAY_RE.match(u)
        if m:
            plays[m.group(1)] = f"https://play.google.com/store/apps/details?id={m.group(1)}"
            continue
        m = REDEEM_RE.match(u)
        if m:
            redeems[m.group(1)] = f"https://apps.apple.com/redeem?id={m.group(1)}&code={m.group(2)}"
            continue
        m = APP_RE.match(u)
        if m:
            apps[m.group(1)] = f"https://apps.apple.com/app/id{m.group(1)}"
    ids = list(dict.fromkeys(list(apps) + list(redeems)))
    if not ids and not games and not plays:
        return [], "无官方应用/兑换链接（吐槽或推广帖）"
    if any(w in post["title"] for w in SUMMARY_WORDS) or len(ids) + len(games) + len(plays) >= 4:
        return [], "汇总帖"
    if "内购限免" in post["title"] or "#IAP" in post["title"]:
        typ = "内购限免"
    elif "本体限免" in post["title"] or "#LTF" in post["title"]:
        typ = "本体限免"
    else:
        typ = None
    out = []
    for app_id in ids:
        if app_id in redeems:
            out.append((redeems[app_id], typ or "兑换链接", "ios"))
        else:
            out.append((apps[app_id], typ or "内购限免", "ios"))
    for url in games.values():
        out.append((url, "本体限免", "game"))
    for url in plays.values():
        out.append((url, typ or "本体限免", "android"))
    return out, None


# 用户确认兑换价格非 0、本体价核实不到的条目, 不再收录
SKIP_APP_IDS = {"6759488698"}  # AI Rizz & Dating Coach: Z


def redeem_price(app_id):
    """兑换链接应用本体价: 返回 (最高价, 显示价); 查不到返回 (None, "")"""
    best, label = None, ""
    for country in ("cn", "us"):
        r = C.lookup_one(app_id, country)
        if r:
            price = r.get("price") or 0
            if best is None or price > best:
                best, label = price, r.get("formattedPrice", "")
    return best, label


def app_id_of(url):
    m = re.search(r"(?:/id|id=)(\d{6,})", url or "")
    return m.group(1) if m else ""


def main():
    dry = "--dry-run" in sys.argv
    target = None
    if "--date" in sys.argv:
        target = sys.argv[sys.argv.index("--date") + 1]
    now = datetime.datetime.now(TZ)
    day_date = target or now.strftime("%Y-%m-%d")

    data_path = HERE / "data.json"
    data = json.loads(data_path.read_text(encoding="utf-8"))
    day = next((d for d in data.get("days", []) if d["date"] == day_date), None)
    existing_urls = {a.get("claimUrl") for a in (day or {}).get("apps", [])}
    existing_ids = {(app_id_of(a.get("claimUrl")) or a.get("claimUrl")) for a in (day or {}).get("apps", [])} - {""}

    posts = fetch_posts()
    todo, seen_ids = [], set()
    for p in posts:
        if p["pub"].strftime("%Y-%m-%d") != day_date:
            continue
        entries, skip = classify(p)
        if skip:
            print(f"跳过 [{skip}] {p['pub']:%H:%M} {p['title'][:60]}")
            continue
        for url, typ, board in entries:
            aid = app_id_of(url) or url
            if url in existing_urls or aid in existing_ids or aid in seen_ids:
                print(f"跳过 [已收录] {url}")
                continue
            seen_ids.add(aid)
            todo.append((url, typ, board, p))

    if not todo:
        # 轻量路径: 本轮只发了 1 次 RSS 请求, 无新帖直接退出, 不逐个核实
        print(f"{day_date} 无新增（仅 RSS 1 次请求），不改文件")
        return
    # 批量预查全部待采应用的国区/美区信息: 2 次请求代替逐个 2N 次
    ids = [app_id_of(u) for u, _, _, _ in todo if app_id_of(u)]
    if ids:
        C.lookup_many(ids, "cn"); C.lookup_many(ids, "us")
        print(f"批量 Lookup {len(ids)} 个应用（国区+美区共 2 次请求）")

    fresh = []
    for url, typ, board, p in todo:
        if "redeem" in url:
            aid = app_id_of(url)
            if aid in SKIP_APP_IDS:
                print(f"跳过 [兑换价格非0，用户确认不收] {url}")
                continue
            price, label = redeem_price(aid)
            if price:
                print(f"跳过 [兑换链接本体价格非0: {label}] {url}")
                continue
        hint = p.get("hints", {}).get(url) or p.get("hints", {}).get("id:" + app_id_of(url), "")
        if not hint and board == "android":
            pkg = url.rsplit("id=", 1)[-1]
            hint = next((v for k, v in p.get("hints", {}).items() if pkg in k), "")
        e = C.collect(url, board, typ if typ != "兑换链接" else None, desc_hint=hint)
        if "redeem" in url:  # 兑换链接统一来源 App Store，类型按帖子标注
            e["source"] = "App Store"
            e["type"] = typ
            e["deal"] = "内购限时免费" if typ == "内购限免" else "点链接直接兑换，先到先得"
        if not e.get("name") or e["name"].startswith("（抓取失败"):
            print(f"跳过 [核实不到应用信息] {url}")
            continue
        if board == "android":
            if e.get("price") != "免费":
                print(f"跳过 [Play 现价非0: {e.get('price')}] {url}")
                continue
            if "海外" not in e.get("description", ""):
                e["description"] = (e["description"] + " 需海外 Google Play 账号领取。").strip()
        fresh.append(e)
        print(f"新增 [{e['platform']}/{e['type']}] {e['name']} <- {url}")

    if dry:
        print(json.dumps(fresh, ensure_ascii=False, indent=2))
        print(f"dry-run：将新增 {len(fresh)} 条，未写文件")
        return
    if not fresh:
        print("无可新增条目，不改文件")
        return

    if day is None:
        day = {"date": day_date, "updatedAt": "", "apps": []}
        data.setdefault("days", []).append(day)
    day["apps"] = fresh + day["apps"]
    day["updatedAt"] = now.strftime("%Y-%m-%d %H:%M")
    data["days"].sort(key=lambda d: d["date"], reverse=True)
    latest = data["days"][0]
    data["date"], data["updatedAt"], data["apps"] = latest["date"], latest["updatedAt"], latest["apps"]
    data_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写入 data.json：{day_date} 新增 {len(fresh)} 条，共 {len(day['apps'])} 条")


if __name__ == "__main__":
    main()
