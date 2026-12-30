from __future__ import annotations

import csv
import io
import re
from datetime import datetime
from typing import Any

import pandas as pd
import streamlit as st
import yfinance as yf

TAX_RATE = 0.20315
NET_RATIO = 1.0 - TAX_RATE

COLUMNS = [
    "月",
    "コード",
    "銘柄名",
    "数量",
    "税引前金額",
    "入金額",
    "区分",
    "口座",
]

# 東証の4桁証券コード（従来4桁数字 + 2024年以降の英数字混在コード 例: 401A）
TICKER_CODE_EXACT_RE = re.compile(r"^[0-9][0-9A-Z][0-9][0-9A-Z]$")
TICKER_CODE_SEARCH_RE = re.compile(
    r"(?<![0-9A-Z])([0-9][0-9A-Z][0-9][0-9A-Z])(?![0-9A-Z])"
)

# yfinance の配当履歴で一部月が欠損しやすい銘柄・新上場REIT・四半期配当銘柄の受取月オーバーライド
PAY_MONTHS_OVERRIDE: dict[str, list[int]] = {
    "3472": [2, 8],          # 日本ホテル＆レジデンシャル投資法人（5月・11月決算 -> 8月・2月支払）
    "401A": [4, 10],         # 霞ヶ関ホテルリート投資法人（1月・7月決算 -> 4月・10月支払）
    "7177": [3, 6, 9, 12],   # GMOフィナンシャルHD（四半期配当）
}


def load_dividend_history(
    file_content: bytes,
    target_year: int | None = None,
    reference_month: int | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """SBI証券の配当金実績CSV（distribution.csv）を読み込む。"""
    text = file_content.decode("shift-jis", errors="replace")
    reader = csv.reader(io.StringIO(text), quoting=csv.QUOTE_ALL)
    lines = list(reader)

    header_idx = -1
    for i, row in enumerate(lines):
        if len(row) > 1 and "受渡日" in row and "銘柄名" in row:
            header_idx = i
            break
    if header_idx == -1:
        return [], set()

    header = lines[header_idx]
    data_rows = [
        row for row in lines[header_idx + 1 :] if len(row) == len(header) and "/" in row[0]
    ]
    if not data_rows:
        return [], set()

    df_hist = pd.DataFrame(data_rows, columns=header)
    df_hist["受渡日"] = pd.to_datetime(df_hist["受渡日"], errors="coerce")
    df_hist["受取額(税引後・円)"] = pd.to_numeric(
        df_hist["受取額(税引後・円)"].astype(str).str.replace(",", "", regex=False),
        errors="coerce",
    )
    df_hist["数量"] = pd.to_numeric(
        df_hist["数量"].astype(str).str.replace(",", "", regex=False),
        errors="coerce",
    )

    now = datetime.now()
    year = target_year if target_year is not None else now.year
    ref_month = reference_month if reference_month is not None else now.month

    df_target_year = df_hist[df_hist["受渡日"].dt.year == year].dropna(
        subset=["受取額(税引後・円)"]
    )

    actual_list: list[dict[str, Any]] = []
    paid_codes_this_month: set[str] = set()

    for _, r in df_target_year.iterrows():
        raw_name = str(r.get("銘柄名", ""))
        code_match = TICKER_CODE_SEARCH_RE.search(raw_name.upper())
        code = code_match.group(1) if code_match else ""

        raw_acc = str(r.get("口座", ""))
        acc_label = "NISA" if "NISA" in raw_acc else "特定"

        after_tax = float(r["受取額(税引後・円)"])
        before_tax = after_tax / NET_RATIO if acc_label == "特定" else after_tax
        qty = float(r["数量"]) if pd.notna(r["数量"]) else 0.0

        actual_list.append(
            {
                "月": int(r["受渡日"].month),
                "コード": code,
                "銘柄名": f"[{acc_label}] {raw_name}",
                "数量": qty,
                "税引前金額": before_tax,
                "入金額": after_tax,
                "区分": "実績(確定)",
                "口座": acc_label,
            }
        )
        if int(r["受渡日"].month) == ref_month and code:
            paid_codes_this_month.add(code)

    return actual_list, paid_codes_this_month


def load_portfolio_csv(file_content: bytes) -> pd.DataFrame:
    """SBI証券の保有証券一覧CSV（SaveFile.csv）を読み込む。"""
    text = file_content.decode("shift-jis", errors="replace")
    lines = text.splitlines()
    all_data: list[dict[str, Any]] = []
    current_account_type = "不明"

    for line in lines:
        if "株式（特定預り）" in line:
            current_account_type = "特定"
        elif "NISA" in line:
            current_account_type = "NISA"

        parsed = list(csv.reader([line]))
        if not parsed or not parsed[0]:
            continue
        row = parsed[0]
        code = row[0].replace('"', "").strip().upper()
        if TICKER_CODE_EXACT_RE.match(code) and len(row) >= 3:
            qty = pd.to_numeric(str(row[2]).replace(",", "").strip(), errors="coerce")
            all_data.append(
                {
                    "銘柄コード": code,
                    "銘柄名称": row[1].replace('"', "").strip(),
                    "保有株数": float(qty) if pd.notna(qty) else 0.0,
                    "口座区分": current_account_type,
                }
            )

    if not all_data:
        return pd.DataFrame(columns=["銘柄コード", "銘柄名称", "口座区分", "保有株数"])

    df = pd.DataFrame(all_data)
    return df.groupby(["銘柄コード", "銘柄名称", "口座区分"], as_index=False)[
        "保有株数"
    ].sum()


def _infer_pay_months_from_dividends(hist: pd.Series | None) -> list[int]:
    """
    yfinance の配当履歴から受取月（権利確定月+3か月）を推定する。
    tail(2) だと同月重複や1回欠損で片方の月が落ちるため、直近2年分からユニーク抽出する。
    """
    if hist is None or hist.empty:
        return [6, 12]

    positive_hist = hist[hist > 0]
    if positive_hist.empty:
        return [6, 12]

    latest_dt = positive_hist.index.max()
    cutoff_dt = latest_dt - pd.Timedelta(days=730)
    recent_hist = positive_hist[positive_hist.index >= cutoff_dt]
    if recent_hist.empty:
        recent_hist = positive_hist.tail(6)

    recent_months = recent_hist.index.month
    pay_months = sorted({((int(m) + 3 - 1) % 12) + 1 for m in recent_months})
    return pay_months or [6, 12]


@st.cache_data(ttl=60 * 60 * 12, show_spinner=False)
def fetch_ticker_dividend_meta(code: str) -> dict[str, Any]:
    """yfinance から年間配当レートと推定受取月（権利確定月+3か月）をキャッシュ取得する。"""
    clean_code = str(code).strip().upper()
    ticker_sym = f"{clean_code}.T"
    try:
        tk = yf.Ticker(ticker_sym)
        info = tk.info or {}
        div_rate = float(
            info.get("trailingAnnualDividendRate") or info.get("dividendRate") or 0.0
        )

        if clean_code in PAY_MONTHS_OVERRIDE:
            pay_months = list(PAY_MONTHS_OVERRIDE[clean_code])
        else:
            pay_months = _infer_pay_months_from_dividends(tk.dividends)

        price = float(
            info.get("currentPrice")
            or info.get("regularMarketPrice")
            or info.get("previousClose")
            or 0.0
        )
        return {
            "code": clean_code,
            "annual_dividend_per_share": max(div_rate, 0.0),
            "pay_months": pay_months,
            "price": max(price, 0.0),
            "ok": True,
            "error": "",
        }
    except Exception as exc:
        fallback_months = list(PAY_MONTHS_OVERRIDE.get(clean_code, [6, 12]))
        return {
            "code": clean_code,
            "annual_dividend_per_share": 0.0,
            "pay_months": fallback_months,
            "price": 0.0,
            "ok": False,
            "error": str(exc),
        }


def find_dividend_meta_warnings(
    df_portfolio: pd.DataFrame,
    meta_by_code: dict[str, dict[str, Any]],
) -> list[str]:
    """受取月が1回以下、または年間配当単価が0円の保有銘柄を検出して警告メッセージ一覧を返す。"""
    warnings: list[str] = []
    if df_portfolio is None or df_portfolio.empty:
        return warnings

    seen: set[str] = set()
    for _, row in df_portfolio.iterrows():
        code = str(row["銘柄コード"]).strip().upper()
        if code in seen:
            continue
        seen.add(code)
        name = str(row["銘柄名称"]).strip()
        meta = meta_by_code.get(code, {})
        if not meta.get("ok"):
            continue

        pay_months = list(meta.get("pay_months") or [])
        div_rate = float(meta.get("annual_dividend_per_share") or 0.0)

        reasons: list[str] = []
        if len(pay_months) <= 1:
            months_str = ",".join(f"{m}月" for m in pay_months) if pay_months else "なし"
            reasons.append(f"受取月が{len(pay_months)}回のみ（{months_str}）")
        if div_rate <= 0.0:
            reasons.append("年間配当/株が 0円")

        if reasons:
            warnings.append(f"{code} ({name}): " + " / ".join(reasons))

    return warnings


def build_forecast_rows(
    df_portfolio: pd.DataFrame,
    paid_codes_this_month: set[str],
    reference_month: int,
    meta_by_code: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """保有銘柄とキャッシュ済み配当メタから「予測(未入金)」行を生成する。"""
    forecast_rows: list[dict[str, Any]] = []
    errors: list[str] = []

    for _, row in df_portfolio.iterrows():
        code = str(row["銘柄コード"]).strip().upper()
        acc_type = str(row["口座区分"])
        qty = float(row["保有株数"] or 0.0)
        name = str(row["銘柄名称"])

        meta = meta_by_code.get(code)
        if not meta:
            continue
        if not meta.get("ok"):
            errors.append(f"{code} ({name}): {meta.get('error', '取得失敗')}")
            continue

        div_rate = float(meta.get("annual_dividend_per_share") or 0.0)
        pay_months = list(meta.get("pay_months") or [6, 12])
        if div_rate <= 0.0 or qty <= 0.0 or not pay_months:
            continue

        per_pay_before = (div_rate / len(pay_months)) * qty
        ratio = NET_RATIO if acc_type == "特定" else 1.0

        for pay_month in pay_months:
            is_future_or_unpaid_current = pay_month > reference_month or (
                pay_month == reference_month and code not in paid_codes_this_month
            )
            if not is_future_or_unpaid_current:
                continue

            after = per_pay_before * ratio
            forecast_rows.append(
                {
                    "月": int(pay_month),
                    "コード": code,
                    "銘柄名": f"[{acc_type}] {name}",
                    "数量": qty,
                    "税引前金額": per_pay_before,
                    "入金額": after,
                    "区分": "予測(未入金)",
                    "口座": acc_type,
                }
            )

    return forecast_rows, errors


def build_simulation_rows(
    code: str,
    name: str,
    acc_type: str,
    add_shares: float,
    meta: dict[str, Any],
    reference_month: int,
    include_past_months: bool = False,
) -> list[dict[str, Any]]:
    """買い増し案から「シミュレーション(追加)」行を生成する。"""
    if add_shares <= 0.0:
        return []

    div_rate = float(meta.get("annual_dividend_per_share") or 0.0)
    pay_months = list(meta.get("pay_months") or [6, 12])
    if div_rate <= 0.0 or not pay_months:
        return []

    per_pay_before = (div_rate / len(pay_months)) * add_shares
    ratio = NET_RATIO if acc_type == "特定" else 1.0

    sim_rows: list[dict[str, Any]] = []
    for pay_month in pay_months:
        if not include_past_months and pay_month < reference_month:
            continue
        after = per_pay_before * ratio
        sim_rows.append(
            {
                "月": int(pay_month),
                "コード": code,
                "銘柄名": f"[SIM/{acc_type}] {name}",
                "数量": add_shares,
                "税引前金額": per_pay_before,
                "入金額": after,
                "区分": "シミュレーション(追加)",
                "口座": acc_type,
            }
        )
    return sim_rows


def build_simulation_rows_from_table(
    df_edited: pd.DataFrame,
    meta_by_code: dict[str, dict[str, Any]],
    reference_month: int,
    include_past_months: bool = False,
) -> tuple[list[dict[str, Any]], float]:
    """編集済み保有一覧テーブル（追加株数・試算口座区分）からシミュレーション行と概算投資額を算出する。"""
    all_sim_rows: list[dict[str, Any]] = []
    total_estimated_cost = 0.0

    if df_edited.empty:
        return all_sim_rows, total_estimated_cost

    for _, row in df_edited.iterrows():
        add_shares = float(pd.to_numeric(row.get("追加株数", 0.0), errors="coerce") or 0.0)
        if add_shares <= 0.0:
            continue

        code = str(row["銘柄コード"]).strip().upper()
        name = str(row["銘柄名称"]).strip()
        base_acc = str(row["口座区分"]).strip()
        override_acc = str(row.get("試算口座", "保有通り") or "保有通り").strip()
        effective_acc = base_acc if override_acc == "保有通り" else override_acc

        meta = meta_by_code.get(code, {})
        price = float(meta.get("price") or 0.0)
        if price > 0.0:
            total_estimated_cost += price * add_shares

        rows = build_simulation_rows(
            code=code,
            name=name,
            acc_type=effective_acc,
            add_shares=add_shares,
            meta=meta,
            reference_month=reference_month,
            include_past_months=include_past_months,
        )
        all_sim_rows.extend(rows)

    return all_sim_rows, total_estimated_cost


def combine_dividend_dataframe(
    actual_rows: list[dict[str, Any]],
    forecast_rows: list[dict[str, Any]],
    simulation_rows: list[dict[str, Any]] | None = None,
) -> pd.DataFrame:
    """実績・予測・シミュレーション行を統合し、1〜12月の描画用ダミー行を補完する。"""
    combined = list(actual_rows) + list(forecast_rows) + list(simulation_rows or [])
    df_all = pd.DataFrame(combined, columns=COLUMNS) if combined else pd.DataFrame(columns=COLUMNS)

    dummy_rows = [
        {
            "月": m,
            "コード": "",
            "銘柄名": "",
            "数量": 0.0,
            "税引前金額": 0.0,
            "入金額": 0.0,
            "区分": "予測(未入金)",
            "口座": "",
        }
        for m in range(1, 13)
    ]
    df_dummy = pd.DataFrame(dummy_rows, columns=COLUMNS)
    df_out = pd.concat([df_all, df_dummy], ignore_index=True)
    df_out["月"] = pd.to_numeric(df_out["月"], errors="coerce").fillna(1).astype(int)
    df_out["数量"] = pd.to_numeric(df_out["数量"], errors="coerce").fillna(0.0)
    df_out["税引前金額"] = pd.to_numeric(df_out["税引前金額"], errors="coerce").fillna(0.0)
    df_out["入金額"] = pd.to_numeric(df_out["入金額"], errors="coerce").fillna(0.0)
    return df_out


def summarize_by_month_and_category(df_all: pd.DataFrame) -> pd.DataFrame:
    """月×区分で入金額を集計する。"""
    df_sum = (
        df_all.groupby(["月", "区分"], as_index=False)["入金額"]
        .sum()
        .sort_values(["月", "区分"])
    )
    df_sum["月表示"] = df_sum["月"].astype(str) + "月"
    return df_sum