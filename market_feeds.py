import streamlit as st
import pandas as pd
import numpy as np
import datetime, pytz, requests, urllib3, io, os, json, time, re
from concurrent.futures import ThreadPoolExecutor, as_completed

from config_events import (
    get_tw_now, parse_roc_or_iso_date,
    MSCI_CACHE_FILE, MSCI_DEFAULT_2026_11, CORE_PORTFOLIO_16, US_SECTOR_DEFINITIONS,
    GRANARY_1_CSP_COMMON, GRANARY_2_POWER_THERMAL, GRANARY_3_EDGE_MEMORY, POLICY_DEFENSE_ARMOR
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ==========================================
# 0. 美股休市／提前收盤自動偵測
# ==========================================
US_NYSE_HOLIDAYS = {
    "2026-01-01": "元旦", "2026-01-19": "馬丁路德金紀念日", "2026-02-16": "總統日",
    "2026-04-03": "耶穌受難日", "2026-05-25": "陣亡將士紀念日", "2026-06-19": "六月節",
    "2026-07-03": "美國國慶補假", "2026-09-07": "勞動節", "2026-11-26": "感恩節",
    "2026-12-25": "聖誕節",
    "2027-01-01": "元旦", "2027-01-18": "馬丁路德金紀念日", "2027-02-15": "總統日",
    "2027-03-26": "耶穌受難日", "2027-05-31": "陣亡將士紀念日", "2027-06-18": "六月節",
    "2027-07-05": "美國國慶補假", "2027-09-06": "勞動節", "2027-11-25": "感恩節",
    "2027-12-24": "聖誕節補假"
}
US_NYSE_EARLY_CLOSE = {
    "2026-11-27": "黑色星期五（美東 13:00 / 台北 02:00 提前收盤）",
    "2026-12-24": "平安夜（美東 13:00 / 台北 02:00 提前收盤）",
    "2027-11-26": "黑色星期五（美東 13:00 / 台北 02:00 提前收盤）"
}

def get_us_market_holiday_status() -> dict:
    now_tw = get_tw_now()
    now_et = now_tw.astimezone(pytz.timezone("America/New_York"))
    et_iso, tw_iso = now_et.strftime("%Y-%m-%d"), now_tw.strftime("%Y-%m-%d")
    check_dates = [tw_iso, et_iso] if now_tw.hour >= 9 else [et_iso, tw_iso]
    for d_iso in check_dates:
        if d_iso in US_NYSE_HOLIDAYS:
            nm = US_NYSE_HOLIDAYS[d_iso]
            return {
                "is_holiday": True, "is_early_close": False, "holiday_name": nm, "us_date": d_iso,
                "banner_note": f"🇺🇸 美股 ({d_iso}) 因【{nm}】休市：無美股現貨指引，留意台股由內資主導且易量縮震盪"
            }
        if d_iso in US_NYSE_EARLY_CLOSE:
            nm = US_NYSE_EARLY_CLOSE[d_iso]
            return {
                "is_holiday": False, "is_early_close": True, "holiday_name": nm, "us_date": d_iso,
                "banner_note": f"🇺🇸 美股 ({d_iso})【{nm}】：交投偏淡，慎防流動性降低引發尾盤波動"
            }
    return {"is_holiday": False, "is_early_close": False, "holiday_name": "", "us_date": et_iso, "banner_note": ""}

# ==========================================
# 1. 雙市處置股、上市注意股、近5日除權息、未來7日法說會、MSCI 與債券 ETF 預估淨值
# ==========================================
@st.cache_data(ttl=1800, show_spinner=False)
def fetch_twse_disposition_codes():
    disp_map = {"3189": "⚠️ MSCI 觀察期曾列處置股，留意生效延後風險"}
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        r = requests.get("https://www.twse.com.tw/rwd/zh/announcement/punish?response=json", headers=headers, timeout=5, verify=False)
        if r.status_code == 200:
            for row in r.json().get("data", []):
                if len(row) >= 7 and len(str(row[2]).strip()) == 4 and str(row[2]).strip().isdigit():
                    disp_map[str(row[2]).strip()] = f"🚨 上市處置 ({str(row[6]).strip()})"
    except Exception:
        pass
    try:
        r_tp = requests.get("https://www.tpex.org.tw/openapi/v1/tpex_disposal_information", headers=headers, timeout=5, verify=False)
        if r_tp.status_code == 200 and isinstance(r_tp.json(), list):
            for row in r_tp.json():
                c = str(row.get("SecuritiesCompanyCode", row.get("Code", ""))).strip()
                period = str(row.get("DispositionPeriod", row.get("DispositionCondition", "分盤交易"))).strip()
                if len(c) == 4 and c.isdigit():
                    disp_map[c] = f"🚨 上櫃處置 ({period})"
    except Exception:
        pass
    return disp_map

@st.cache_data(ttl=1800, show_spinner=False)
def fetch_twse_notice_codes() -> set:
    notice_set = set()
    try:
        r = requests.get("https://openapi.twse.com.tw/v1/announcement/notice", headers={"User-Agent": "Mozilla/5.0"}, timeout=5, verify=False)
        if r.status_code == 200 and isinstance(r.json(), list):
            for row in r.json():
                c = str(row.get("Code", "")).strip()
                if len(c) == 4 and c.isdigit():
                    notice_set.add(c)
    except Exception:
        pass
    return notice_set

@st.cache_data(ttl=3600, show_spinner=False)
def fetch_twse_exdiv_soon(days_ahead: int = 5) -> dict:
    ex_map = {}
    today_d = get_tw_now().date()
    try:
        r = requests.get("https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL", headers={"User-Agent": "Mozilla/5.0"}, timeout=5, verify=False)
        if r.status_code == 200 and isinstance(r.json(), list):
            for row in r.json():
                c = str(row.get("Code", "")).strip()
                d_iso = parse_roc_or_iso_date(row.get("Date", ""))
                if len(c) == 4 and c.isdigit() and d_iso:
                    try:
                        ev_d = datetime.datetime.strptime(d_iso, "%Y-%m-%d").date()
                        diff = (ev_d - today_d).days
                        if -1 <= diff <= days_ahead:
                            ex_map[c] = f"{d_iso[5:]}{str(row.get('Exdividend', '除權息')).strip()}"
                    except Exception:
                        continue
    except Exception:
        pass
    return ex_map

@st.cache_data(ttl=3600, show_spinner=False)
def fetch_upcoming_investor_conferences(days_ahead: int = 7) -> dict:
    conf_map = {}
    headers = {"User-Agent": "Mozilla/5.0"}
    today_d = get_tw_now().date()
    cur_yr = today_d.year

    for url in ["https://openapi.twse.com.tw/v1/opendata/t187ap04_L", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O"]:
        try:
            r = requests.get(url, headers=headers, timeout=6, verify=False)
            if r.status_code == 200 and isinstance(r.json(), list):
                for row in r.json():
                    c = str(row.get("公司代號", row.get("證券代號", ""))).strip()
                    if not (len(c) == 4 and c.isdigit()):
                        continue
                    subj = str(row.get("主旨", row.get("主旨 ", ""))).strip()
                    desc = str(row.get("說明", "")).strip()
                    full_txt = f"{subj} {desc}"
                    if ("法說" not in full_txt) and ("法人說明會" not in full_txt):
                        continue

                    found_dt = None
                    m_full = re.search(r"(202\d|11\d)[/\-年](\d{1,2})[/\-月](\d{1,2})", full_txt)
                    if m_full:
                        yr_v, mo_v, dy_v = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
                        if yr_v < 200:
                            yr_v += 1911
                        try:
                            found_dt = datetime.date(yr_v, mo_v, dy_v)
                        except Exception:
                            pass
                    if found_dt is None:
                        m_md = re.search(r"(\d{1,2})[/月](\d{1,2})日?", subj)
                        if m_md:
                            try:
                                mo_v, dy_v = int(m_md.group(1)), int(m_md.group(2))
                                cand_y = cur_yr + 1 if (today_d.month == 12 and mo_v == 1) else cur_yr
                                found_dt = datetime.date(cand_y, mo_v, dy_v)
                            except Exception:
                                pass

                    if found_dt is not None:
                        diff = (found_dt - today_d).days
                        if 0 <= diff <= days_ahead:
                            conf_map[c] = f"🎤法說({found_dt.strftime('%m/%d')})"
                    else:
                        d_ann = parse_roc_or_iso_date(row.get("發言日期", ""))
                        if d_ann:
                            try:
                                ann_d = datetime.datetime.strptime(d_ann, "%Y-%m-%d").date()
                                if 0 <= (today_d - ann_d).days <= 2:
                                    conf_map[c] = "🎤近期法說"
                            except Exception:
                                pass
        except Exception:
            continue
    return conf_map

@st.cache_data(ttl=21600, show_spinner=False)
def fetch_dynamic_msci_data(sig: int = 1) -> dict:
    data_out = dict(MSCI_DEFAULT_2026_11)
    if os.path.exists(MSCI_CACHE_FILE):
        try:
            with open(MSCI_CACHE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if saved.get("std_add") or saved.get("small_add"):
                    data_out = saved
        except Exception:
            pass
    data_out["disposition_map"] = fetch_twse_disposition_codes()
    return data_out

@st.cache_data(ttl=60, show_spinner=False)
def fetch_bond_etf_nav_and_premium(codes_tuple=("00985B", "00933B", "00687B")) -> dict:
    """市價、預估淨值(iNAV)與折溢價%嚴格取自同一時間點並以未四捨五入公式重算"""
    target_set = set(codes_tuple)
    out = {c: {"price": None, "nav": None, "prem_pct": None, "nav_time": "", "ok": False} for c in target_set}
    try:
        r = requests.get(
            f"https://mis.twse.com.tw/stock/data/all_etf.txt?_={int(time.time() * 1000)}",
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://mis.twse.com.tw/stock/etf_nav.jsp"},
            timeout=5, verify=False
        )
        if r.status_code == 200:
            j = r.json()
            for grp in j.get("a1", []):
                for item in grp.get("msgArray", []):
                    c = str(item.get("a", "")).strip()
                    if c in target_set:
                        try:
                            p_raw = float(str(item.get("e", "0")).replace(",", "").strip() or 0)
                            nav_raw = float(str(item.get("f", "0")).replace(",", "").strip() or 0)
                            t_str = str(item.get("j", "") or item.get("i", "")).strip()
                            if len(t_str) >= 5 and ":" in t_str:
                                t_str = t_str[:5]
                            if p_raw > 0 and nav_raw > 0:
                                prem_exact = ((p_raw - nav_raw) / nav_raw) * 100.0
                                out[c] = {
                                    "price": round(p_raw, 2),
                                    "nav": round(nav_raw, 2),
                                    "prem_pct": round(prem_exact, 2),
                                    "nav_time": t_str,
                                    "ok": True
                                }
                        except Exception:
                            pass
    except Exception:
        pass
    return out

# ==========================================
# 1B. 每日自動重磅新聞 ＆ 官方重訊快訊牆引擎
# ==========================================
@st.cache_data(ttl=600, show_spinner=False)
def fetch_daily_breaking_news_and_mops(limit: int = 24) -> list[dict]:
    headers = {"User-Agent": "Mozilla/5.0"}
    watch_codes = set([c for c, _ in CORE_PORTFOLIO_16]) | GRANARY_1_CSP_COMMON | GRANARY_2_POWER_THERMAL | GRANARY_3_EDGE_MEMORY | POLICY_DEFENSE_ARMOR
    noise_kw = ["資金貸與", "背書保證", "董事會召開", "獨立董事", "薪資報酬", "審計委員會", "會計師", "發言人", "代理發言人", "公司治理主管", "內部稽核", "股東常會", "股東臨時會", "庫藏股買回期間屆滿", "澄清媒體"]
    high_kw = ["收購", "併購", "買下", "處分", "廠房", "現增", "現金增資", "可轉債", "CB", "法說", "擴廠", "資本支出", "大單", "訂單", "處置", "違約", "MSCI", "限空令", "AI", "CoWoS", "液冷", "1.6T", "矽光子", "台積電", "輝達", "股利", "配息", "財報", "EPS"]
    mid_kw = ["設備", "營收", "出貨", "產能", "合作", "得標", "台電", "重電", "散熱", "CCL", "PCB", "載板", "封測", "記憶體", "ETF", "殖利率"]

    items = []
    seen_titles = set()

    def _grade(title: str, codes_in: list[str], is_official: bool) -> tuple[str, bool, str]:
        is_watch = any(c in watch_codes for c in codes_in)
        hit_h = any(k in title for k in high_kw) or bool(re.search(r"\d{2,}\s*億", title))
        hit_m = any(k in title for k in mid_kw)
        if hit_h or (is_watch and is_official):
            lvl = "高"
        elif hit_m or is_watch:
            lvl = "中"
        else:
            lvl = "低"
        cat = "最該追蹤" if is_watch else ("官方重訊" if is_official else "盤面快訊")
        return lvl, is_watch, cat

    for mkt_lbl, url in [("上市重訊", "https://openapi.twse.com.tw/v1/opendata/t187ap04_L"), ("上櫃重訊", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O")]:
        try:
            r = requests.get(url, headers=headers, timeout=6, verify=False)
            if r.status_code == 200 and isinstance(r.json(), list):
                for row in r.json():
                    c = str(row.get("公司代號", row.get("證券代號", ""))).strip()
                    nm = str(row.get("公司名稱", "")).strip()
                    subj = str(row.get("主旨", row.get("主旨 ", ""))).strip().replace("\r", "").replace("\n", "")
                    if not subj or any(nk in subj for nk in noise_kw): continue
                    d_raw = str(row.get("發言日期", "")).strip()
                    t_raw = str(row.get("發言時間", "")).strip().zfill(6)
                    d_iso = parse_roc_or_iso_date(d_raw)
                    tm_s = f"{d_iso[5:].replace('-', '/')} {t_raw[:2]}:{t_raw[2:4]}" if (d_iso and len(t_raw) >= 4) else d_raw
                    ts_sort = f"{d_iso} {t_raw[:2]}:{t_raw[2:4]}" if d_iso else ""
                    title_full = f"{nm} ({c}) ｜ {subj}" if (nm and c) else subj
                    lvl, is_watch, cat = _grade(subj, [c] if c else [], True)
                    if lvl == "低" and not is_watch: continue
                    key_dedup = subj[:22]
                    if key_dedup in seen_titles: continue
                    seen_titles.add(key_dedup)
                    items.append({
                        "title": title_full, "sub": f"{nm}({c}) · {mkt_lbl} · {cat}",
                        "verify": "已確認", "level": lvl, "time_str": tm_s, "ts_sort": ts_sort,
                        "is_watch": is_watch, "is_official": True, "url": "https://mops.twse.com.tw/mops/web/t05sr01_1"
                    })
        except Exception:
            continue

    try:
        r_cn = requests.get("https://api.cnyes.com/media/api/v1/newslist/category/tw_stock?limit=35", headers=headers, timeout=6, verify=False)
        if r_cn.status_code == 200:
            data_list = r_cn.json().get("items", {}).get("data", [])
            tz_tw = pytz.timezone("Asia/Taipei")
            for it in data_list:
                title = str(it.get("title", "")).strip()
                if not title or any(nk in title for nk in noise_kw): continue
                pub_ts = int(it.get("publishAt", 0) or 0)
                dt_obj = datetime.datetime.fromtimestamp(pub_ts, tz_tw) if pub_ts > 0 else get_tw_now()
                tm_s = dt_obj.strftime("%m/%d %H:%M")
                ts_sort = dt_obj.strftime("%Y-%m-%d %H:%M")
                mkt_tags = it.get("market", []) or []
                codes_in = [str(m.get("code", "")).strip() for m in mkt_tags if len(str(m.get("code", "")).strip()) == 4 and str(m.get("code", "")).strip().isdigit()]
                names_in = [f"{m.get('name', '')}({m.get('code', '')})" for m in mkt_tags if len(str(m.get("code", "")).strip()) == 4][:3]
                lvl, is_watch, cat = _grade(title, codes_in, False)
                if lvl == "低" and not is_watch: continue
                key_dedup = title[:20]
                if key_dedup in seen_titles: continue
                seen_titles.add(key_dedup)
                nid = it.get("newsId", "")
                sub_l = "、".join(names_in) if names_in else "台股焦點"
                items.append({
                    "title": title, "sub": f"{sub_l} · 鉅亨快訊 · {cat}",
                    "verify": "媒體快訊", "level": lvl, "time_str": tm_s, "ts_sort": ts_sort,
                    "is_watch": is_watch, "is_official": False, "url": f"https://news.cnyes.com/news/id/{nid}" if nid else ""
                })
    except Exception:
        pass

    items.sort(key=lambda x: (1 if x["is_watch"] else 0, 1 if x["level"] == "高" else 0, x["ts_sort"]), reverse=True)
    return items[:limit]

# ==========================================
# 2. 即時報價（含大盤即時成交額＋OTC 雙備援）、類股結構（含 T-1 標記）、廣度與美股
# ==========================================
def parse_mis_price(item, is_index=False):
    def to_f(val):
        try:
            s = str(val).replace(",", "").strip()
            return float(s) if s not in ["", "-", "--", "None"] else None
        except Exception:
            return None
    z_val = to_f(item.get("z"))
    if z_val and z_val > 0:
        return z_val
    if not is_index:
        b_val, a_val = to_f(str(item.get("b", "")).split("_")[0]), to_f(str(item.get("a", "")).split("_")[0])
        if b_val and a_val and b_val > 0 and a_val > 0: return round((b_val + a_val) / 2.0, 2)
        if b_val and b_val > 0: return b_val
        if a_val and a_val > 0: return a_val
    return None if is_index else to_f(item.get("y"))

def fetch_yahoo_v8_realtime(ticker_symbol, decimals=2):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker_symbol}?interval=1m&range=1d&includePrePost=true&_={int(time.time() * 1000)}"
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"}, timeout=5, verify=False)
        if r.status_code == 200:
            res = r.json().get("chart", {}).get("result", [])
            if res:
                meta = res[0].get("meta", {})
                ind = res[0].get("indicators", {}).get("quote", [{}])[0]
                closes = [x for x in ind.get("close", []) if x is not None]
                opens = [x for x in ind.get("open", []) if x is not None]
                highs = [x for x in ind.get("high", []) if x is not None]
                lows = [x for x in ind.get("low", []) if x is not None]
                p_now = float(meta.get("regularMarketPrice", closes[-1] if closes else 0.0))
                y_prev = float(meta.get("chartPreviousClose", meta.get("previousClose", p_now)))
                o_now = float(meta.get("regularMarketOpen", opens[0] if opens else p_now))
                h_now = float(meta.get("regularMarketDayHigh", max(highs) if highs else p_now))
                l_now = float(meta.get("regularMarketDayLow", min(lows) if lows else p_now))
                mkt_time = meta.get("regularMarketTime", int(time.time()))
                dt_obj = datetime.datetime.fromtimestamp(mkt_time, pytz.timezone("Asia/Taipei"))

                mkt_state = str(meta.get("marketState", "CLOSED")).upper()
                post_p, pre_p = meta.get("postMarketPrice", None), meta.get("preMarketPrice", None)
                ext_chg_pct, ext_label = None, ""
                if mkt_state in ["POST", "POSTPOST", "CLOSED"] and post_p is not None and float(post_p) > 0 and p_now > 0:
                    ext_chg_pct = round(((float(post_p) - p_now) / p_now) * 100.0, 2); ext_label = f"盤後 {ext_chg_pct:+.2f}%"
                elif mkt_state in ["PRE", "PREPRE"] and pre_p is not None and float(pre_p) > 0 and p_now > 0:
                    ext_chg_pct = round(((float(pre_p) - p_now) / p_now) * 100.0, 2); ext_label = f"盤前 {ext_chg_pct:+.2f}%"
                elif len(closes) > 1 and mkt_state != "REGULAR":
                    last_ext_p = float(closes[-1])
                    if abs(last_ext_p - p_now) / max(1.0, p_now) > 0.0005:
                        ext_chg_pct = round(((last_ext_p - p_now) / p_now) * 100.0, 2); ext_label = f"盤後 {ext_chg_pct:+.2f}%"

                if p_now > 0:
                    return {
                        "open": round(o_now, decimals), "close": round(p_now, decimals),
                        "high": round(max(h_now, p_now), decimals), "low": round(min(l_now, p_now), decimals),
                        "prev_close": round(y_prev, decimals),
                        "chg_pct": round(((p_now - y_prev) / y_prev) * 100, 2) if y_prev > 0 else 0.0,
                        "mkt_state": mkt_state, "ext_chg_pct": ext_chg_pct, "ext_label": ext_label,
                        "vol_lots": 0, "val_yi_live": 0.0, "time": dt_obj.strftime("%H:%M:%S"),
                        "date": dt_obj.strftime("%Y%m%d"), "date_iso": dt_obj.strftime("%Y-%m-%d"), "ts": mkt_time
                    }
    except Exception:
        pass
    return None

@st.cache_data(ttl=15, show_spinner=False)
def fetch_mis_realtime_batch(code_market_tuples):
    """解析 tse_t00.tw 盤中即時累計成交金額 (val_yi_live) ＋ 鉅亨網 OTC 雙備援"""
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://mis.twse.com.tw/stock/index.jsp", "Cache-Control": "no-cache"}
    rt_dict = {}
    bond_extra = [("00933B", "TWO"), ("00687B", "TWO")]
    all_pairs = list(dict.fromkeys(list(code_market_tuples) + CORE_PORTFOLIO_16 + bond_extra))
    queries = ["tse_t00.tw", "otc_o00.tw"] + [f"{'tse' if m == 'TW' else 'otc'}_{c}.tw" for c, m in all_pairs]
    for i in range(0, len(queries), 25):
        url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={'|'.join(queries[i:i + 25])}&json=1&delay=0&_={int(time.time() * 1000)}"
        try:
            r = requests.get(url, headers=headers, timeout=5, verify=False)
            if r.status_code == 200:
                for item in r.json().get("msgArray", []):
                    c_code = str(item.get("c", "")).strip()
                    p_now = parse_mis_price(item, is_index=(c_code in ["t00", "o00"]))
                    if not c_code or p_now is None: continue
                    def clean_f(k, dv):
                        try: return float(str(item.get(k, dv)).replace(",", ""))
                        except Exception: return dv
                    y_prev, o_now, h_now, l_now, v_raw = clean_f("y", p_now), clean_f("o", p_now), clean_f("h", p_now), clean_f("l", p_now), clean_f("v", 0.0)
                    d_raw = str(item.get("d", "")).strip()
                    d_iso = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}" if len(d_raw) == 8 else ""
                    val_yi_live = 0.0
                    if c_code == "t00" and v_raw > 0:
                        if v_raw > 1e9: val_yi_live = round(v_raw / 1e8, 1)
                        elif v_raw > 1e6: val_yi_live = round(v_raw / 1e5, 1)
                        else: val_yi_live = round(v_raw / 100.0, 1)
                    rt_dict[c_code] = {
                        "open": round(o_now, 2), "close": round(p_now, 2), "high": round(max(h_now, p_now), 2), "low": round(min(l_now, p_now), 2),
                        "prev_close": round(y_prev, 2), "chg_pct": round(((p_now - y_prev) / y_prev) * 100, 2) if y_prev > 0 else 0.0,
                        "vol_lots": int(v_raw), "val_yi_live": val_yi_live, "time": str(item.get("t", "")), "date": d_raw, "date_iso": d_iso
                    }
        except Exception:
            continue

    yv8_t00 = fetch_yahoo_v8_realtime("%5ETWII", decimals=2)
    if yv8_t00 and yv8_t00["close"] > 0:
        if "t00" not in rt_dict or yv8_t00.get("date_iso", "") > rt_dict["t00"].get("date_iso", ""):
            prev_val_yi = rt_dict.get("t00", {}).get("val_yi_live", 0.0)
            yv8_t00["val_yi_live"] = prev_val_yi
            rt_dict["t00"] = yv8_t00

    if "o00" not in rt_dict or rt_dict["o00"].get("close", 0) <= 0:
        yv8_otc = fetch_yahoo_v8_realtime("%5ETWOII", decimals=2)
        if yv8_otc and yv8_otc["close"] > 0:
            rt_dict["o00"] = yv8_otc
    if "o00" not in rt_dict or rt_dict["o00"].get("close", 0) <= 0:
        try:
            r_cn_otc = requests.get("https://ws.api.cnyes.com/ws/api/v1/quote/quotes/TWS:OTC01:INDEX", headers={"User-Agent": "Mozilla/5.0"}, timeout=4, verify=False)
            if r_cn_otc.status_code == 200:
                for it in r_cn_otc.json().get("data", []):
                    p_o = float(it.get("6", 0) or 0)
                    pct_o = float(it.get("56", 0) or 0)
                    prev_o = float(it.get("21", p_o) or p_o)
                    if p_o > 50:
                        rt_dict["o00"] = {
                            "open": p_o, "close": round(p_o, 2), "high": p_o, "low": p_o,
                            "prev_close": round(prev_o, 2), "chg_pct": round(pct_o, 2),
                            "vol_lots": 0, "val_yi_live": 0.0, "time": get_tw_now().strftime("%H:%M:%S"),
                            "date": get_tw_now().strftime("%Y%m%d"), "date_iso": get_tw_now().strftime("%Y-%m-%d")
                        }
                        break
        except Exception:
            pass

    fx_v8 = fetch_yahoo_v8_realtime("TWD=X", decimals=3)
    if fx_v8 and fx_v8["close"] > 10.0:
        rt_dict["USDTWD"] = fx_v8
    return rt_dict

@st.cache_data(ttl=15, show_spinner=False)
def fetch_mis_realtime_core16():
    return fetch_mis_realtime_batch(tuple(CORE_PORTFOLIO_16))

@st.cache_data(ttl=180, show_spinner=False)
def fetch_market_sector_indices() -> dict:
    """BFIAMU 全市場分母 ＋ 盤中 T-1 日期防呆"""
    headers = {"User-Agent": "Mozilla/5.0"}
    now_tw = get_tw_now()
    today_iso = now_tw.strftime("%Y-%m-%d")
    is_intraday = (now_tw.weekday() < 5) and (540 <= (now_tw.hour * 60 + now_tw.minute) < 815)

    out = {
        "elec_chg": None, "semi_chg": None, "fin_chg": None, "non_ef_chg": None,
        "elec_val_pct": None, "semi_val_pct": None, "fin_val_pct": None, "non_ef_val_pct": None,
        "date_iso": "", "bfiamu_date_iso": "", "is_t1_intraday": False
    }
    try:
        r = requests.get("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?type=IND&response=json", headers=headers, timeout=5, verify=False)
        if r.status_code == 200:
            j = r.json()
            out["date_iso"] = parse_roc_or_iso_date(j.get("date", ""))
            for tbl in j.get("tables", []):
                for row in tbl.get("data", []):
                    if len(row) < 5: continue
                    nm = str(row[0]).strip().replace(" ", "")
                    sign_raw = str(row[2]).strip()
                    pct_s = str(row[4]).replace(",", "").replace("%", "").replace("+", "").strip()
                    try:
                        val = float(pct_s)
                        if ("-" in sign_raw or "green" in sign_raw.lower()) and val > 0:
                            val = -val
                    except Exception:
                        continue
                    if nm in ["電子類指數", "電子工業類指數"]: out["elec_chg"] = round(val, 2)
                    elif nm in ["半導體類指數", "半導體業類指數"]: out["semi_chg"] = round(val, 2)
                    elif nm in ["金融保險類指數", "金融保險業類指數"]: out["fin_chg"] = round(val, 2)
                    elif ("未含金融電子" in nm) or ("非金電" in nm): out["non_ef_chg"] = round(val, 2)
    except Exception:
        pass

    try:
        r_bf = requests.get("https://www.twse.com.tw/rwd/zh/afterTrading/BFIAMU?response=json", headers=headers, timeout=5, verify=False)
        if r_bf.status_code == 200:
            j_bf = r_bf.json()
            out["bfiamu_date_iso"] = parse_roc_or_iso_date(j_bf.get("date", "")) or out["date_iso"]
            rows_bf = j_bf.get("data", []) or next((tb.get("data", []) for tb in j_bf.get("tables", []) if len(tb.get("data", [])) > 10), [])
            e_v = s_v = f_v = other_v = tot_explicit = 0.0
            tech_sub_kws = ("半導體", "電腦及週邊", "光電", "通信網路", "電子零組件", "電子通路", "資訊服務", "其他電子")
            for row in rows_bf:
                if len(row) < 3: continue
                nm = str(row[0]).strip().replace(" ", "")
                try:
                    amt = float(str(row[2]).replace(",", "").strip() or 0)
                except Exception:
                    continue
                if amt <= 0: continue
                if ("總計" in nm) or ("合計" in nm):
                    tot_explicit = amt
                elif nm in ["電子類指數", "電子工業類指數"]:
                    e_v = amt
                elif nm in ["金融保險類指數", "金融保險業類指數"]:
                    f_v = amt
                else:
                    if nm in ["半導體類指數", "半導體業類指數"]:
                        s_v = amt
                    if (not any(k in nm for k in tech_sub_kws)) and ("未含" not in nm):
                        other_v += amt
            tot_v = tot_explicit if tot_explicit > e_v else (e_v + f_v + other_v)
            if tot_v > 0 and e_v > 0:
                out["elec_val_pct"] = round((e_v / tot_v) * 100.0, 1)
                if s_v > 0: out["semi_val_pct"] = round((s_v / tot_v) * 100.0, 1)
                if f_v > 0: out["fin_val_pct"] = round((f_v / tot_v) * 100.0, 1)
                non_ef_v = max(0.0, tot_v - e_v - f_v)
                if non_ef_v > 0: out["non_ef_val_pct"] = round((non_ef_v / tot_v) * 100.0, 1)
    except Exception:
        pass

    ref_d = out["bfiamu_date_iso"] or out["date_iso"]
    out["is_t1_intraday"] = bool(is_intraday and ref_d and ref_d < today_iso)
    return out

@st.cache_data(ttl=180, show_spinner=False)
def fetch_market_prices_fast():
    """v65.5.2 修正：MI_INDEX 大盤統計資訊只抓『總計』列（與 FMTQIK 全市場成交金額口徑 100% 一致）"""
    headers = {"User-Agent": "Mozilla/5.0"}
    price_dict = {}
    twii_fmtqik = {"close": 0.0, "prev_close": 0.0, "chg_pct": 0.0, "date_iso": "", "val_yi": 0.0, "val_date_iso": "", "val_map": {}}
    track_etfs = {"0050", "00631L", "00400A", "00985B", "00933B", "00687B", "00713"}

    try:
        r_idx = requests.get("https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK", headers=headers, timeout=6, verify=False)
        if r_idx.status_code == 200 and len(r_idx.json()) > 0:
            rows_f = r_idx.json()
            val_map = {}
            for rf in rows_f:
                di = parse_roc_or_iso_date(rf.get("Date", ""))
                tv = float(str(rf.get("TradeValue", "0")).replace(",", "").strip() or 0)
                if di and tv > 0: val_map[di] = round(tv / 1e8, 1)
            last_row = rows_f[-1]
            idx_c = float(str(last_row.get("TAIEX", "0")).replace(",", ""))
            idx_chg = float(str(last_row.get("Change", "0")).replace(",", "").replace("+", ""))
            prev_idx = idx_c - idx_chg
            d_iso = parse_roc_or_iso_date(last_row.get("Date", ""))
            if idx_c > 0:
                twii_fmtqik = {
                    "close": round(idx_c, 2), "prev_close": round(prev_idx, 2),
                    "chg_pct": round((idx_chg / max(1.0, prev_idx)) * 100.0, 2),
                    "date_iso": d_iso, "val_yi": val_map.get(d_iso, 0.0), "val_date_iso": d_iso, "val_map": val_map
                }
    except Exception:
        pass

    mi_breadth = None
    try:
        r_mi = requests.get("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?type=MS&response=json", headers=headers, timeout=5, verify=False)
        if r_mi.status_code == 200:
            j_mi = r_mi.json()
            mi_date = parse_roc_or_iso_date(j_mi.get("date", ""))
            for tbl in j_mi.get("tables", []):
                t_title = str(tbl.get("title", ""))
                if "大盤統計資訊" in t_title:
                    tot_cand = 0.0
                    for row in tbl.get("data", []):
                        if len(row) >= 2:
                            r_lbl = str(row[0]).strip().replace(" ", "")
                            if ("總計" in r_lbl) or ("市場總計" in r_lbl):
                                try:
                                    v_yi = round(float(str(row[1]).replace(",", "").strip()) / 1e8, 1)
                                    if v_yi > tot_cand:
                                        tot_cand = v_yi
                                except Exception:
                                    pass
                    if tot_cand > 500 and mi_date >= twii_fmtqik.get("val_date_iso", ""):
                        twii_fmtqik["val_yi"] = tot_cand
                        twii_fmtqik["val_date_iso"] = mi_date
                        twii_fmtqik["val_map"][mi_date] = tot_cand
                if "漲跌證券數" in t_title:
                    u_cnt, u_lim, d_cnt, d_lim = 0, 0, 0, 0
                    for row in tbl.get("data", []):
                        lbl = str(row[0]).strip()
                        cell_stk = str(row[2] if len(row) >= 3 else row[1]).replace(",", "")
                        m = re.search(r"(\d+)\s*\(\s*(\d+)\s*\)", cell_stk)
                        if m:
                            if "上漲" in lbl: u_cnt, u_lim = int(m.group(1)), int(m.group(2))
                            elif "下跌" in lbl: d_cnt, d_lim = int(m.group(1)), int(m.group(2))
                    if (u_cnt + d_cnt) > 200:
                        mi_breadth = {"date_iso": mi_date, "up_cnt": u_cnt, "limit_up": u_lim, "dn_cnt": d_cnt, "limit_down": d_lim, "adv_ratio_pct": round((u_cnt / max(1, u_cnt + d_cnt)) * 100.0, 1)}
    except Exception:
        pass

    for url, mkt_code, c_k, n_k, p_k, v_k in [
        ("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "TW", "Code", "Name", "ClosingPrice", "TradeVolume"),
        ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes", "TWO", "SecuritiesCompanyCode", "CompanyName", "Close", "TradingShares")
    ]:
        try:
            r_m = requests.get(url, headers=headers, timeout=8, verify=False)
            if r_m.status_code == 200:
                for row in r_m.json():
                    code = str(row.get(c_k, row.get("Code", ""))).strip()
                    if (len(code) == 4 and code.isdigit()) or code in track_etfs:
                        try:
                            c_str = str(row.get(p_k, row.get("ClosingPrice", ""))).replace(",", "").strip()
                            if not c_str or c_str in ["-", "--", "N/A", ""]: continue
                            c_p = float(c_str)
                            chg_raw = str(row.get("Change", "0")).replace(",", "").replace("+", "").replace("X", "").replace(" ", "").strip()
                            try: chg_v = float(chg_raw)
                            except Exception: chg_v = 0.0
                            if "-" in str(row.get("Change", "")) and chg_v > 0: chg_v = -chg_v
                            prev_c = c_p - chg_v
                            v_str = str(row.get(v_k, row.get("TradeVolume", "0"))).replace(",", "").strip()
                            v_sh = float(v_str) if v_str.replace(".", "").isdigit() else 0.0
                            if c_p > 0:
                                price_dict[code] = {
                                    "name": str(row.get(n_k, row.get("Name", ""))).strip(), "close": c_p,
                                    "chg_pct": round((chg_v / prev_c) * 100, 2) if prev_c > 0 else 0.0,
                                    "vol_lots": int(v_sh // 1000), "vol_shares": v_sh, "market": mkt_code,
                                    "pe": np.nan, "cum_yoy": None, "fini_lots": 0, "sitc_lots": 0, "dealer_lots": 0, "inst_date": "",
                                    "sector": "", "tdcc_1000": None, "tdcc_400_delta": None, "tdcc_1000_delta": None,
                                    "day_trade_str": "N/A (交由淘金客聯網查核)"
                                }
                        except Exception:
                            continue
        except Exception:
            pass

    lim_up = sum(1 for c, i in price_dict.items() if len(c) == 4 and c.isdigit() and i["chg_pct"] >= 9.4)
    lim_dn = sum(1 for c, i in price_dict.items() if len(c) == 4 and c.isdigit() and i["chg_pct"] <= -9.4)
    up_cnt = sum(1 for c, i in price_dict.items() if len(c) == 4 and c.isdigit() and i["chg_pct"] > 0.0)
    dn_cnt = sum(1 for c, i in price_dict.items() if len(c) == 4 and c.isdigit() and i["chg_pct"] < 0.0)
    adv_ratio = round((up_cnt / max(1, up_cnt + dn_cnt)) * 100.0, 1)

    now_b = get_tw_now()
    today_b_iso = now_b.strftime("%Y-%m-%d")
    is_intraday_b = (now_b.weekday() < 5) and (540 <= (now_b.hour * 60 + now_b.minute) < 870)
    fmt_d_iso = twii_fmtqik.get("date_iso", "")

    breadth = {
        "limit_up": lim_up, "limit_down": lim_dn, "up_cnt": up_cnt, "dn_cnt": dn_cnt,
        "adv_ratio_pct": adv_ratio, "date_iso": fmt_d_iso,
        "is_stale_intraday": bool(is_intraday_b and (fmt_d_iso != today_b_iso)),
        "src": f"前日收盤({fmt_d_iso}・盤中未結算)" if (is_intraday_b and fmt_d_iso != today_b_iso) else "上市櫃收盤彙整"
    }

    if mi_breadth and (mi_breadth["limit_up"] > lim_up or abs(mi_breadth["adv_ratio_pct"] - adv_ratio) >= 12.0 or mi_breadth["date_iso"] == today_b_iso):
        is_mi_stale = bool(is_intraday_b and (mi_breadth["date_iso"] != today_b_iso))
        breadth = {
            "limit_up": mi_breadth["limit_up"], "limit_down": mi_breadth["limit_down"],
            "up_cnt": mi_breadth["up_cnt"], "dn_cnt": mi_breadth["dn_cnt"],
            "adv_ratio_pct": mi_breadth["adv_ratio_pct"], "date_iso": mi_breadth["date_iso"],
            "is_stale_intraday": is_mi_stale,
            "src": f"前日MI_INDEX({mi_breadth['date_iso']}・盤中未結算)" if is_mi_stale else f"證交所MI_INDEX即時({mi_breadth['date_iso']})"
        }
    return price_dict, twii_fmtqik, breadth

@st.cache_data(ttl=120, show_spinner=False)
def fetch_us_sectors_and_leaders():
    all_syms = ["%5EVIX", "%5ESOX", "%5ETNX", "ZN=F", "%5EGSPC", "%5EIXIC", "%5EDJI", "NQ=F", "ES=F", "SGOV", "HYG", "LQD"]
    for etf_sym, _, leaders in US_SECTOR_DEFINITIONS:
        all_syms.append(etf_sym)
        for l_sym, _ in leaders:
            if l_sym not in all_syms: all_syms.append(l_sym)
    quotes_map = {}
    with ThreadPoolExecutor(max_workers=14) as executor:
        fut_map = {executor.submit(fetch_yahoo_v8_realtime, sym, 3): sym for sym in all_syms}
        for fut in as_completed(fut_map):
            res_q = fut.result()
            if res_q: quotes_map[fut_map[fut]] = res_q

    tnx_q = quotes_map.get("%5ETNX", {})
    tnx_raw = tnx_q.get("close", 4.92)
    tnx_val = round(tnx_raw / 10.0, 2) if tnx_raw > 15.0 else round(tnx_raw, 2)
    tnx_chg = tnx_q.get("chg_pct", 0.0)

    hyg_chg = quotes_map.get("HYG", {}).get("chg_pct", 0.0)
    lqd_chg = quotes_map.get("LQD", {}).get("chg_pct", 0.0)
    spread_diff = round(hyg_chg - lqd_chg, 2)
    credit_spread_alert = bool((hyg_chg <= -0.8) or (spread_diff <= -0.6 and tnx_chg < -1.0))
    credit_spread_str = f"🚨 信用利差擴大警戒 (HYG {hyg_chg:+.2f}% vs LQD {lqd_chg:+.2f}%)" if credit_spread_alert else f"✅ 信用利差穩定 (HYG {hyg_chg:+.2f}% / LQD {lqd_chg:+.2f}%)"

    holiday_info = get_us_market_holiday_status()
    m_state = quotes_map.get("TSM", {}).get("mkt_state", "CLOSED")
    nq_chg = quotes_map.get("NQ=F", {}).get("chg_pct", 0.0)
    es_q = quotes_map.get("ES=F", {})
    es_chg, es_close = es_q.get("chg_pct", 0.0), es_q.get("close", 0.0)

    if holiday_info["is_holiday"]:
        us_session_tag = f"🇺🇸【美股{holiday_info['holiday_name']}休市・僅期貨薄量 (NQ {nq_chg:+.2f}% / ES {es_chg:+.2f}%)】"
    elif holiday_info["is_early_close"]:
        us_session_tag = f"⏰【美股提前收盤日・NQ {nq_chg:+.2f}% / ES {es_chg:+.2f}%】"
    elif m_state == "REGULAR":
        us_session_tag = "🟢【美股盤中即時交易中】"
    elif m_state in ["PRE", "PREPRE"]:
        us_session_tag = f"🌅【美股收盤＋盤前電子盤 (NQ {nq_chg:+.2f}% / ES {es_chg:+.2f}%)】"
    else:
        us_session_tag = f"🏁【美股正規收盤 ＋ 🌙盤後電子盤 (NQ {nq_chg:+.2f}% / ES {es_chg:+.2f}%)】"

    sector_list = []
    for etf_sym, sec_name, leaders in US_SECTOR_DEFINITIONS:
        eq = quotes_map.get(etf_sym, {})
        sec_chg = eq.get("chg_pct", 0.0)
        ext_lbl = f"({eq['ext_label']})" if eq.get("ext_label") else ""
        leader_strs = []
        for l_sym, l_name in leaders:
            lq = quotes_map.get(l_sym, {})
            l_chg = lq.get("chg_pct", 0.0)
            l_ext = f"[{lq['ext_label']}]" if lq.get("ext_label") else ""
            leader_strs.append((l_chg, f"{l_name}({l_sym}) {l_chg:+.2f}%{l_ext}"))
        leader_strs.sort(key=lambda x: x[0], reverse=True)
        sector_list.append({"etf": etf_sym, "name": sec_name, "chg_pct": sec_chg, "summary": f"<b>{sec_name}({etf_sym} {sec_chg:+.2f}%{ext_lbl})</b> ➔ 指標股：{'、'.join([s for _, s in leader_strs[:3]])}"})
    sector_list.sort(key=lambda x: x["chg_pct"], reverse=True)
    return {
        "session_tag": us_session_tag, "holiday_info": holiday_info, "quotes": quotes_map,
        "tnx_val": tnx_val, "tnx_chg": tnx_chg,
        "tnx_date_iso": tnx_q.get("date_iso", ""), "tnx_time": tnx_q.get("time", ""),
        "zn_chg": quotes_map.get("ZN=F", {}).get("chg_pct", None),
        "nq_chg": nq_chg, "es_chg": es_chg, "es_close": es_close,
        "hyg_chg": hyg_chg, "lqd_chg": lqd_chg, "credit_spread_alert": credit_spread_alert, "credit_spread_str": credit_spread_str,
        "top_up_sectors": [x["summary"] for x in sector_list[:3]],
        "bot_dn_sectors": [x["summary"] for x in sorted(sector_list, key=lambda x: x["chg_pct"])[:2]]
    }

# ==========================================
# 3. 夜盤 4 時段路由 ＋ 特定法人 ＋ Max OI ＋ 新版上櫃法人 API ＋ 融資 T-1
# ==========================================
def classify_night_session_window(now_tw) -> tuple[str, str]:
    wd = now_tw.weekday()
    t_min = now_tw.hour * 60 + now_tw.minute
    if (wd <= 4 and t_min >= 900) or (1 <= wd <= 5 and t_min < 300):
        open_d = now_tw.date() if t_min >= 900 else (now_tw.date() - datetime.timedelta(days=1))
        return "NIGHT_LIVE", open_d.strftime("%Y-%m-%d")
    if wd <= 4 and 300 <= t_min < 525:
        return "PRE_MARKET", now_tw.strftime("%Y-%m-%d")
    if wd <= 4 and 525 <= t_min < 900:
        return "DAY_REFLECTED", now_tw.strftime("%Y-%m-%d")
    return "WEEKEND", now_tw.strftime("%Y-%m-%d")

def _fetch_taifex_top_traders_and_max_oi(now_tw, headers: dict) -> dict:
    out = {
        "top5_spec_net": None, "top10_spec_net": None, "top_spec_all_10": None, "top_spec_date": "", "top_spec_valid": False,
        "max_oi_call_strike": None, "max_oi_call_oi": 0, "max_oi_put_strike": None, "max_oi_put_oi": 0,
        "max_oi_contract": "", "max_oi_valid": False
    }
    def _num(v):
        try: return int(round(float(str(v).replace(",", "").strip())))
        except Exception: return 0
    def _paren_num(s):
        m = re.search(r"\(([-+]?[\d,]+)\)", str(s))
        return _num(m.group(1)) if m else 0

    try:
        r_lt = requests.post(
            "https://www.taifex.com.tw/cht/3/largeTraderFutDown",
            data={"queryStartDate": (now_tw - datetime.timedelta(days=10)).strftime("%Y/%m/%d"), "queryEndDate": now_tw.strftime("%Y/%m/%d")},
            headers=headers, timeout=6, verify=False
        )
        if r_lt.status_code == 200 and len(r_lt.content) > 200:
            df_lt = pd.read_csv(io.StringIO(r_lt.content.decode("cp950", errors="ignore")))
            df_lt.columns = [str(c).strip() for c in df_lt.columns]
            if len(df_lt.columns) >= 8:
                tx_df = df_lt[df_lt.iloc[:, 1].astype(str).str.contains("臺股期貨|台股期貨|TX", na=False) & (~df_lt.iloc[:, 1].astype(str).str.contains("小型|微型", na=False))]
                if not tx_df.empty:
                    ld_lt = sorted(tx_df.iloc[:, 0].astype(str).str.strip().unique())[-1]
                    sub = tx_df[tx_df.iloc[:, 0].astype(str).str.strip() == ld_lt]
                    b5_col = next((c for c in df_lt.columns if "前五大" in c and "買方" in c and "部位" in c), df_lt.columns[3])
                    b10_col = next((c for c in df_lt.columns if "前十大" in c and "買方" in c and "部位" in c), df_lt.columns[5])
                    s5_col = next((c for c in df_lt.columns if "前五大" in c and "賣方" in c and "部位" in c), df_lt.columns[7] if len(df_lt.columns) > 7 else df_lt.columns[4])
                    s10_col = next((c for c in df_lt.columns if "前十大" in c and "賣方" in c and "部位" in c), df_lt.columns[9] if len(df_lt.columns) > 9 else df_lt.columns[6])
                    near_rows = sub[~sub.iloc[:, 2].astype(str).str.contains("999999|所有", na=False)].sort_values(by=df_lt.columns[2])
                    all_rows = sub[sub.iloc[:, 2].astype(str).str.contains("999999|所有", na=False)]
                    if not near_rows.empty:
                        rn = near_rows.iloc[0]
                        b5, s5, b10, s10 = _paren_num(rn[b5_col]), _paren_num(rn[s5_col]), _paren_num(rn[b10_col]), _paren_num(rn[s10_col])
                        if any(x > 0 for x in [b5, s5, b10, s10]):
                            out["top5_spec_net"], out["top10_spec_net"], out["top_spec_date"], out["top_spec_valid"] = b5 - s5, b10 - s10, ld_lt, True
                    if not all_rows.empty:
                        ra = all_rows.iloc[0]
                        b10a, s10a = _paren_num(ra[b10_col]), _paren_num(ra[s10_col])
                        if b10a > 0 or s10a > 0: out["top_spec_all_10"] = b10a - s10a
    except Exception:
        pass

    try:
        r_opt = requests.get("https://openapi.taifex.com.tw/v1/DailyMarketReportOpt", headers=headers, timeout=8, verify=False)
        if r_opt.status_code == 200 and isinstance(r_opt.json(), list):
            by_cm = {}
            for row in r_opt.json():
                if str(row.get("Contract", "")).strip() != "TXO": continue
                sess = str(row.get("TradingSession", "")).strip()
                if sess not in ["一般", "Regular", ""]: continue
                cm, cp, oi = str(row.get("ContractMonth(Week)", "")).strip(), str(row.get("Call/Put", "")).strip(), _num(row.get("OpenInterest", 0))
                try: strike = int(round(float(str(row.get("StrikePrice", "0")).replace(",", "").strip())))
                except Exception: strike = 0
                if cm and oi > 0 and strike > 5000:
                    by_cm.setdefault(cm, {"tot": 0, "C": {}, "P": {}})
                    by_cm[cm]["tot"] += oi
                    side = "C" if ("Call" in cp or "買" in cp) else ("P" if ("Put" in cp or "賣" in cp) else "")
                    if side: by_cm[cm][side][strike] = by_cm[cm][side].get(strike, 0) + oi
            if by_cm:
                best_cm = max(by_cm.keys(), key=lambda k: by_cm[k]["tot"])
                c_map, p_map = by_cm[best_cm]["C"], by_cm[best_cm]["P"]
                if c_map and p_map:
                    c_max_k, p_max_k = max(c_map.keys(), key=lambda k: c_map[k]), max(p_map.keys(), key=lambda k: p_map[k])
                    out["max_oi_call_strike"], out["max_oi_call_oi"] = c_max_k, c_map[c_max_k]
                    out["max_oi_put_strike"], out["max_oi_put_oi"] = p_max_k, p_map[p_max_k]
                    out["max_oi_contract"], out["max_oi_valid"] = best_cm, True
    except Exception:
        pass
    return out

def _parse_tpex_3insti_rows(rows) -> dict:
    """共用解析櫃買三大法人買賣金額彙總表（相容新版 tables[0].data 與舊版 aaData）"""
    parsed = {"otc_fini_yi": 0.0, "otc_sitc_yi": 0.0, "otc_dealer_yi": 0.0, "otc_total_yi": 0.0, "ok": False}
    f_exact, f_fallback = None, None
    for row in rows or []:
        if not isinstance(row, (list, tuple)) or len(row) < 4:
            continue
        nm = str(row[0]).strip().replace(" ", "")
        try:
            val_yi = round(float(str(row[3]).replace(",", "").strip()) / 1e8, 2)
        except Exception:
            continue
        if ("外資" in nm) and ("合計" in nm):
            f_exact = val_yi
        elif ("外資" in nm) and ("不含" in nm) and (f_fallback is None):
            f_fallback = val_yi
        elif nm == "投信" or ("投信" in nm):
            parsed["otc_sitc_yi"] = val_yi
        elif ("自營" in nm) and ("合計" in nm):
            parsed["otc_dealer_yi"] = val_yi
        elif "三大法人合計" in nm:
            parsed["otc_total_yi"] = val_yi
    if f_exact is not None:
        parsed["otc_fini_yi"] = f_exact
    elif f_fallback is not None:
        parsed["otc_fini_yi"] = f_fallback
    if parsed["otc_total_yi"] != 0 or parsed["otc_fini_yi"] != 0 or parsed["otc_sitc_yi"] != 0:
        if parsed["otc_total_yi"] == 0:
            parsed["otc_total_yi"] = round(parsed["otc_fini_yi"] + parsed["otc_sitc_yi"] + parsed["otc_dealer_yi"], 2)
        parsed["ok"] = True
    return parsed

@st.cache_data(ttl=120, show_spinner=False)
def fetch_auto_derivatives_and_margin_v63(twii_now: float, twii_date_iso: str):
    headers = {"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"}
    now_tw = get_tw_now()
    night_window, night_open_iso = classify_night_session_window(now_tw)

    res = {
        "fini_tx_oi": 0, "fini_tx_oi_delta": 0, "fini_tx_chg": 0,
        "sitc_tx_oi": 0, "sitc_tx_chg": 0, "dealer_tx_oi": 0, "dealer_tx_chg": 0, "real_fini_oi": 0,
        "fini_mtx_oi": 0, "fini_mtx_chg": 0, "sitc_mtx_oi": 0, "sitc_mtx_chg": 0,
        "dealer_mtx_oi": 0, "dealer_mtx_chg": 0, "retail_mtx_oi": 0, "retail_mtx_chg": 0,
        "consec_cover_days": 0, "cover_3d_sum": 0, "fut_src": "自動讀取中", "fut_date": "",
        "tx_close": 0.0, "basis_pts": 0.0, "basis_valid": False, "basis_src": "待對日同步",
        "night_valid": False, "night_tx_close": 0.0, "night_tx_chg": 0.0, "night_tx_chg_pct": 0.0,
        "night_tx_time": "", "night_src": "", "night_is_live_mis": False, "night_nq_chg": None,
        "night_is_stale": False, "night_window": night_window,
        "pc_ratio": 80.0, "warrant_hedge_yi": 0.0, "twse_date": "",
        "spot_fini_yi": 0.0, "spot_sitc_yi": 0.0, "spot_dealer_self_yi": 0.0, "spot_total_yi": 0.0,
        "spot_fini_consec": 0, "spot_fini_consec_sum": 0.0, "spot_fini_5d_sum": 0.0, "spot_valid": False,
        "otc_spot_valid": False, "otc_fini_yi": 0.0, "otc_sitc_yi": 0.0, "otc_dealer_yi": 0.0, "otc_total_yi": 0.0,
        "margin_balance_yi": 0.0, "margin_chg_yi": 0.0, "margin_2d_chg_yi": 0.0, "margin_2d_pct": 0.0,
        "margin_30d_dd_pct": 0.0, "margin_src": "自動讀取中", "margin_date": "", "margin_is_t1": False,
        "top5_spec_net": None, "top10_spec_net": None, "top_spec_all_10": None, "top_spec_date": "", "top_spec_valid": False,
        "max_oi_call_strike": None, "max_oi_call_oi": 0, "max_oi_put_strike": None, "max_oi_put_oi": 0,
        "max_oi_contract": "", "max_oi_valid": False
    }

    pcr_ok = False
    try:
        r_p = requests.get("https://openapi.taifex.com.tw/v1/PutCallRatio", headers=headers, timeout=5, verify=False)
        if r_p.status_code == 200 and len(r_p.json()) > 0:
            lr = r_p.json()[-1]
            for k in ["PutCallOpenInterestRatio", "PutCallOpenInterestRatio%", "PutCallRatio"]:
                if k in lr and str(lr[k]).strip():
                    v = float(str(lr[k]).replace(",", "").strip())
                    if 10.0 <= v <= 250.0: res["pc_ratio"] = round(v, 1); pcr_ok = True; break
    except Exception:
        pass
    if not pcr_ok:
        try:
            r_pc = requests.post("https://www.taifex.com.tw/cht/3/pcRatioDown", data={"queryStartDate": (now_tw - datetime.timedelta(days=12)).strftime("%Y/%m/%d"), "queryEndDate": now_tw.strftime("%Y/%m/%d")}, headers=headers, timeout=5, verify=False)
            if r_pc.status_code == 200 and len(r_pc.content) > 50:
                lines = [ln.strip().rstrip(",") for ln in r_pc.content.decode("cp950", errors="ignore").splitlines() if re.match(r"^\d{4}/\d{1,2}/\d{1,2}", ln.strip())]
                if lines:
                    lines.sort(key=lambda s: s.split(",")[0])
                    parts = [p.strip() for p in lines[-1].split(",") if p.strip()]
                    if len(parts) >= 7:
                        v = float(parts[6].replace("%", ""))
                        if 10.0 <= v <= 250.0: res["pc_ratio"] = round(v, 1)
        except Exception:
            pass

    cand_dates = []
    for d_back in range(0, 32):
        chk_dt = now_tw - datetime.timedelta(days=d_back)
        if chk_dt.weekday() < 5: cand_dates.append(chk_dt.strftime("%Y%m%d"))
        if len(cand_dates) >= 20: break

    def _fetch_bfi_one(chk_d):
        try:
            r_bfi = requests.get(f"https://www.twse.com.tw/rwd/zh/fund/BFI82U?dayDate={chk_d}&type=day&response=json", headers=headers, timeout=4.0, verify=False)
            if r_bfi.status_code == 200 and len(r_bfi.json().get("data", [])) >= 4:
                f_yi = s_yi = ds_yi = dh_yi = tot_yi = 0.0
                for row in r_bfi.json()["data"]:
                    nm = str(row[0]).strip()
                    val_yi = float(str(row[3]).replace(",", "").strip()) / 1e8
                    if "外資" in nm: f_yi += val_yi
                    elif "投信" in nm: s_yi += val_yi
                    elif "自行買賣" in nm: ds_yi += val_yi
                    elif "避險" in nm: dh_yi += val_yi
                    elif "合計" in nm: tot_yi = val_yi
                return (chk_d, round(f_yi, 2), round(s_yi, 2), round(ds_yi, 2), round(dh_yi, 2), round(tot_yi if tot_yi != 0 else (f_yi + s_yi + ds_yi + dh_yi), 2))
        except Exception:
            pass
        return None

    spot_days_full = []
    with ThreadPoolExecutor(max_workers=8) as ex_b:
        for fut in as_completed([ex_b.submit(_fetch_bfi_one, d) for d in cand_dates]):
            r_one = fut.result()
            if r_one: spot_days_full.append(r_one)

    if spot_days_full:
        spot_days_full.sort(key=lambda x: x[0], reverse=True)
        d0, f0, s0, ds0, dh0, t0 = spot_days_full[0]
        res["twse_date"], res["spot_valid"] = d0, True
        res["spot_fini_yi"], res["spot_sitc_yi"], res["spot_dealer_self_yi"], res["warrant_hedge_yi"], res["spot_total_yi"] = f0, s0, ds0, dh0, t0
        first_sign = 1 if f0 > 0 else (-1 if f0 < 0 else 0)
        consec_sp, consec_sum = 0, 0.0
        for _, fv, _, _, _, _ in spot_days_full:
            if (first_sign > 0 and fv > 0) or (first_sign < 0 and fv < 0):
                consec_sp += first_sign; consec_sum += fv
            else:
                break
        res["spot_fini_consec"], res["spot_fini_consec_sum"] = consec_sp, round(consec_sum, 1)
        res["spot_fini_5d_sum"] = round(sum(x[1] for x in spot_days_full[:5]), 1)

    # v65.5.2 修復：串接櫃買中心新版 JSON API (www/zh-tw/insti/summary) 並保留舊版備援
    for d_back in range(0, 5):
        chk_dt = now_tw - datetime.timedelta(days=d_back)
        if chk_dt.weekday() >= 5: continue
        ad_d = chk_dt.strftime("%Y/%m/%d")
        roc_d = f"{chk_dt.year - 1911}/{chk_dt.month:02d}/{chk_dt.day:02d}"
        try:
            r_new = requests.post(
                "https://www.tpex.org.tw/www/zh-tw/insti/summary",
                data={"type": "Daily", "date": ad_d, "response": "json"},
                headers=headers, timeout=4.5, verify=False
            )
            if r_new.status_code == 200:
                j_new = r_new.json()
                tbls = j_new.get("tables", [])
                rows_new = tbls[0].get("data", []) if (tbls and isinstance(tbls[0], dict)) else j_new.get("data", [])
                p_otc = _parse_tpex_3insti_rows(rows_new)
                if p_otc["ok"]:
                    res["otc_fini_yi"], res["otc_sitc_yi"], res["otc_dealer_yi"], res["otc_total_yi"] = p_otc["otc_fini_yi"], p_otc["otc_sitc_yi"], p_otc["otc_dealer_yi"], p_otc["otc_total_yi"]
                    res["otc_spot_valid"] = True
                    break
        except Exception:
            pass
        try:
            r_otc = requests.get(f"https://www.tpex.org.tw/web/stock/3insti/3insti_summary/3itrdsum_result.php?l=zh-tw&t=D&d={roc_d}&o=json", headers=headers, timeout=4, verify=False)
            if r_otc.status_code == 200 and r_otc.json().get("aaData"):
                p_otc = _parse_tpex_3insti_rows(r_otc.json()["aaData"])
                if p_otc["ok"]:
                    res["otc_fini_yi"], res["otc_sitc_yi"], res["otc_dealer_yi"], res["otc_total_yi"] = p_otc["otc_fini_yi"], p_otc["otc_sitc_yi"], p_otc["otc_dealer_yi"], p_otc["otc_total_yi"]
                    res["otc_spot_valid"] = True
                    break
        except Exception:
            continue

    fut_ok = False
    try:
        r_fut = requests.post("https://www.taifex.com.tw/cht/3/futContractsDateDown", data={"queryStartDate": (now_tw - datetime.timedelta(days=14)).strftime("%Y/%m/%d"), "queryEndDate": now_tw.strftime("%Y/%m/%d")}, headers=headers, timeout=6, verify=False)
        if r_fut.status_code == 200 and len(r_fut.content) > 200:
            df_f = pd.read_csv(io.StringIO(r_fut.content.decode("cp950", errors="ignore")))
            df_f.columns = [str(c).strip() for c in df_f.columns]
            if len(df_f.columns) >= 14:
                dates = sorted(df_f.iloc[:, 0].dropna().astype(str).str.strip().unique())
                if dates:
                    latest_d = dates[-1]
                    oi_net_col = next((c for c in df_f.columns if "未平倉" in c and "口數" in c and "淨額" in c), None)
                    oi_l_col = next((c for c in df_f.columns if "多方" in c and "未平倉" in c and "口數" in c), None)
                    oi_s_col = next((c for c in df_f.columns if "空方" in c and "未平倉" in c and "口數" in c), None)
                    tr_net_col = next((c for c in df_f.columns if "交易" in c and "口數" in c and "淨額" in c), None)
                    def _to_i(v):
                        try: return int(float(str(v).replace(",", "").strip()))
                        except Exception: return 0
                    daily_fini_ois = []
                    for d_cur in dates:
                        for _, row in df_f[df_f.iloc[:, 0].astype(str).str.strip() == d_cur].iterrows():
                            pn, ident = str(row.iloc[1]).strip(), str(row.iloc[2]).strip()
                            tr = _to_i(row[tr_net_col]) if tr_net_col else _to_i(row.iloc[7])
                            oi = _to_i(row[oi_net_col]) if oi_net_col else ((_to_i(row[oi_l_col]) - _to_i(row[oi_s_col])) if (oi_l_col and oi_s_col) else _to_i(row.iloc[13]))
                            if ("臺股期貨" in pn or "台股期貨" in pn) and ("小型" not in pn) and ("微型" not in pn):
                                if "外資" in ident:
                                    daily_fini_ois.append(oi)
                                    if d_cur == latest_d: res["fini_tx_chg"], res["fini_tx_oi"] = tr, oi
                                elif "投信" in ident and d_cur == latest_d: res["sitc_tx_chg"], res["sitc_tx_oi"] = tr, oi
                                elif "自營" in ident and d_cur == latest_d: res["dealer_tx_chg"], res["dealer_tx_oi"] = tr, oi
                            elif ("小型臺指" in pn or "小型台指" in pn) and d_cur == latest_d:
                                if "外資" in ident: res["fini_mtx_chg"], res["fini_mtx_oi"] = tr, oi
                                elif "投信" in ident: res["sitc_mtx_chg"], res["sitc_mtx_oi"] = tr, oi
                                elif "自營" in ident: res["dealer_mtx_chg"], res["dealer_mtx_oi"] = tr, oi
                    if daily_fini_ois and res["fini_tx_oi"] != 0:
                        oi_deltas = [daily_fini_ois[i] - daily_fini_ois[i - 1] for i in range(1, len(daily_fini_ois))]
                        res["fini_tx_oi_delta"] = oi_deltas[-1] if oi_deltas else res["fini_tx_chg"]
                        consec = 0
                        for dv in reversed(oi_deltas):
                            if dv > 0: consec += 1
                            else: break
                        res["consec_cover_days"], res["cover_3d_sum"] = consec, int(sum(oi_deltas[-3:])) if oi_deltas else 0
                        res["real_fini_oi"] = res["fini_tx_oi"] + res["sitc_tx_oi"]
                        res["retail_mtx_oi"] = -(res["fini_mtx_oi"] + res["sitc_mtx_oi"] + res["dealer_mtx_oi"])
                        res["retail_mtx_chg"] = -(res["fini_mtx_chg"] + res["sitc_mtx_chg"] + res["dealer_mtx_chg"])
                        res["fut_date"], res["fut_src"], fut_ok = latest_d, f"期交所直連({latest_d})", True
    except Exception:
        pass

    if not fut_ok:
        try:
            st_d = (now_tw - datetime.timedelta(days=20)).strftime("%Y-%m-%d")
            r_fm = requests.get(f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanFuturesInstitutionalInvestors&data_id=TX&start_date={st_d}", timeout=5, verify=False)
            if r_fm.status_code == 200 and r_fm.json().get("data"):
                df_fm = pd.DataFrame(r_fm.json()["data"])
                df_fini = df_fm[df_fm["institutional_investors"].astype(str).str.contains("外資|Foreign", case=False, na=False)].sort_values("date")
                df_sitc = df_fm[df_fm["institutional_investors"].astype(str).str.contains("投信|Investment_Trust", case=False, na=False)].sort_values("date")
                df_dlr = df_fm[df_fm["institutional_investors"].astype(str).str.contains("自營|Dealer", case=False, na=False)].sort_values("date")
                if not df_fini.empty:
                    ois = (df_fini["long_open_interest_balance_volume"].astype(float) - df_fini["short_open_interest_balance_volume"].astype(float)).values
                    trs = (df_fini["long_deal_volume"].astype(float) - df_fini["short_deal_volume"].astype(float)).values
                    res["fini_tx_oi"], res["fini_tx_chg"] = int(round(ois[-1])), int(round(trs[-1]))
                    oi_deltas = [int(round(ois[i] - ois[i - 1])) for i in range(1, len(ois))]
                    res["fini_tx_oi_delta"] = oi_deltas[-1] if oi_deltas else res["fini_tx_chg"]
                    consec = 0
                    for dv in reversed(oi_deltas):
                        if dv > 0: consec += 1
                        else: break
                    res["consec_cover_days"], res["cover_3d_sum"] = consec, int(sum(oi_deltas[-3:])) if oi_deltas else 0
                    res["fut_date"], res["fut_src"], fut_ok = str(df_fini["date"].iloc[-1]), f"FinMind備援({df_fini['date'].iloc[-1]})", True
                if not df_sitc.empty:
                    res["sitc_tx_oi"] = int(round(float(df_sitc["long_open_interest_balance_volume"].iloc[-1]) - float(df_sitc["short_open_interest_balance_volume"].iloc[-1])))
                    res["sitc_tx_chg"] = int(round(float(df_sitc["long_deal_volume"].iloc[-1]) - float(df_sitc["short_deal_volume"].iloc[-1])))
                if not df_dlr.empty:
                    res["dealer_tx_oi"] = int(round(float(df_dlr["long_open_interest_balance_volume"].iloc[-1]) - float(df_dlr["short_open_interest_balance_volume"].iloc[-1])))
                    res["dealer_tx_chg"] = int(round(float(df_dlr["long_deal_volume"].iloc[-1]) - float(df_dlr["short_deal_volume"].iloc[-1])))
                res["real_fini_oi"] = res["fini_tx_oi"] + res["sitc_tx_oi"]
                try:
                    r_mtx = requests.get(f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanFuturesInstitutionalInvestors&data_id=MTX&start_date={st_d}", timeout=5, verify=False)
                    if r_mtx.status_code == 200 and r_mtx.json().get("data"):
                        df_mx = pd.DataFrame(r_mtx.json()["data"])
                        ld_mx = str(df_mx["date"].max())
                        for _, r_m in df_mx[df_mx["date"] == ld_mx].iterrows():
                            inv_s = str(r_m.get("institutional_investors", ""))
                            oi_m = int(round(float(r_m.get("long_open_interest_balance_volume", 0)) - float(r_m.get("short_open_interest_balance_volume", 0))))
                            tr_m = int(round(float(r_m.get("long_deal_volume", 0)) - float(r_m.get("short_deal_volume", 0))))
                            if ("外資" in inv_s) or ("Foreign" in inv_s): res["fini_mtx_oi"], res["fini_mtx_chg"] = oi_m, tr_m
                            elif ("投信" in inv_s) or ("Investment_Trust" in inv_s): res["sitc_mtx_oi"], res["sitc_mtx_chg"] = oi_m, tr_m
                            elif ("自營" in inv_s) or ("Dealer" in inv_s): res["dealer_mtx_oi"], res["dealer_mtx_chg"] = oi_m, tr_m
                        res["retail_mtx_oi"] = -(res["fini_mtx_oi"] + res["sitc_mtx_oi"] + res["dealer_mtx_oi"])
                        res["retail_mtx_chg"] = -(res["fini_mtx_chg"] + res["sitc_mtx_chg"] + res["dealer_mtx_chg"])
                except Exception:
                    pass
        except Exception:
            pass

    res.update(_fetch_taifex_top_traders_and_max_oi(now_tw, headers))

    tx_ok = False
    try:
        r_mis = requests.post(
            "https://mis.taifex.com.tw/futures/api/getQuoteList",
            json={"MarketType": "0", "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"},
            headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}, timeout=4, verify=False
        )
        if r_mis.status_code == 200:
            q_list = r_mis.json().get("RtData", {}).get("QuoteList", [])
            near_rows = [
                q for q in q_list
                if str(q.get("SymbolID", "")).strip().startswith("TXF")
                and ("-" not in str(q.get("SymbolID", ""))) and ("/" not in str(q.get("SymbolID", "")))
                and ("現貨" not in str(q.get("DispCName", "")))
                and str(q.get("CLastPrice", "")).replace(",", "").replace(".", "").isdigit()
                and float(str(q.get("CLastPrice", "0")).replace(",", "")) > 5000
            ]
            if near_rows:
                c_tx = float(str(near_rows[0]["CLastPrice"]).replace(",", ""))
                q_date_iso = parse_roc_or_iso_date(near_rows[0].get("CDate", ""))
                if not q_date_iso or q_date_iso == twii_date_iso:
                    res["tx_close"], res["basis_pts"], res["basis_valid"], res["basis_src"], tx_ok = c_tx, round(c_tx - twii_now, 0), True, f"期交所MIS即時({q_date_iso or twii_date_iso})", True
    except Exception:
        pass

    if not tx_ok:
        try:
            st_d = (now_tw - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
            r_tx2 = requests.get(f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanFuturesDaily&data_id=TX&start_date={st_d}", timeout=5, verify=False)
            if r_tx2.status_code == 200 and r_tx2.json().get("data"):
                df_t = pd.DataFrame(r_tx2.json()["data"])
                df_t = df_t[(df_t["trading_session"] == "position") & (df_t["contract_date"].astype(str).str.len() == 6)]
                if not df_t.empty:
                    latest_d = str(df_t["date"].max())
                    if latest_d == twii_date_iso:
                        c_tx = float(df_t[df_t["date"] == latest_d].sort_values("contract_date")["close"].iloc[0])
                        if c_tx > 5000:
                            res["tx_close"], res["basis_pts"], res["basis_valid"], res["basis_src"], tx_ok = c_tx, round(c_tx - twii_now, 0), True, f"FinMind({latest_d})", True
        except Exception:
            pass
    if not tx_ok:
        res["basis_src"] = f"跨日待盤後同步(現貨{twii_date_iso})"

    if night_window == "NIGHT_LIVE":
        live_hit = False
        open_dt_tw = pytz.timezone("Asia/Taipei").localize(datetime.datetime.strptime(f"{night_open_iso} 15:00:00", "%Y-%m-%d %H:%M:%S"))
        open_ts = int(open_dt_tw.timestamp())

        try:
            r_cn = requests.get("https://ws.api.cnyes.com/ws/api/v1/quote/quotes/TWF:TXFA:FUTURES,TWF:TXF:FUTURES", headers={"User-Agent": "Mozilla/5.0"}, timeout=4, verify=False)
            if r_cn.status_code == 200:
                for it in r_cn.json().get("data", []):
                    p_c = float(it.get("6", 0) or 0)
                    ts_c = int(it.get("200007", 0) or 0)
                    if p_c > 5000 and ts_c >= open_ts:
                        chg_c = float(it.get("11", 0) or 0)
                        pct_c = float(it.get("56", 0) or 0)
                        dt_c = datetime.datetime.fromtimestamp(ts_c, pytz.timezone("Asia/Taipei")).strftime("%Y-%m-%d %H:%M")
                        res["night_valid"], res["night_is_live_mis"], live_hit = True, True, True
                        res["night_tx_close"], res["night_tx_chg"], res["night_tx_chg_pct"] = round(p_c, 0), round(chg_c, 0), round(pct_c, 2)
                        res["night_tx_time"], res["night_src"] = dt_c, "鉅亨網夜盤即時"
                        break
        except Exception:
            pass

        if not live_hit:
            try:
                r_ah = requests.post(
                    "https://mis.taifex.com.tw/futures/api/getQuoteList",
                    json={"MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"},
                    headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}, timeout=4, verify=False
                )
                if r_ah.status_code == 200:
                    q_ah = r_ah.json().get("RtData", {}).get("QuoteList", [])
                    ah_rows = [
                        q for q in q_ah
                        if str(q.get("SymbolID", "")).strip().startswith("TXF")
                        and ("-" not in str(q.get("SymbolID", ""))) and ("/" not in str(q.get("SymbolID", "")))
                        and ("現貨" not in str(q.get("DispCName", "")))
                        and str(q.get("CLastPrice", "")).replace(",", "").replace(".", "").isdigit()
                        and float(str(q.get("CLastPrice", "0")).replace(",", "")) > 5000
                    ]
                    if ah_rows:
                        q0 = ah_rows[0]
                        c_dt = parse_roc_or_iso_date(q0.get("CDate", ""))
                        c_tm = str(q0.get("CTime", "")).strip()
                        tm_hhmm = int(c_tm[:4]) if (len(c_tm) >= 4 and c_tm[:4].isdigit()) else 0
                        if (c_dt > night_open_iso) or (c_dt == night_open_iso and tm_hhmm >= 1500):
                            n_last = float(str(q0.get("CLastPrice", "0")).replace(",", ""))
                            n_ref_s = str(q0.get("CRefPrice", "0")).replace(",", "").strip()
                            n_ref = float(n_ref_s) if n_ref_s.replace(".", "").isdigit() and float(n_ref_s) > 5000 else (res["tx_close"] or twii_now)
                            n_chg = round(n_last - n_ref, 0)
                            n_pct = round((n_chg / max(1.0, n_ref)) * 100.0, 2)
                            tm_fmt = f"{c_tm[:2]}:{c_tm[2:4]}" if len(c_tm) >= 4 and c_tm[:4].isdigit() else c_tm
                            res["night_valid"], res["night_is_live_mis"], live_hit = True, True, True
                            res["night_tx_close"], res["night_tx_chg"], res["night_tx_chg_pct"] = round(n_last, 0), n_chg, n_pct
                            res["night_tx_time"], res["night_src"] = f"{c_dt} {tm_fmt}".strip(), "期交所MIS即時"
            except Exception:
                pass

        if not live_hit:
            res["night_src"] = "夜盤交易中(雲端即時受限，改看NQ或側邊欄手動輸入)"
    else:
        try:
            st_ah = (now_tw - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
            r_ah3 = requests.get(f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanFuturesDaily&data_id=TX&start_date={st_ah}", timeout=5, verify=False)
            if r_ah3.status_code == 200 and r_ah3.json().get("data"):
                df_ah = pd.DataFrame(r_ah3.json()["data"])
                df_ah = df_ah[(df_ah["trading_session"] == "after_market") & (df_ah["contract_date"].astype(str).str.len() == 6)]
                if not df_ah.empty:
                    ld_ah = str(df_ah["date"].max())
                    r0 = df_ah[df_ah["date"] == ld_ah].sort_values("contract_date").iloc[0]
                    n_last, n_chg, n_pct = float(r0.get("close", 0) or 0), float(r0.get("spread", 0) or 0), float(r0.get("spread_per", 0) or 0)
                    if abs(n_pct) < 0.001 and abs(n_chg) > 0:
                        n_pct = round((n_chg / max(1.0, n_last - n_chg)) * 100.0, 2)
                    if n_last > 5000:
                        res["night_valid"] = True
                        res["night_tx_close"], res["night_tx_chg"], res["night_tx_chg_pct"] = round(n_last, 0), round(n_chg, 0), round(n_pct, 2)
                        res["night_tx_time"], res["night_src"] = f"{ld_ah} 05:00結算", "FinMind夜盤結算"
                        if night_window == "DAY_REFLECTED":
                            res["night_is_stale"] = True
                        elif night_window == "PRE_MARKET":
                            min_ok_d = (now_tw.date() - datetime.timedelta(days=3 if now_tw.weekday() == 0 else 1)).strftime("%Y-%m-%d")
                            res["night_is_stale"] = bool(ld_ah < min_ok_d)
                        else:
                            res["night_is_stale"] = False
        except Exception:
            pass

    if not res["night_is_live_mis"]:
        nq_live = fetch_yahoo_v8_realtime("NQ=F", decimals=2)
        if nq_live: res["night_nq_chg"] = nq_live.get("chg_pct", 0.0)

    try:
        st_m = (now_tw - datetime.timedelta(days=55)).strftime("%Y-%m-%d")
        r_m = requests.get(f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockTotalMarginPurchaseShortSale&start_date={st_m}", timeout=6, verify=False)
        if r_m.status_code == 200 and r_m.json().get("data"):
            df_m = pd.DataFrame(r_m.json()["data"])
            df_mm = df_m[df_m["name"].astype(str).str.contains("MarginPurchaseMoney", case=False, na=False)].sort_values("date")
            if len(df_mm) >= 3:
                vals = df_mm["TodayBalance"].astype(float).values
                scale = 1e8 if np.median(vals) > 1e10 else (1e5 if np.median(vals) > 1e6 else 1.0)
                vals_yi = vals / scale
                cur_yi, prev1_yi, prev2_yi, hi30_yi = float(vals_yi[-1]), float(vals_yi[-2]), float(vals_yi[-3]), float(np.max(vals_yi[-30:]))
                m_date = str(df_mm["date"].iloc[-1])
                res["margin_balance_yi"], res["margin_chg_yi"] = round(cur_yi, 1), round(cur_yi - prev1_yi, 1)
                res["margin_2d_chg_yi"] = round(cur_yi - prev2_yi, 1)
                res["margin_2d_pct"] = round(((cur_yi - prev2_yi) / max(1.0, prev2_yi)) * 100.0, 2)
                res["margin_30d_dd_pct"] = round(((hi30_yi - cur_yi) / max(1.0, hi30_yi)) * 100.0, 2)
                res["margin_date"] = m_date
                res["margin_is_t1"] = bool(twii_date_iso and m_date < twii_date_iso)
                t1_tag = "・T-1" if res["margin_is_t1"] else ""
                res["margin_src"] = f"FinMind信用曲線({m_date}{t1_tag})"
    except Exception:
        pass
    return res
