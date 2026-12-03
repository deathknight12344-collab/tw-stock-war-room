import streamlit as st
import pandas as pd
import numpy as np
import yfinance as yf
import datetime, requests, urllib3, io, os, json, re
from concurrent.futures import ThreadPoolExecutor, as_completed

from config_events import (
    get_tw_now, get_volume_multiplier, is_zombie_stock_tiered,
    TDCC_PREV_CACHE_FILE, MSCI_THEME_BELLWETHERS,
    GRANARY_1_CSP_COMMON, GRANARY_2_POWER_THERMAL, GRANARY_3_EDGE_MEMORY,
    POLICY_DEFENSE_ARMOR, OLD_GRANARY_ODM_WATCH, ODM_Q3_OFFICIAL_BASE,
    CORE_WATCHLIST, FINANCIAL_BLUE_CHIPS, CONSTRUCTION_BLACKLIST, CORE_PORTFOLIO_16,
    ACTIVE_CB_BASE_SET, MARGIN_DILUTION_SET, MARGIN_EXPANSION_SET,
    evaluate_granary_and_anti_trap, format_inst_chip_tag, classify_revenue_note_quality
)
from market_feeds import (
    get_us_market_holiday_status, fetch_twse_disposition_codes, fetch_twse_notice_codes,
    fetch_twse_exdiv_soon, fetch_upcoming_investor_conferences,
    fetch_dynamic_msci_data, fetch_bond_etf_nav_and_premium,
    fetch_daily_breaking_news_and_mops,
    parse_mis_price, fetch_yahoo_v8_realtime, fetch_mis_realtime_batch,
    fetch_mis_realtime_core16, fetch_market_sector_indices, fetch_market_prices_fast,
    fetch_us_sectors_and_leaders, classify_night_session_window, fetch_auto_derivatives_and_margin_v63
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ==========================================
# v66.2：R4 權值龍頭成分池、動態分級、5/10/20MA 口訣與 10MA 狙擊回測價工具
# ==========================================
R4_LARGE_CAP_SET = {
    "2330", "2317", "2454", "2308", "3711", "2382", "2303", "2357", "2345", "2383",
    "3008", "3017", "3034", "3231", "3661", "6669", "2379", "2301", "2327", "2395",
    "3037", "2368", "2449", "2360", "3443", "3533", "3653", "2059", "6239", "1519",
    "1513", "1503", "2376", "4938", "2356", "2324", "2344", "2408", "6415", "5274",
    "3529", "6515", "6223", "8046", "3189", "2353", "2412", "3045", "4904", "2002",
    "1216", "1301", "1303", "1326", "6505", "2207", "2603", "2609", "2615", "2912",
    "5871", "5876", "2881", "2882", "2891", "2886", "2884", "2885", "2892", "2880",
    "5880", "2883", "2887", "2890", "2801", "2812", "2834", "9910", "1476", "6139"
} | set(GRANARY_1_CSP_COMMON) | set(FINANCIAL_BLUE_CHIPS)

def classify_r4_r5_tier(code: str) -> str:
    return "R4權值龍頭" if str(code).strip() in R4_LARGE_CAP_SET else "R5中小型"

def build_ma_defense_tag(curr_p: float, ma5: float, ma10: float, ma20: float) -> tuple[str, str]:
    """回傳 (簡短相對位置口訣, 完整防守欄位文字)"""
    if curr_p >= ma5:
        pos = "🟢守5MA"
    elif curr_p >= ma10:
        pos = "🟡回測10MA"
    elif curr_p >= ma20:
        pos = "🟠破10MA減半警戒"
    else:
        pos = "🔴破20MA撤退"
    full_str = f"{pos} (5MA:{ma5}/10MA:{ma10}/20MA:{ma20})"
    return pos, full_str

def build_10ma_sniper_tag(curr_p: float, ma10: float) -> str:
    """計算現價距 10MA 的回測空間與低接狙擊備註"""
    if curr_p <= 0 or ma10 <= 0:
        return "N/A"
    bias10 = ((curr_p - ma10) / ma10) * 100.0
    dist_pct = round(((ma10 - curr_p) / curr_p) * 100.0, 1)
    if bias10 > 6.0:
        return f"距10MA({ma10:.2f})尚有{dist_pct:+.1f}%｜⏳等回測10MA縮量不破再切入"
    if -1.5 <= bias10 <= 6.0:
        return f"距10MA({ma10:.2f})僅{dist_pct:+.1f}%｜🎯落入10MA低接狙擊區"
    return f"低於10MA({ma10:.2f})達{dist_pct:+.1f}%｜⚠️弱於10MA待站回"

def _parse_day_trade_pct(dt_str: str):
    if not dt_str:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)%", str(dt_str))
    return float(m.group(1)) if m else None

# ==========================================
# 共用標記工具：高當沖警戒、三率分級紅牌與上市櫃標記
# ==========================================
def format_day_trade_tag(ratio_pct: float, note: str = "") -> str:
    if ratio_pct > 60.0:
        return f"{ratio_pct:.1f}%{note} 🚨極度過熱"
    if ratio_pct > 50.0:
        return f"{ratio_pct:.1f}%{note} ⚠️高當沖"
    return f"{ratio_pct:.1f}%{note}"

def build_3rates_and_mkt_tags(code: str, mkt_code: str, sector: str, fin_info: dict) -> tuple[str, str, str]:
    mkt_lbl = "(上市)" if mkt_code == "TW" else "(上櫃) ⚠️上櫃流動性控倉"
    gm, om, nm = fin_info.get("gm", np.nan), fin_info.get("om", np.nan), fin_info.get("nm", np.nan)
    gm_s = f"{gm:.1f}%" if pd.notna(gm) else "N/A"
    om_s = f"{om:.1f}%" if pd.notna(om) else "N/A"
    nm_s = f"{nm:.1f}%" if pd.notna(nm) else "N/A"
    rates_str = f"毛{gm_s}/營{om_s}/淨{nm_s}"

    m_flag = ""
    if pd.notna(gm):
        is_semi = any(k in sector for k in ["半導體", "晶圓", "封測", "IC設計", "矽智財", "探針"]) or code in ["2330", "3711", "2454", "2449", "6239", "3264", "3034", "2379", "3661", "3443"]
        is_comp = any(k in sector for k in ["CCL", "PCB", "載板", "散熱", "電源", "連接器", "鏡頭", "重電", "矽光子", "零組件"]) or code in ["2308", "2301", "2383", "2368", "3017", "3324", "3653", "3533", "3008", "1519"]
        if gm < 10.0:
            m_flag = " ⚠️低毛利稀釋(<10%)"
        elif is_semi and gm >= 22.0:
            m_flag = " ✅高毛利(≧22%)"
        elif is_comp and gm >= 20.0:
            m_flag = " ✅高毛利(≧20%)"
    return mkt_lbl, f"{rates_str}{m_flag}", m_flag.strip()

def _is_tw_electronics(code: str, name: str, sec_str: str = "") -> bool:
    txt = f"{sec_str} {name}"
    if any(k in txt for k in ["電子", "半導體", "電腦", "光電", "通信", "零組件", "AI", "散熱", "PCB", "CCL", "封測", "晶", "矽", "微", "科", "訊", "通", "光", "電", "技", "芯"]):
        if not any(ex in txt for ex in ["重電", "機電", "電力", "電纜", "中華電", "台灣大", "遠傳"]):
            return True
    return code[:2] in {"23", "24", "30", "31", "32", "33", "34", "35", "36", "37", "49", "52", "53", "54", "61", "62", "64", "65", "66", "67", "68", "80", "81", "82"}

# ==========================================
# 1. 技術指標、MACD、盾劍飛輪戰場雷達、四軌落底與全浮動三情境預測引擎
# ==========================================
def compute_macd_series(closes_arr) -> dict:
    """計算標準 MACD (12, 26, 9) 之最新 DIF、MACD、柱狀體與方向"""
    out = {"dif": 0.0, "macd": 0.0, "osc": 0.0, "osc_prev": 0.0, "dir_txt": "待計算", "bull": False}
    try:
        arr = np.array(closes_arr, dtype=float)
        if len(arr) < 15:
            return out
        s = pd.Series(arr)
        ema12 = s.ewm(span=12, adjust=False).mean()
        ema26 = s.ewm(span=26, adjust=False).mean()
        dif = ema12 - ema26
        macd = dif.ewm(span=9, adjust=False).mean()
        osc = dif - macd
        d0, m0 = round(float(dif.iloc[-1]), 1), round(float(macd.iloc[-1]), 1)
        o0, o1 = round(float(osc.iloc[-1]), 1), round(float(osc.iloc[-2]), 1)
        if o0 >= 0:
            dir_txt = "紅柱擴大↗" if o0 >= o1 else "紅柱縮腳↘"
        else:
            dir_txt = "綠柱收斂↗" if o0 > o1 else "綠柱擴大↘"
        bull = bool((o0 >= 0) or (d0 > 0 and o0 > o1))
        out = {"dif": d0, "macd": m0, "osc": o0, "osc_prev": o1, "dir_txt": dir_txt, "bull": bull}
    except Exception:
        pass
    return out

def compute_shield_sword_radar(
    df_twii: pd.DataFrame, o_tw, h_tw, l_tw, c_tw, twii_now: float, twii_date_iso: str,
    ma5: float, ma10: float, ma20: float, ma60: float, ma120: float,
    twii_30d_dd_pct: float, twii_consec_above_ma10: int,
    val_ratio_est: float, val_gt_prev: bool, bottom_4track: dict
) -> dict:
    """盾劍飛輪 v1.0 戰場雷達（短空/長空分流 ＋ 點1底部K棒辨識 ＋ 四階段狀態總結）"""
    d_macd = compute_macd_series(c_tw[-180:])

    w_series = df_twii["Close"].resample("W-FRI").last().dropna()
    w_closes = w_series.values.astype(float)
    if len(w_closes) > 0:
        try:
            cur_dt = datetime.datetime.strptime(twii_date_iso[:10], "%Y-%m-%d").date()
            last_w_dt = w_series.index[-1].date()
            if cur_dt.isocalendar()[:2] > last_w_dt.isocalendar()[:2]:
                w_closes = np.append(w_closes, twii_now)
            else:
                w_closes[-1] = twii_now
        except Exception:
            w_closes[-1] = twii_now
    w_macd = compute_macd_series(w_closes[-120:])

    ma60_prev1 = round(float(np.mean(c_tw[-61:-1])), 1) if len(c_tw) >= 61 else ma60
    ma60_prev5 = round(float(np.mean(c_tw[-65:-5])), 1) if len(c_tw) >= 65 else ma60
    ma60_slope_5d = round(ma60 - ma60_prev5, 1)
    ma60_deduct_10d = round(float(np.mean(c_tw[-60:-50])), 1) if len(c_tw) >= 60 else ma60
    ma60_deduct_bull = bool((ma60 >= ma60_prev1 and ma60_slope_5d >= 0) or (twii_now > ma60_deduct_10d and ma60 >= ma60_prev1))
    ma60_slope_txt = f"{'↗翻揚助漲' if ma60_deduct_bull else '↘下彎蓋壓'} (5日斜率{ma60_slope_5d:+,.0f}點・未來10日扣抵均價{ma60_deduct_10d:,.0f})"

    s_c = pd.Series(c_tw)
    ma60_ser = s_c.rolling(60).mean().values
    ma120_ser = s_c.rolling(120).mean().values
    consec_above_60_120 = 0
    for i in range(len(c_tw) - 1, max(119, len(c_tw) - 30), -1):
        if pd.notna(ma60_ser[i]) and pd.notna(ma120_ser[i]) and c_tw[i] >= ma60_ser[i] and c_tw[i] >= ma120_ser[i]:
            consec_above_60_120 += 1
        else:
            break

    if consec_above_60_120 >= 3 and ma60_deduct_bull and w_macd["bull"]:
        bear_split = "🟢多頭主升結構"
    elif (twii_now < ma60) and (w_macd["osc"] < 0) and (twii_30d_dd_pct >= 12.0 or (not ma60_deduct_bull) or twii_now < ma120):
        bear_split = "🔴長空主跌"
    else:
        bear_split = "🟡短空修正"

    o0, h0, l0, c0 = float(o_tw[-1]), float(h_tw[-1]), float(l_tw[-1]), float(c_tw[-1])
    day_rng = max(0.01, h0 - l0)
    close_pos_pct = round(((c0 - l0) / day_rng) * 100.0, 1)
    body = max(1.0, abs(c0 - o0))
    lower_sh = max(0.0, min(c0, o0) - l0)
    upper_sh = max(0.0, h0 - max(c0, o0))
    lower_sh_ratio = round(lower_sh / body, 2)
    vol_ratio_use = round(val_ratio_est if val_ratio_est > 0 else float(bottom_4track.get("vol_ratio", 1.0)), 2)
    is_vol_valid = bool((vol_ratio_use >= 1.15) or val_gt_prev)
    near_low_20d = bool(len(l_tw) >= 20 and l0 <= float(np.min(l_tw[-20:])) * 1.04)

    is_point1_valid = False
    if close_pos_pct < 50.0 and upper_sh > lower_sh:
        kbar_label = "⚠️【長上影反例(振幅<50%)】"
    elif lower_sh_ratio >= 1.5 and close_pos_pct >= 65.0 and is_vol_valid:
        kbar_label = "🔥【帶量長下影沖天炮(下影>=1.5x且振幅>=65%)】"
        is_point1_valid = True
    elif c0 > o0 and close_pos_pct >= 70.0 and is_vol_valid:
        kbar_label = "🚀【帶量實體長紅(振幅>=70%)】"
        is_point1_valid = True
    elif near_low_20d and abs(c0 - o0) <= day_rng * 0.18:
        kbar_label = "🟡【相對低點十字線】"
        is_point1_valid = True
    else:
        kbar_label = "➖【一般震盪K棒（非典型點1訊號）】"

    bias_20_abs = abs((twii_now - ma20) / max(1.0, ma20) * 100.0)
    ma20_prev5 = float(np.mean(c_tw[-25:-5])) if len(c_tw) >= 25 else ma20
    ma20_flat = abs((ma20 - ma20_prev5) / max(1.0, ma20_prev5) * 100.0) <= 1.8

    if consec_above_60_120 >= 3 and ma60_deduct_bull and w_macd["bull"]:
        stage_code = "STAGE_4"
        stage_label = "🟢階段四真多頭"
        stage_action = "站穩60&120MA連3日＋60MA扣抵翻揚＋週MACD偏多全達標！全面開放 R4＋R5 順勢攻堅與點 2 突破加碼。"
    elif (twii_now >= ma20) and (twii_consec_above_ma10 >= 5) and (bias_20_abs <= 4.5 or ma20_flat):
        stage_code = "STAGE_3"
        stage_label = "🟡階段三橫向盤整"
        stage_action = "大盤進入箱型築底換手期：嚴控追高，優先佈局 R4 權值龍頭與高毛利新穀倉 1，靜待站穩 60/120MA 轉入階段四。"
    elif (twii_now >= ma5) and ((twii_now >= ma10) or (d_macd["osc"] > d_macd["osc_prev"])):
        stage_code = "STAGE_2"
        stage_label = "🟠階段二短多反彈"
        stage_action = "短多反彈修復期（未脫長空/季線反壓）：僅限 R4 權值龍頭回測 10MA 蓄勢低接或既有多單沿 5/10MA 防守，嚴禁追高 R5 中小型股！"
    elif is_point1_valid:
        stage_code = "STAGE_1_PLUS"
        stage_label = "🔴⁺點1偵察兵"
        stage_action = "低檔出現點 1 止跌 K 棒訊號！僅允許極小額偵察試單或靜待次日不破低確認轉入階段二，禁重倉攤平。"
    else:
        stage_code = "STAGE_1"
        stage_label = "🔴階段一下降軌道"
        stage_action = "下降軌道空方控盤！嚴禁接刀與追買，資金停泊水庫三(00985B/00933B)領息並靜待點 1 止跌 K 棒出現。"

    stage4_chk = f"站穩60&120MA({consec_above_60_120}/3日)｜60MA扣抵({'✅翻揚' if ma60_deduct_bull else '❌未翻揚'})｜週MACD({'✅偏多' if w_macd['bull'] else '❌偏空'})"

    return {
        "bear_split": bear_split,
        "w_macd": w_macd,
        "d_macd": d_macd,
        "ma60_slope_5d": ma60_slope_5d,
        "ma60_deduct_10d": ma60_deduct_10d,
        "ma60_deduct_bull": ma60_deduct_bull,
        "ma60_slope_txt": ma60_slope_txt,
        "consec_above_60_120": consec_above_60_120,
        "close_pos_pct": close_pos_pct,
        "lower_sh_ratio": lower_sh_ratio,
        "vol_ratio_use": vol_ratio_use,
        "kbar_label": kbar_label,
        "is_point1_valid": is_point1_valid,
        "stage_code": stage_code,
        "stage_label": stage_label,
        "stage_action": stage_action,
        "stage4_chk": stage4_chk
    }

def detect_4track_bottom_signals(
    o_arr, h_arr, l_arr, c_arr, v_arr,
    limit_up_cnt: int, adv_ratio_pct: float,
    vol_mult_use: float = 1.0, fmtqik_val_ratio: float = 0.0,
    breadth_is_stale: bool = False, val_gt_prev: bool = False
) -> dict:
    out = {"passed": False, "track_hit": "未觸發", "detail": "尚無底部反轉確認型態", "precursor": "", "vol_ratio": 1.0, "sh_ratio": 0.0}
    try:
        if len(c_arr) < 22: return out
        o0, h0, l0, c0 = float(o_arr[-1]), float(h_arr[-1]), float(l_arr[-1]), float(c_arr[-1])
        o1, h1, l1, c1 = float(o_arr[-2]), float(h_arr[-2]), float(l_arr[-2]), float(c_arr[-2])
        o2, c2 = float(o_arr[-3]), float(c_arr[-3])
        v0, v1 = float(v_arr[-1]) * vol_mult_use, max(1.0, float(v_arr[-2]))
        pos_v = [float(x) for x in v_arr[-21:-1] if float(x) > 0]
        vol_20ma = max(1.0, float(np.mean(pos_v))) if pos_v else 1.0
        vol_ratio = round(fmtqik_val_ratio, 2) if fmtqik_val_ratio > 0 else (round(v0 / vol_20ma, 2) if v0 > 0 else 1.0)
        vol_expanded_vs_prev = bool(val_gt_prev or (v0 > 0 and v0 > v1))

        chg_1d = ((c0 - c1) / max(1.0, c1)) * 100.0
        day_rng, body = max(1.0, h0 - l0), max(10.0, abs(c0 - o0))
        sh_ratio = round(max(0.0, min(c0, o0) - l0) / body, 2)
        up_sh_ratio = round(max(0.0, h0 - max(c0, o0)) / body, 2)
        close_pos = (c0 - l0) / day_rng
        close_above_low_pct = ((c0 - l0) / max(1.0, l0)) * 100.0
        out["vol_ratio"], out["sh_ratio"] = vol_ratio, sh_ratio

        hit_2a = (vol_ratio >= 1.25) and (sh_ratio >= 1.5) and (close_above_low_pct >= 1.5)
        is_bull_engulf = (c1 < o1) and (c0
