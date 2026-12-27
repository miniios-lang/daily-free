#!/usr/bin/env python3
"""新增采集渠道：GamerPower 游戏 / r/AppHookup Telegram 镜像 / LootScraper 备份。

用法: python3 channels_collect.py [gamerpower|apphookup|lootscraper|premiumdrops|appinn|geekshare|all] [--dry-run]

规则（与现有渠道一致）:
  - 只认官方直链并核实免费状态；loot/beta/demo/限量码/评论领取/推广跳转一律跳过。
  - 兑换链接核实本体价，非 0 跳过；内购限免须在内购清单里核实到 0 元项。
  - 中文名/简介/内购走 ?l=zh-Hans-CN 页面（collect.from_appstore）；近7天去重；单源单轮上限 5 条。
  - 防限流走 collect.fetch（间隔 1-3 秒随机、429 退避不硬重试）。
AppAgg（噪声大、筛选在账号体系）与 r/eFreebies（定位弱相关）低优先级，本脚本不实施。
"""
import datetime, html, json, re, sys
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, build_opener, HTTPRedirectHandler
from zoneinfo import ZoneInfo

import collect as C
import common

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
LIMIT = 5
GP_API = "https://www.gamerpower.com/api/giveaways?type=game"
TG_URL = "https://t.me/s/r_apphookup"
LOOT_FEEDS = ["https://feed.eikowagenknecht.com/lootscraper_apple_game.xml",
              "https://feed.eikowagenknecht.com/lootscraper_google_game.xml"]


def load_data():
    return common.load_data()


def seen_keys(data, now=None):
    """近 7 天（含今日）去重键: claimUrl 归一化 + App ID + 游戏名小写。"""
    ref = (now or datetime.datetime.now(TZ)).strftime("%Y-%m-%d")
    urls, ids, names = set(), set(), set()
    for day in data.get("days", []):
        if not common.in_dedup_window(day.get("date"), ref):
            continue
        for a in day.get("apps", []):
            u = (a.get("claimUrl") or "").split("?")[0].rstrip("/").lower()
            if u:
                urls.add(u)
            m = re.search(r"(?:/id|id=)(\d{6,})", a.get("claimUrl") or "")
            if m:
                ids.add(m.group(1))
            if a.get("appId"):
                ids.add(str(a["appId"]))
            if a.get("platform") == "game" and a.get("name"):
                names.add(a["name"].strip().lower())
    return urls, ids, names


def save(data, fresh, now):
    day_date = now.strftime("%Y-%m-%d")
    day = next((d for d in data.get("days", []) if d["date"] == day_date), None)
    if day is None:
        day = {"date": day_date, "updatedAt": "", "apps": []}
        data.setdefault("days", []).append(day)
    day["apps"] = fresh + day["apps"]
    day["updatedAt"] = now.strftime("%Y-%m-%d %H:%M")
    data["days"].sort(key=lambda d: d["date"], reverse=True)
    latest = data["days"][0]
    common.save_data(data)
    print(f"已写入 data.json：{day_date} 新增 {len(fresh)} 条，共 {len(day['apps'])} 条")


class _NoRedir(HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def resolve(url):
    """解析跳转拿官方直链（不跟随，只读 Location），失败返回空。"""
    C._pace()
    try:
        r = build_opener(_NoRedir).open(Request(url, headers=C.UA), timeout=20)
        return r.headers.get("Location") or url
    except Exception as ex:
        loc = ex.headers.get("Location") if getattr(ex, "headers", None) else None
        return loc or ""


# ---------- 1. GamerPower 游戏 ----------
GP_PLATFORMS = (("Epic Games Store", "Epic"), ("Steam", "Steam"),
                ("GOG", "GOG"), ("Itch.io", "itch.io"), ("itchio", "itch.io"))
GP_HOSTS = ("store.epicgames.com", "store.steampowered.com", "gog.com", "itch.io")
GP_SKIP = re.compile(r"\b(loot|beta|demo|key giveaway|keys|dlc pack|skin|in-game)\b", re.I)


def gamerpower(data, now):
    urls, ids, names = seen_keys(data, now)
    try:
        items = C.fetch_json(GP_API)
    except Exception as ex:
        print(f"[告警] GamerPower API 失败: {ex}，本轮退出")
        return []
    print(f"GamerPower 返回 {len(items)} 个 game giveaway")
    fresh = []
    for x in items:
        if len(fresh) >= LIMIT:
            break
        title = re.sub(r"\s*\([^)]*\)\s*Giveaway\s*$", "", x.get("title", "")).strip()
        plats = x.get("platforms") or ""
        source = next((s for k, s in GP_PLATFORMS if k.lower() in plats.lower()), "")
        if not source:
            print(f"跳过 [平台不在 Epic/Steam/GOG/itch: {plats}] {title}"); continue
        if x.get("status") != "Active" or GP_SKIP.search(x.get("title", "")):
            print(f"跳过 [非Active/loot/beta/限量码] {title}"); continue
        end = (x.get("end_date") or "").strip()
        if not end or end.upper() == "N/A":
            print(f"跳过 [无截止日，疑长期免费] {title}"); continue
        try:
            end_d = datetime.datetime.strptime(end[:19], "%Y-%m-%d %H:%M:%S").date()
        except ValueError:
            print(f"跳过 [截止日解析失败 {end}] {title}"); continue
        if end_d < now.date():
            print(f"跳过 [已截止 {end_d}] {title}"); continue
        if title.lower() in names:
            print(f"跳过 [已收录] {title}"); continue
        link = resolve(x.get("open_giveaway_url") or "")
        host = urlparse(link).netloc.lower()
        if not link or not any(host == h or host.endswith("." + h) for h in GP_HOSTS):
            print(f"跳过 [非官方直链 {link}] {title}"); continue
        if link.split("?")[0].rstrip("/").lower() in urls:
            print(f"跳过 [链接已收录] {title}"); continue
        if "epicgames.com" in host and "/p/" not in urlparse(link).path:
            print(f"跳过 [Epic 通用页非商品直链 {link}] {title}"); continue
        # 核实：Epic 查官方免费接口、Steam 查 appdetails 现价，其余抓官方页确认可达
        if source == "Steam":
            e = C.collect(link, "game", "本体限免")
            if e.get("price") not in ("免费", "$0.00", "0"):
                print(f"跳过 [Steam 现价非0: {e.get('price')}] {title}"); continue
        elif source == "Epic":
            e = C.collect(link, "game", "本体限免")
            slug = urlparse(link).path.rstrip("/").split("/")[-1]
            until, orig, _t, _i = C.epic_free_until(slug)
            if not until:
                print(f"跳过 [Epic 官方免费接口未核实到] {title}"); continue
            e["freeUntil"] = until
            if orig:
                e["originalPrice"] = orig
        else:
            e = C.blank()
            try:
                page = C.fetch(link)
            except Exception as ex:
                print(f"跳过 [官方页不可达 {ex}] {title}"); continue
            e.update(platform="game", source=source, type="本体限免", claimUrl=link,
                     category="游戏", name=title,
                     icon=C.og(page, "image") or x.get("thumbnail", ""),
                     description=C.trunc(C.og(page, "description") or x.get("description", "")),
                     deal=f"{source} 限时免费领取（以商店页为准）")
        e["name"] = e.get("name") or title
        e["source"] = source
        e["platform"] = "game"
        e["type"] = "本体限免"
        e["price"] = "免费"
        if x.get("worth") and x["worth"] not in ("N/A", "$0.00"):
            e["originalPrice"] = e.get("originalPrice") or x["worth"]
        e["freeUntil"] = e.get("freeUntil") or end_d.isoformat()
        if not e.get("icon"):
            e["icon"] = x.get("thumbnail", "")
        if not e.get("description"):
            e["description"] = C.trunc(x.get("description", ""))
        e["deal"] = f"{source} 限时免费领取入库" + \
            (f"，原价 {e['originalPrice']}" if e.get("originalPrice") else "")
        fresh.append(e)
        names.add(title.lower())
        print(f"新增 [game/{source}] {e['name']} 原价{e.get('originalPrice') or '?'} 截止{e['freeUntil']}")
    return fresh


# ---------- 2. r/AppHookup Telegram 镜像 ----------
AH_SKIP = re.compile(r"(\d+\s*codes?|promies|comment|dm me|giveaway|raffle|"
                     r"lifetime deal|price goes up|launch price)", re.I)
AH_FREE = re.compile(r"(→|->|to)\s*free\b|\bfree\b.*\blifetime\b|\blifetime\b.*\bfree\b", re.I)


def apphookup(data, now):
    urls, ids, names = seen_keys(data, now)
    try:
        page = C.fetch(TG_URL)
    except Exception as ex:
        print(f"[告警] Telegram 镜像抓取失败: {ex}，本轮退出")
        return []
    blocks = re.findall(
        r'tgme_widget_message_text[^>]*>(.*?)</div>.*?'
        r'tgme_widget_message_date[^>]*>.*?<time datetime="([^"]+)"', page, re.S)
    print(f"AppHookup 镜像解析到 {len(blocks)} 条消息")
    fresh = []
    for seg, dt in reversed(blocks):  # 新帖优先
        if len(fresh) >= LIMIT:
            break
        text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", seg))).strip()
        try:
            when = datetime.datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            continue
        if (now - when.astimezone(TZ)).days > 21:  # 镜像转发延迟可达两周以上，价格现查兜底
            continue
        if "[ios]" not in text.lower() or not AH_FREE.search(text):
            continue
        if AH_SKIP.search(text):
            print(f"跳过 [限量码/评论领取/推广] {text[:70]}"); continue
        links = re.findall(r'href="([^"]+)"', seg)
        link = next((html.unescape(l) for l in links if "apps.apple.com" in l), "")
        if not link:
            print(f"跳过 [无 App Store 官方链接] {text[:70]}"); continue
        m = re.search(r"(?:/id|id=)(\d{6,})", link)
        if not m:
            continue
        app_id = m.group(1)
        if app_id in ids and common.find_recent_dup(
                data, link, now.strftime("%Y-%m-%d")):
            print(f"跳过 [近7天已收录 id{app_id}] {text[:60]}"); continue
        is_iap = bool(re.search(r"\bIAP\b|in-app|lifetime|premium|pro\b|unlock", text, re.I))
        orig_m = re.search(r"\$([\d.]+)", text)
        orig = f"${orig_m.group(1)}" if orig_m else ""
        # 兑换链接：核实本体价，非 0 跳过
        if "/redeem" in link:
            us = C.lookup_one(app_id, "us")
            cn = C.lookup_one(app_id, "cn")
            prices = [i.get("price") for i in (us, cn) if i]
            if not prices or any((p or 0) != 0 for p in prices):
                print(f"跳过 [兑换链接本体价非0] {text[:60]}"); continue
            e = C.collect(link, "ios", "兑换链接")
        elif is_iap:
            e = C.collect(link.split("?")[0], "ios", "内购限免")
            # 零元判定已在 collect 按商店页内购清单原始数据做完（_skip/_iapZero），
            # 这里只认结构化结果，不再拿展示字符串反推（单项零元曾被误跳）。
            if e.get("type") != "本体限免" and not e.get("_iapZero"):
                print(f"跳过 [内购清单未核实到0元项: {e.get('_skip') or '清单为空'}] {e.get('name')}"); continue
        else:
            us = C.lookup_one(app_id, "us")
            if not us or (us.get("price") or 0) != 0:
                print(f"跳过 [本体现价非0] {text[:60]}"); continue
            e = C.collect(link.split("?")[0], "ios", "本体限免")
        if not e.get("name") or e["name"].startswith("（抓取失败"):
            print(f"跳过 [采集失败] {text[:60]}"); continue
        if orig:
            e["originalPrice"] = orig
        if e.get("type") == "内购限免":
            e["deal"] = f"终身内购限免" + (f"，原价 {orig}" if orig else "")
        elif e.get("type") == "本体限免":
            e["deal"] = f"本体限时免费" + (f"，原价 {orig}" if orig else "")
        fresh.append(e)
        ids.add(app_id)
        print(f"新增 [ios/{e.get('type')}] {e['name']} 原价{orig or '?'}")
    return fresh


# ---------- 3. LootScraper 备份（Apple/Google 移动游戏） ----------
def lootscraper(data, now):
    urls, ids, names = seen_keys(data, now)
    fresh = []
    for feed in LOOT_FEEDS:
        try:
            xml = C.fetch(feed)
        except Exception as ex:
            print(f"[告警] LootScraper feed 失败 {feed}: {ex}")
            continue
        entries = re.findall(r"<entry>(.*?)</entry>", xml, re.S)
        print(f"LootScraper {feed.rsplit('_',1)[-1]} 解析到 {len(entries)} 条")
        for seg in entries:
            if len(fresh) >= LIMIT:
                break
            pub = re.search(r"<published>([^<]+)</published>", seg)
            try:
                when = datetime.datetime.fromisoformat(
                    pub.group(1).replace("Z", "+00:00")) if pub else None
            except ValueError:
                when = None
            if not when or (now - when.astimezone(TZ)).days > 3:
                continue  # 只采近3天，旧 feed 条目不冒充今日限免
            title_m = re.search(r"<title>(.*?)</title>", seg, re.S)
            title = html.unescape(title_m.group(1)).strip() if title_m else ""
            name = re.sub(r"^.*?\s-\s", "", title)
            link_m = re.search(r'<link href="([^"]+)"\s*/>', seg)
            link = html.unescape(link_m.group(1)) if link_m else ""
            # Apple: 从图标 URL 或链接抠 App ID，Lookup 核实价0
            id_m = re.search(r"/apps/(\d{6,})_", seg) or re.search(r"(?:/id|id=)(\d{6,})", link)
            pkg_m = re.search(r"play\.google\.com/store/apps/details\?id=([\w.]+)", link)
            if id_m and "apple" in feed:
                app_id = id_m.group(1)
                if app_id in ids:
                    print(f"跳过 [已收录] {name}"); continue
                us = C.lookup_one(app_id, "us")
                if not us or (us.get("price") or 0) != 0:
                    print(f"跳过 [现价非0] {name}"); continue
                e = C.collect(f"https://apps.apple.com/app/id{app_id}", "ios", "本体限免")
                e["platform"] = "game"
                e["category"] = "游戏"
            elif pkg_m and "google" in feed:
                if link.split("?")[0].lower() in urls:
                    continue
                e = C.collect(link, "android", "本体限免")
                if e.get("price") not in ("免费", "$0.00"):
                    print(f"跳过 [Play 现价非0] {name}"); continue
                e["platform"] = "game"
                e["category"] = "游戏"
            else:
                print(f"跳过 [无官方链接/AppID] {title[:60]}"); continue
            if not e.get("name"):
                continue
            fresh.append(e)
            print(f"新增 [game/LootScraper] {e['name']}")
    return fresh


# ---------- 4. Premium App Drops（每周五 15:00 UTC 开一期） ----------
PD_URL = "https://premiumappdrops.com/drops"
PD_LIMIT = 15
PD_MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def pd_parse(page, now):
    """解析当前期: (期号, 截止日ISO, 卡片列表)。
    卡片: slug/name/kind/worth/left(0=已领完)/stores/languages。"""
    _txt = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page)))
    m = re.search(r"Live now\s*Drop #(\d+)", _txt) or \
        re.search(r"Drop #(\d+)\s+\S+\s+\d+月\d+日\s+进行中", _txt)
    drop_no = m.group(1) if m else ""
    closes = ""
    cm = re.search(r"Closes\s+\w{3}\s+(\d{1,2})\s+(\w{3}),\s*15:00 UTC", page)
    if cm and cm.group(2) in PD_MONTHS:
        d = datetime.date(now.year, PD_MONTHS[cm.group(2)], int(cm.group(1)))
        if d < now.date() - datetime.timedelta(days=30):
            d = d.replace(year=d.year + 1)
        closes = d.isoformat()
    if not closes:
        zm = re.search(r"(\d{1,2})月(\d{1,2})日\s*15:00 UTC\s*开启", _txt)
        if zm:
            d = datetime.date(now.year, int(zm.group(1)), int(zm.group(2)))
            if d < now.date() - datetime.timedelta(days=30):
                d = d.replace(year=d.year + 1)
            closes = d.isoformat()
    cards = []
    # 每张卡是一个 <li data-stores=...>，以 drop-card testid 切分并回看 stores
    starts = list(re.finditer(
        r'data-stores="([^"]*)"[^>]*>\s*<a[^>]*data-testid="drop-card-([^"]+)"',
        page))
    for idx, seg_m in enumerate(starts):
        end = starts[idx + 1].start() if idx + 1 < len(starts) else seg_m.start() + 9000
        seg = page[seg_m.start():end]
        name_m = re.search(r"<h2[^>]*>(.*?)</h2>", seg, re.S)
        kind_m = re.search(r'data-testid="card-offer-kind">(.*?)</p>', seg, re.S)
        worth_m = re.search(r"Worth \$([\d.]+)", seg)
        left_m = re.search(r"(\d+) codes left", seg) or \
            re.search(r"剩余\s*(\d+)\s*个兑换码", seg)
        lang_m = re.search(r'data-testid="app-languages">(?:Languages|支持语言)[:：]\s*([^<]+)</p>', seg)
        cards.append(dict(
            slug=seg_m.group(2), stores=seg_m.group(1).split(),
            name=html.unescape(re.sub(r"<[^>]+>", "", name_m.group(1))).strip()
                 if name_m else "",
            kind=html.unescape(re.sub(r"<[^>]+>", "", kind_m.group(1))).strip()
                 if kind_m else "",
            worth=worth_m.group(1) if worth_m else "",
            left=int(left_m.group(1)) if left_m else 0,
            languages=lang_m.group(1).strip() if lang_m else ""))
    return drop_no, closes, cards


def premiumdrops(data, now):
    urls, ids, names = seen_keys(data, now)
    seen_slug = set()
    for day in data.get("days", []):
        if not common.in_dedup_window(day.get("date"), now.strftime("%Y-%m-%d")):
            continue
        for a in day.get("apps", []):
            if a.get("dropSlug"):
                seen_slug.add(a["dropSlug"])
    try:
        page = C.fetch(PD_URL, headers={"Accept-Language": "en-US,en;q=0.9"})
    except Exception as ex:
        print(f"[告警] Premium Drops 抓取失败: {ex}，本轮退出")
        return []
    drop_no, closes, cards = pd_parse(page, now)
    print(f"Premium Drops 当前期 #{drop_no or '?'} 截止 {closes or '?'} "
          f"解析到卡片 {len(cards)} 个")
    if not cards:
        print("[告警] 解析到 0 个卡片（页面结构可能已变），本轮退出")
        return []
    if closes and closes < now.strftime("%Y-%m-%d"):
        print("本期已截止，跳过")
        return []
    fresh = []
    for c in cards:
        if len(fresh) >= PD_LIMIT:
            break
        # 只收 iOS 终身版/礼包且有余码；时长型/付费应用免费/已领完不收
        if "ios" not in c["stores"]:
            continue
        if not re.match(r"(?i)lifetime\b", c["kind"]) and "终身" not in c["kind"] and \
                not re.search(r"(?i)\bpack\b", c["kind"]) and "礼包" not in c["kind"]:
            print(f"跳过 [非终身/礼包: {c['kind'] or '时长型'}] {c['name']}")
            continue
        if c["left"] <= 0:
            print(f"跳过 [已领完] {c['name']}")
            continue
        if c["slug"] in seen_slug:
            print(f"跳过 [本期已收录] {c['name']}")
            continue
        # 详情页拿 App Store id（列表页无商店直链）
        try:
            det = C.fetch(f"https://premiumappdrops.com/drops/{c['slug']}")
        except Exception as ex:
            print(f"跳过 [详情抓取失败 {ex}] {c['name']}")
            continue
        id_m = re.search(r"apps\.apple\.com/app/id(\d{6,})", det)
        if not id_m:
            print(f"跳过 [详情无 App Store id] {c['name']}")
            continue
        app_id = id_m.group(1)
        if app_id in ids and common.find_recent_dup(
                data, f"https://apps.apple.com/app/id{app_id}",
                now.strftime("%Y-%m-%d")):
            print(f"跳过 [近7天已收录 id{app_id}] {c['name']}")
            continue
        info = C.lookup_one(app_id, "us")
        if not info or (info.get("price") or 0) != 0:
            print(f"跳过 [本体价非0/无] {c['name']}")
            continue
        e = C.collect(f"https://apps.apple.com/app/id{app_id}", "ios", "兑换链接")
        if not e.get("name") or e["name"].startswith("（抓取失败"):
            print(f"跳过 [采集失败] {c['name']}")
            continue
        kind_txt = "礼包" if (re.search(r"(?i)\bpack\b", c["kind"])
                              or "礼包" in c["kind"]) else "终身版"
        e["type"] = "兑换链接"
        e["source"] = "Premium App Drops"
        e["claimUrl"] = PD_URL
        e["appId"] = app_id
        e["dropSlug"] = c["slug"]
        e["remaining"] = c["left"]
        e["offerKind"] = "pack" if kind_txt == "礼包" else "lifetime"
        if c["worth"]:
            e["originalPrice"] = f"${c['worth']}"
        if closes:
            e["freeUntil"] = closes
            _cd = datetime.date.fromisoformat(closes)
            close_txt = f"，{_cd.month}月{_cd.day}日截止"
        else:
            close_txt = ""
        e["deal"] = (f"{kind_txt}原价 ${c['worth']}，DROP #{drop_no} 限量码"
                     f"剩余 {c['left']} 个，免费注册领码{close_txt}")
        fresh.append(e)
        ids.add(app_id)
        seen_slug.add(c["slug"])
        print(f"新增 [ios/兑换链接] {e['name']} 原价${c['worth']} 剩余{c['left']}")
    return fresh


# ---------- 5. 博客 RSS（小众软件 appinn / 极客分享 geekshare） ----------
APPINN_FEED = "https://www.appinn.com/feed/"
APPINN_SKIP_CAT = ("不知道怎么用", "真的没什么用", "这可太没用了", "业界消息", "安全情报")
GEEKSHARE_FEED = "https://geekshare.org/feed/"
# geekshare 更新频率低、无 iOS/游戏限免史，主出 GitHub 开源；
# 教程/VPS 优惠/币圈/壁纸盘点是主要噪声，整篇跳过
GEEKSHARE_SKIP_CAT = ("VPS", "数字游民", "binance", "zabank", "黑五")
GEEKSHARE_SKIP_TITLE = re.compile(r"教程|优惠|提现|壁纸推荐|搜索语法|盘点")
APPINN_GAME = re.compile(r"限时免费|免费领取|赛博领鸡蛋|限免")
APPINN_IOS = re.compile(r"限免|免费|终身")


def _blog_rss(data, now, feed_url, label, skip_cats, skip_title=None,
              gh_need_open=True, gh_min_stars=50):
    urls, ids, names = seen_keys(data, now)
    try:
        feed = C.fetch(feed_url)
    except Exception as ex:
        print(f"[告警] {label} RSS 失败: {ex}，本轮退出")
        return []
    items = re.findall(r"<item>(.*?)</item>", feed, re.S)
    print(f"{label} RSS 解析到 {len(items)} 篇")
    fresh = []
    for seg in items:
        if len(fresh) >= LIMIT:
            break
        title_m = re.search(r"<title>(.*?)</title>", seg, re.S)
        title = html.unescape(title_m.group(1)).strip() if title_m else ""
        cats = re.findall(r"<category><!\[CDATA\[(.*?)\]\]>", seg)
        if any(k in c for k in skip_cats for c in cats):
            print(f"跳过 [资讯/无用类 {cats}] {title[:50]}"); continue
        if skip_title and skip_title.search(title):
            print(f"跳过 [教程/优惠/盘点类] {title[:50]}"); continue
        pub = re.search(r"<pubDate>(.*?)</pubDate>", seg)
        try:
            when = datetime.datetime.strptime(pub.group(1).strip(),
                                              "%a, %d %b %Y %H:%M:%S %z") if pub else None
        except ValueError:
            when = None
        if not when or (now - when.astimezone(TZ)).days > 3:
            continue  # 只采近3天
        links = [html.unescape(x).split("?utm_")[0]
                 for x in re.findall(r'href="([^"]+)"', seg)]
        # 游戏：Epic/GOG/Steam 官方直链 + 限免语境，逐个核实免费
        game_links = [l for l in links if re.search(
            r"store\.epicgames\.com/p/|gog\.com|store\.steampowered\.com/app/", l)]
        if game_links and APPINN_GAME.search(title + " ".join(cats)):
            for link in game_links:
                if len(fresh) >= LIMIT:
                    break
                if link.split("?")[0].rstrip("/").lower() in urls:
                    print(f"跳过 [游戏已收录] {link}"); continue
                host = urlparse(link).netloc.lower()
                if "epicgames" in host:
                    slug = urlparse(link).path.rstrip("/").split("/")[-1]
                    until, orig, gtitle, icon = C.epic_free_until(slug)
                    if not until:
                        print(f"跳过 [Epic 未核实到免费] {slug}"); continue
                    e = C.collect(link, "game", "本体限免")
                    e.update(platform="game", source="Epic", type="本体限免",
                             price="免费", freeUntil=until)
                    if orig:
                        e["originalPrice"] = orig
                    if gtitle and (not e.get("name") or "抓取失败" in e["name"]):
                        e["name"] = gtitle
                    if icon and not e.get("icon"):
                        e["icon"] = icon
                    e["deal"] = "Epic 限时免费领取入库" + (f"，原价 {orig}" if orig else "")
                elif "steampowered" in host:
                    e = C.collect(link, "game", "本体限免")
                    if re.search(r"\b(DLC|Pack)\b", e.get("name") or ""):
                        print(f"跳过 [Steam DLC] {e.get('name')}"); continue
                    if e.get("price") not in ("免费", "$0.00", "0"):
                        print(f"跳过 [Steam 现价非0] {link}"); continue
                    e.update(platform="game", source="Steam", type="本体限免", price="免费")
                    e["deal"] = "Steam 限时免费领取入库"
                else:  # GOG giveaway 页无商品直链时用文章标题命名，截止从正文提取
                    text = html.unescape(re.sub(r"<[^>]+>", " ", seg))
                    dm = re.search(r"截止[^0-9]*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
                    until = (f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
                             if dm else C.extract_deadline(text))
                    if until and until < now.strftime("%Y-%m-%d"):
                        print(f"跳过 [GOG 已截止 {until}] {title[:40]}"); continue
                    name_m = re.search(r"《([^》]+)》", title)
                    gname = name_m.group(1) if name_m else title
                    if gname.lower() in names:
                        print(f"跳过 [游戏已收录] {gname}"); continue
                    e = C.blank()
                    pm = re.search(r"原价[^$]*(\$[\d.]+)", text)
                    e.update(platform="game", source="GOG", type="本体限免",
                             originalPrice=pm.group(1) if pm else "",
                             price="免费", claimUrl=link, category="游戏",
                             name=gname, freeUntil=until or "",
                             description=C.trunc(title),
                             deal="GOG 限时免费领取入库（DRM-free）")
                    names.add(gname.lower())
                if not e.get("name") or "抓取失败" in e["name"]:
                    print(f"跳过 [游戏采集失败] {link}"); continue
                if e["name"].lower() in names and "gog" not in host:
                    print(f"跳过 [游戏已收录] {e['name']}"); continue
                names.add(e["name"].lower())
                urls.add(link.split("?")[0].rstrip("/").lower())
                fresh.append(e)
                print(f"新增 [game/{e['source']}] {e['name']} 截止{e.get('freeUntil') or '?'}")
            continue
        # iOS 限免：App Store 直链 + 限免语境，验价/内购0元（终身规则同 apphookup）
        ios_links = [l for l in links if "apps.apple.com" in l]
        if ios_links and APPINN_IOS.search(title):
            for link in ios_links:
                if len(fresh) >= LIMIT:
                    break
                m = re.search(r"(?:/id|id=)(\d{6,})", link)
                if not m:
                    continue
                app_id = m.group(1)
                if app_id in ids and common.find_recent_dup(
                        data, link, now.strftime("%Y-%m-%d")):
                    print(f"跳过 [近7天已收录 id{app_id}] {title[:40]}"); continue
                if "/redeem" in link:
                    e = C.collect(link, "ios", "兑换链接")
                else:
                    e = C.collect(link.split("?")[0], "ios", "内购限免")
                    if e.get("type") != "本体限免" and not e.get("_iapZero"):
                        print(f"跳过 [内购无0元项] {e.get('name')}"); continue
                    if e.get("type") == "本体限免":
                        us = C.lookup_one(app_id, "us")
                        cn = C.lookup_one(app_id, "cn")
                        prices = [i.get("price") for i in (us, cn) if i]
                        if not prices or all((p or 0) != 0 for p in prices):
                            print(f"跳过 [本体现价非0] {e.get('name')}"); continue
                if not e.get("name") or "抓取失败" in e["name"]:
                    continue
                ids.add(app_id)
                fresh.append(e)
                print(f"新增 [ios/{e.get('type')}] {e['name']}")
            continue
        # GitHub 开源：标题明示开源 + 仓库直链，星数门槛防噪声
        gh = [l for l in links if re.match(r"https?://github\.com/[^/]+/[^/#]+/?$", l)]
        gh_repos = {l.rstrip("/").lower() for l in gh}
        if len(gh_repos) > 2 or re.search(r"\d+\s*款", title):
            print(f"跳过 [多仓库盘点] {title[:50]}"); continue
        if gh and (not gh_need_open or "开源" in title or "开源" in cats):
            link = gh[0].rstrip("/")
            if link.lower() in urls:
                print(f"跳过 [GitHub 已收录] {link}"); continue
            e = C.collect(link, "github", "开源推荐")
            stars_m = re.search(r"★\s*([\d,]+)", e.get("rating") or "")
            stars = int(stars_m.group(1).replace(",", "")) if stars_m else 0
            if stars < gh_min_stars:
                print(f"跳过 [GitHub 星数过低 ★{stars}] {e.get('name')}"); continue
            e["description"] = C.trunc(title) if not C.has_cjk(e.get("description") or "") else e["description"]
            urls.add(link.lower())
            fresh.append(e)
            print(f"新增 [github] {e['name']} ★{stars}")
            continue
        print(f"跳过 [不符合采集规则] {title[:50]}")
    return fresh



def appinn(data, now):
    return _blog_rss(data, now, APPINN_FEED, "小众软件", APPINN_SKIP_CAT)


def geekshare(data, now):
    # 标题不一定写开源（如免费 API 类），放宽到单仓库直链+星数>=100 兜底
    return _blog_rss(data, now, GEEKSHARE_FEED, "极客分享", GEEKSHARE_SKIP_CAT,
                     skip_title=GEEKSHARE_SKIP_TITLE,
                     gh_need_open=False, gh_min_stars=100)


SOURCES = {"gamerpower": gamerpower, "apphookup": apphookup,
           "lootscraper": lootscraper, "premiumdrops": premiumdrops,
           "appinn": appinn, "geekshare": geekshare}


def main():
    dry = "--dry-run" in sys.argv
    which = next((a for a in sys.argv[1:] if a in SOURCES or a == "all"), "all")
    now = datetime.datetime.now(TZ)
    data = load_data()
    fresh = []
    for name in (SOURCES if which == "all" else [which]):
        print(f"== {name} ==")
        try:
            got = SOURCES[name](data, now)
        except Exception as ex:
            print(f"[告警] {name} 异常: {ex}，跳过本源")
            got = []
        # 跨源去重（同轮）
        def _key(e):
            return (e.get("dropSlug") or e.get("appId")
                    or (e.get("claimUrl") or "").split("?")[0].lower())
        seen_now = {_key(e) for e in fresh}
        for e in got:
            if _key(e) not in seen_now:
                fresh.append(e)
                seen_now.add(_key(e))
    if dry:
        print(json.dumps(fresh, ensure_ascii=False, indent=2))
        print(f"dry-run：将新增 {len(fresh)} 条，未写文件")
        return
    if not fresh:
        print("无可新增条目，不改文件")
        return
    save(data, fresh, now)


if __name__ == "__main__":
    main()
