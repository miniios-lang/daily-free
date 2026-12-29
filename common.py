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
import time
import urllib.parse
import urllib.request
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
    # priceHistory 是内部监控数据，单独存 data-monitor.json（workflow 的
    # git add data.json data-*.json 已覆盖），不进 data.json 发给访客
    mon = HERE / "data-monitor.json"
    if mon.exists():
        try:
            data["priceHistory"] = json.loads(
                mon.read_text(encoding="utf-8")).get("priceHistory", {})
        except Exception:
            pass
    for day in data["days"]:
        for app in day.get("apps", []):
            app["_loaded"] = 1  # save 时区分存量与新收录（打收录时间用）
    return data



# ---------- 外文简介补中文 ----------
# descriptionCN=中文一句话(列表/详情摘要), descriptionFullCN=全文中文(展开简介),
# subtitleCN=外文副标题中文。展开简介只显示中文, 不再拼外文原文。
# 首选哔哩 Index-Translate 官方免费 API(免 key, 9B 约 2s/条, 术语准),
# 失败回退 Google GTX -> MyMemory; 全失败下轮 save 自动重试补。
# 每轮最多翻 6 条、间隔 1s、连败 3 次停手, 绝不拖垮采集。
_CJK = re.compile(r"[\u4e00-\u9fff]")
_FOREIGN = re.compile(r"[A-Za-zÀ-ɏЀ-ӿ぀-ヿ가-힯]")
def _is_foreign(text):
    """外文为主: 无中文且有外文字母, 或外文字母远多于中文(如英文简介+中文尾巴)。"""
    t = text or ""
    cjk = len(_CJK.findall(t)); foreign = len(_FOREIGN.findall(t))
    return foreign >= 3 and (cjk == 0 or foreign > cjk * 2 and foreign > 40)
def _desc_needs_cn(app):
    desc = (app.get("description") or "").strip()
    return bool(desc) and _is_foreign(desc) and \
        (not app.get("descriptionCN") or not app.get("descriptionFullCN"))

def _one_sentence(text):
    t = re.sub(r"https?://\S+", "", text or "")
    t = re.sub(r"\s+", " ", t).strip().rstrip("…")
    if len(t) > 160:
        t = t[:160].rsplit(" ", 1)[0]
    return t

def _translate_bilibili(text, full=False):
    prompt = ("把下面应用简介完整译成中文，只输出译文，不要解释，保留专有名词和已有中文。"
              if full else
              "把外文应用简介译成一句中文简介，40字内，只输出译文，不要解释。")
    body = json.dumps({
        "model": "Index-Translate-9B",
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": text}],
        "temperature": 0, "enable_thinking": False}).encode()
    req = urllib.request.Request(
        "https://index-translate.bilibili.com/v1/chat/completions",
        data=body, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15",
            "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8", "ignore"))
    out = (data["choices"][0]["message"].get("content") or "").strip()
    out = re.sub(r"\s+", " ", out).strip().strip('"“”')
    if out and _CJK.search(out):
        return out if full else out[:100].rstrip() + ("…" if len(out) > 100 else "")
    return ""

def _translate_cn(text, full=False):
    try:
        out = _translate_bilibili(text, full=full)
        if out:
            print("descriptionCN via bilibili Index-Translate-9B")
            return out
    except Exception as e:
        print(f"bilibili translate failed, fallback machine: {e}")
    q = urllib.parse.quote(text)
    ua = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"}
    urls = [
        f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t&q={q}",
        f"https://api.mymemory.translated.net/get?q={q}&langpair=en|zh-CN",
    ]
    for i, url in enumerate(urls):
        try:
            req = urllib.request.Request(url, headers=ua)
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read().decode("utf-8", "ignore"))
            out = ""
            if i == 0 and isinstance(data, list) and data and data[0]:
                out = "".join(seg[0] for seg in data[0] if seg and seg[0])
            elif i == 1 and isinstance(data, dict):
                out = (data.get("responseData") or {}).get("translatedText") or ""
            out = re.sub(r"\s+", " ", out).strip()
            if out and _CJK.search(out) and "QUERY LENGTH" not in out.upper() \
                    and "INVALID" not in out.upper():
                return out if full else out[:100].rstrip() + ("…" if len(out) > 100 else "")
        except Exception:
            continue
    return ""

def fill_description_cn(data, cap=6):
    done = fails = 0
    for day in data.get("days", []):
        for app in day.get("apps", []):
            if done >= cap or fails >= 3:
                return done
            sub = (app.get("subtitle") or "").strip()
            need_sub = bool(sub) and _is_foreign(sub) and not app.get("subtitleCN")
            if not _desc_needs_cn(app) and not need_sub:
                continue
            if done or fails:
                time.sleep(1)
            ok = False
            if _desc_needs_cn(app):
                desc = re.sub(r"\s+", " ", app.get("description") or "").strip()
                if not app.get("descriptionFullCN"):
                    full = _translate_cn(desc[:800], full=True)
                    if full:
                        app["descriptionFullCN"] = full; ok = True
                if not app.get("descriptionCN"):
                    cn = _translate_cn(_one_sentence(desc))
                    if cn:
                        app["descriptionCN"] = cn; ok = True
            if need_sub:
                cn = _translate_cn(sub)
                if cn:
                    app["subtitleCN"] = cn; ok = True
            if ok:
                done += 1; fails = 0
            else:
                fails += 1
    return done


# ---------- 同日同应用合并（本体+兑换双条目合一） ----------
def _app_id_of(app):
    m = re.search(r"(?:/id|id=)(\d{6,})", app.get("claimUrl") or "")
    return m.group(1) if m else str(app.get("appId") or "")

def _norm_name(app):
    return re.sub(r"\s+", "", (app.get("name") or "")).lower()

def merge_same_day(data):
    """同日同应用只留一条：同 appId，或同名且一条是兑换链接。
    合并时保留信息更全的本体条目，兑换入口存 redeemUrl 不丢。"""
    merged = 0
    for day in data.get("days", []):
        apps = day.get("apps", [])
        keep = []
        for app in apps:
            dup = None
            for k in keep:
                same_id = _app_id_of(app) and _app_id_of(app) == _app_id_of(k)
                same_name_redeem = (_norm_name(app) and _norm_name(app) == _norm_name(k)
                                    and "兑换" in (app.get("type") or "") + (k.get("type") or ""))
                if same_id or same_name_redeem:
                    dup = k
                    break
            if dup is None:
                keep.append(app)
                continue
            merged += 1
            redeem = app if "兑换" in (app.get("type") or "") else dup
            base = dup if redeem is app else app
            if redeem.get("claimUrl") and redeem["claimUrl"] != base.get("claimUrl"):
                base["redeemUrl"] = redeem["claimUrl"]
            if redeem.get("redeemCode") and not base.get("redeemCode"):
                base["redeemCode"] = redeem["redeemCode"]
            if redeem.get("deal") and "兑换" in redeem["deal"]:
                base["redeemDeal"] = redeem["deal"]
            for key, val in redeem.items():
                if val and not base.get(key):
                    base[key] = val
            for key in ("remaining", "total", "offerKind", "dropSlug"):
                if redeem.get(key) is not None and base.get(key) is None:
                    base[key] = redeem[key]
            if base is app:  # 新条目更全，替换保留位
                keep[keep.index(dup)] = base
        day["apps"] = keep
    return merged


# ---------- 剩余量 / 优惠类型结构化 ----------
_REMAIN_PAIR = re.compile(r"剩余\s*([\d,]+)\s*/\s*([\d,]+)")
_REMAIN_ONE = re.compile(r"剩余\s*([\d,]+)\s*个")
_LIFETIME_RE = re.compile(r"终身|永久|lifetime", re.I)
_PACK_RE = re.compile(r"礼包|\bpack\b", re.I)

def extract_remaining(app):
    """从 deal/redeemDeal 文案提取 remaining/total（已有结构化字段不覆盖）。"""
    if app.get("remaining") is not None:
        return
    text = (app.get("redeemDeal") or "") + " " + (app.get("deal") or "")
    m = _REMAIN_PAIR.search(text)
    if m:
        app["remaining"] = int(m.group(1).replace(",", ""))
        app["total"] = int(m.group(2).replace(",", ""))
        return
    m = _REMAIN_ONE.search(text)
    if m:
        app["remaining"] = int(m.group(1).replace(",", ""))

def infer_offer_kind(app):
    """优惠类型 lifetime/pack：兑换看 deal 文案，内购看零元项名称。
    判定不了留空，不猜。"""
    if app.get("offerKind"):
        return
    deal = (app.get("deal") or "") + " " + (app.get("redeemDeal") or "")
    if app.get("type") == "兑换链接":
        if _PACK_RE.search(deal):
            app["offerKind"] = "pack"
        elif _LIFETIME_RE.search(deal) or "完整版" in deal:
            app["offerKind"] = "lifetime"
        return
    if app.get("type") == "内购限免":
        for seg in (app.get("iapName") or "").split(" / "):
            seg = seg.strip()
            if not seg:
                continue
            price = seg.rsplit(" ", 1)[-1]
            zero = price in ("免费", "免費", "Free", "free") or \
                bool(re.search(r"0(?:\.0+)?$", price)) and bool(re.search(r"[¥$₩]", price))
            if zero and _LIFETIME_RE.search(seg):
                app["offerKind"] = "lifetime"
                return
            if zero and _PACK_RE.search(seg):
                app["offerKind"] = "pack"
                return

def backfill_structured(data):
    for day in data.get("days", []):
        for app in day.get("apps", []):
            extract_remaining(app)
            infer_offer_kind(app)


# ---------- GitHub 板块内容过滤：NSFW / 脏话不进刊 ----------
# 2026-12-28 NSFW AI 生成器与简介带脏话的 LiteloaderCC 混入今日刊后加。
# 只查 github 板块的名称/简介/链接，命中整条丢弃，save 时统一拦截防各渠道采回。
_GH_BLOCK_RE = re.compile(
    r"nsfw|porn|hentai|erotic|onlyfans|sexchat|ai[- ]?girlfriend|"
    r"去马赛克|色情|成人内容|黄游|"
    r"\bfuck\b|\bshit\b|\bbitch\b|\basshole\b|傻逼|操你|他妈的|尼玛",
    re.I)

def drop_blocked_github(data):
    dropped = []
    for day in data.get("days", []):
        keep = []
        for app in day.get("apps", []):
            if app.get("platform") == "github":
                text = " ".join(str(app.get(k) or "") for k in
                                ("name", "description", "descriptionCN", "claimUrl"))
                if _GH_BLOCK_RE.search(text):
                    dropped.append(app.get("name"))
                    continue
            keep.append(app)
        day["apps"] = keep
    if dropped:
        print("过滤 GitHub NSFW/脏话条目:", dropped)
    return dropped

# ---------- 时长型兑换过滤：只收终身版/礼包，年费不收 ----------
# 2026-12-29 MailBoom「free for an entire year」与 2026-12-26 Compress
# Video「1 Year Pro Giveaway」被 promies 兜底放行并默认标终身版后加：
# promies 条目原价正好等于订阅内购价、且没有同价终身内购时，兑换的是
# 订阅不是终身版，save 时统一丢弃防各渠道采回（文案规则在 promies 脚本）。
_SUB_IAP_RE = re.compile(r"annual|yearly|monthly|weekly|subscription|年|月|周", re.I)

def drop_duration_redeem(data):
    dropped = []
    for day in data.get("days", []):
        keep = []
        for app in day.get("apps", []):
            drop = False
            if "promies.net/promotion/" in (app.get("claimUrl") or ""):
                m = re.search(r"[\d.]+", str(app.get("originalPrice") or ""))
                if m:
                    orig = float(m.group(0))
                    sub_hit = life_hit = False
                    for seg in (app.get("iapName") or "").split(" / "):
                        pm = re.search(r"US\$\s*([\d.]+)", seg)
                        if not pm or abs(float(pm.group(1)) - orig) > 0.001:
                            continue
                        if _LIFETIME_RE.search(seg) or "forever" in seg.lower():
                            life_hit = True
                        elif _SUB_IAP_RE.search(seg):
                            sub_hit = True
                    drop = sub_hit and not life_hit
            if drop:
                dropped.append(app.get("name"))
                continue
            keep.append(app)
        day["apps"] = keep
    if dropped:
        print("过滤时长型兑换条目（原价=订阅价，非终身版）:", dropped)
    return dropped

def save_data(data):
    try:
        fill_description_cn(data)
    except Exception:
        pass
    data.pop("apps", None)
    drop_blocked_github(data)
    drop_duration_redeem(data)
    merge_same_day(data)
    backfill_structured(data)
    now_s = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    for day in data.get("days", []):
        for app in day.get("apps", []):
            if not app.get("addedAt"):
                # 新收录打当前时间；存量无字段的用刊期日期兜底
                app["addedAt"] = day["date"] if app.get("_loaded") else now_s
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
    hist = out.pop("priceHistory", None)
    if hist is not None:
        payload = _dump({"priceHistory": hist})
        mon = HERE / "data-monitor.json"
        if not mon.exists() or mon.read_text(encoding="utf-8") != payload:
            mon.write_text(payload, encoding="utf-8")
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
    if app and app.get("dropSlug"):
        return "premium:" + str(app["dropSlug"]).lower()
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

