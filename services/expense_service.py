from __future__ import annotations

import re
from typing import Any

import gspread
import pandas as pd
import requests
import streamlit as st
from google.oauth2.service_account import Credentials

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]

DEFAULT_SHEETS = {
    "ledger": "ledger_view",
    "triage": "triage_queue",
    "sync_log": "sync_log",
    "bank_tx": "bank_tx_raw",
    "daily_brief": "daily_brief_log",
}

TIMESTAMP_COLS = (
    "timestamp",
    "synced_at",
    "updated_at",
    "created_at",
    "logged_at",
    "日時",
)

MONTH_COLS = (
    "statement_month",
    "target_month",
    "target_yyyymm",
    "yyyymm",
    "month",
    "period",
    "請求月",
    "対象月",
)


def normalize_statement_month(value: Any) -> str:
    """YYYY-MM / YYYY/M / YYYYMM / Date 文字列を YYYY-MM 形式へ正規化する。"""
    if value is None:
        return ""
    s = str(value).strip()
    if not s or s.lower() in {"nan", "none", "null", "-"}:
        return ""
    m = re.match(r"^(\d{4})[-/](\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    if len(s) == 6 and s.isdigit():
        return f"{s[:4]}-{s[4:]}"
    return s


def _clean_cell(row: pd.Series, candidates: tuple[str, ...], default: str = "-") -> str:
    for col in candidates:
        if col in row.index:
            val = str(row[col]).strip()
            if val and val.lower() not in {"nan", "none", "null", "-"}:
                return val
    return default


def _to_numeric_series(series: pd.Series) -> pd.Series:
    cleaned = (
        series.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("¥", "", regex=False)
        .str.replace("￥", "", regex=False)
        .str.replace("円", "", regex=False)
        .str.strip()
    )
    return pd.to_numeric(cleaned, errors="coerce").fillna(0.0)


def _to_bool_series(series: pd.Series) -> pd.Series:
    return (
        series.astype(str)
        .str.strip()
        .str.upper()
        .isin(["TRUE", "1", "YES"])
    )


def _get_sheets_config() -> tuple[str, dict[str, Any], dict[str, str]]:
    """Streamlit Secrets からスプレッドシートID・サービスアカウント・シート名を取得する。"""
    secrets = st.secrets

    spreadsheet_id = ""
    if "expense_base" in secrets and "spreadsheet_id" in secrets["expense_base"]:
        spreadsheet_id = str(secrets["expense_base"]["spreadsheet_id"]).strip()
    elif "EXPENSE_BASE_SPREADSHEET_ID" in secrets:
        spreadsheet_id = str(secrets["EXPENSE_BASE_SPREADSHEET_ID"]).strip()

    if not spreadsheet_id:
        raise ValueError(
            "Streamlit Secrets に expense_base.spreadsheet_id が設定されていません。"
        )

    service_account_info: dict[str, Any] | None = None
    if "gcp_service_account" in secrets:
        service_account_info = dict(secrets["gcp_service_account"])
    elif "expense_base" in secrets and "service_account" in secrets["expense_base"]:
        service_account_info = dict(secrets["expense_base"]["service_account"])

    if not service_account_info:
        raise ValueError(
            "Streamlit Secrets に gcp_service_account が設定されていません。"
        )

    sheet_names = dict(DEFAULT_SHEETS)
    if "expense_base" in secrets and "sheets" in secrets["expense_base"]:
        for key, val in dict(secrets["expense_base"]["sheets"]).items():
            if val:
                sheet_names[key] = str(val).strip()

    return spreadsheet_id, service_account_info, sheet_names


def _get_gas_webhook_config() -> tuple[str, str]:
    """Streamlit Secrets から GAS Webhook の URL と認証トークンを取得する。"""
    secrets = st.secrets
    url = ""
    token = ""

    if "expense_base" in secrets:
        eb = secrets["expense_base"]
        if "gas_webhook_url" in eb:
            url = str(eb["gas_webhook_url"]).strip()
        if "gas_webhook_token" in eb:
            token = str(eb["gas_webhook_token"]).strip()

    if not url and "GAS_WEBHOOK_URL" in secrets:
        url = str(secrets["GAS_WEBHOOK_URL"]).strip()
    if not token and "GAS_WEBHOOK_TOKEN" in secrets:
        token = str(secrets["GAS_WEBHOOK_TOKEN"]).strip()

    if not url or not token:
        raise ValueError(
            "Streamlit Secrets の [expense_base] に gas_webhook_url / gas_webhook_token が設定されていません。"
        )

    return url, token


def trigger_gas_pipeline(send_email: bool = False) -> dict[str, Any]:
    """GAS Webアプリ(webhook.gs)へPOSTし、CSV取込＋ブリーフ再計算を手動実行する。"""
    url, token = _get_gas_webhook_config()
    resp = requests.post(
        url,
        json={"token": token, "send_email": bool(send_email)},
        timeout=120,
    )
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(
            f"GASからの応答がJSONではありません（HTTP {resp.status_code}）。デプロイ権限を確認してください。"
        ) from exc

    if not isinstance(data, dict):
        raise RuntimeError("GASからの応答形式が不正です。")
    return data


@st.cache_resource(show_spinner=False)
def _get_gspread_client(
    service_account_tuple: tuple[tuple[str, str], ...],
) -> gspread.Client:
    """キャッシュ済みサービスアカウント認証で gspread クライアントを生成する。"""
    info = dict(service_account_tuple)
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    return gspread.authorize(creds)


def _records_to_dataframe(values: list[list[Any]]) -> pd.DataFrame:
    """シートの二次元配列をヘッダ行基準で DataFrame 化する（列数ズレも吸収）。"""
    if not values or len(values) < 2:
        return pd.DataFrame()

    raw_header = [str(h).strip() for h in values[0]]
    col_count = len(raw_header)
    headers: list[str] = []
    seen: dict[str, int] = {}
    for i, h in enumerate(raw_header):
        name = h if h else f"col_{i + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 0
        headers.append(name)

    normalized_rows: list[list[Any]] = []
    for row in values[1:]:
        if not any(str(c).strip() for c in row):
            continue
        if len(row) < col_count:
            row = list(row) + [""] * (col_count - len(row))
        elif len(row) > col_count:
            row = list(row[:col_count])
        normalized_rows.append(row)

    if not normalized_rows:
        return pd.DataFrame(columns=headers)

    return pd.DataFrame(normalized_rows, columns=headers)


@st.cache_data(ttl=300, show_spinner=False)
def _fetch_sheet_values_cached(
    spreadsheet_id: str,
    sheet_name: str,
    sa_tuple: tuple[tuple[str, str], ...],
) -> list[list[Any]]:
    """指定シートの全セル値を TTL 5分でキャッシュ取得する。"""
    client = _get_gspread_client(sa_tuple)
    spreadsheet = client.open_by_key(spreadsheet_id)
    worksheet = spreadsheet.worksheet(sheet_name)
    return worksheet.get_all_values()


def _load_sheet_df(sheet_key: str) -> pd.DataFrame:
    spreadsheet_id, sa_info, sheet_names = _get_sheets_config()
    sa_tuple = tuple(sorted((str(k), str(v)) for k, v in sa_info.items()))
    sheet_name = sheet_names.get(sheet_key, DEFAULT_SHEETS[sheet_key])
    values = _fetch_sheet_values_cached(spreadsheet_id, sheet_name, sa_tuple)
    return _records_to_dataframe(values)


def load_ledger_view() -> pd.DataFrame:
    """ledger_view を正規化して読み込む。"""
    df = _load_sheet_df("ledger")
    if df.empty:
        return pd.DataFrame(
            columns=[
                "statement_month",
                "tx_date",
                "merchant_raw",
                "amount",
                "group_name",
                "subgroup_name",
                "tx_fingerprint",
                "source_type",
            ]
        )

    rename_map = {}
    if "statement_month" not in df.columns and len(df.columns) >= 1:
        rename_map[df.columns[0]] = "statement_month"
    if rename_map:
        df = df.rename(columns=rename_map)

    if "statement_month" in df.columns:
        df["statement_month"] = df["statement_month"].map(normalize_statement_month)
    else:
        df["statement_month"] = ""

    if "amount" in df.columns:
        df["amount"] = _to_numeric_series(df["amount"])
    else:
        df["amount"] = 0.0

    if "group_name" in df.columns:
        df["group_name"] = (
            df["group_name"]
            .astype(str)
            .str.strip()
            .replace({"": "未分類", "nan": "未分類", "None": "未分類"})
        )
    else:
        df["group_name"] = "未分類"

    if "subgroup_name" not in df.columns:
        df["subgroup_name"] = ""
    else:
        df["subgroup_name"] = df["subgroup_name"].astype(str).str.strip()

    if "source_type" not in df.columns:
        df["source_type"] = "provisional"
    else:
        df["source_type"] = (
            df["source_type"].astype(str).str.strip().replace({"": "provisional"})
        )

    return df


def load_triage_queue() -> pd.DataFrame:
    """triage_queue を正規化して読み込む。"""
    df = _load_sheet_df("triage")
    if df.empty:
        return pd.DataFrame(
            columns=[
                "statement_month",
                "tx_date",
                "merchant_raw",
                "amount",
                "source_type",
                "tx_fingerprint",
                "new_group_name",
                "new_subgroup_name",
                "action_type",
                "rule_pattern",
                "note",
                "status",
            ]
        )

    if "statement_month" in df.columns:
        df["statement_month"] = df["statement_month"].map(normalize_statement_month)
    if "amount" in df.columns:
        df["amount"] = _to_numeric_series(df["amount"])
    if "status" in df.columns:
        df["status"] = (
            df["status"].astype(str).str.strip().str.lower().replace({"": "pending"})
        )
    else:
        df["status"] = "pending"

    return df


def load_sync_log() -> pd.DataFrame:
    """sync_log を正規化して読み込む。"""
    df = _load_sheet_df("sync_log")
    if df.empty:
        return pd.DataFrame(
            columns=[
                "timestamp",
                "statement_month",
                "source_type",
                "source_file",
                "row_count",
                "total_amount",
                "status",
                "message",
            ]
        )

    for col in MONTH_COLS:
        if col in df.columns:
            df[col] = df[col].map(normalize_statement_month)
    if "statement_month" not in df.columns:
        for col in MONTH_COLS:
            if col in df.columns:
                df["statement_month"] = df[col]
                break
        else:
            df["statement_month"] = ""

    for num_col in ("row_count", "total_amount"):
        if num_col in df.columns:
            df[num_col] = _to_numeric_series(df[num_col])

    return df


def load_bank_tx_raw() -> pd.DataFrame:
    """bank_tx_raw を正規化して読み込む。"""
    empty_cols = [
        "bank_tx_key",
        "tx_date",
        "tx_month",
        "amount",
        "balance_after",
        "description_raw",
        "description_norm",
        "flow_type",
        "exclude_from_expense",
        "source_file",
        "imported_at",
        "_row_order",
    ]
    df = _load_sheet_df("bank_tx")
    if df.empty:
        return pd.DataFrame(columns=empty_cols)

    df["_row_order"] = range(len(df))

    for num_col in ("amount", "balance_after"):
        if num_col in df.columns:
            df[num_col] = _to_numeric_series(df[num_col])
        else:
            df[num_col] = 0.0

    if "exclude_from_expense" in df.columns:
        df["exclude_from_expense"] = _to_bool_series(df["exclude_from_expense"])
    else:
        df["exclude_from_expense"] = False

    for text_col in (
        "bank_tx_key",
        "tx_date",
        "tx_month",
        "description_raw",
        "description_norm",
        "flow_type",
        "source_file",
        "imported_at",
    ):
        if text_col in df.columns:
            df[text_col] = df[text_col].astype(str).str.strip()
        else:
            df[text_col] = ""

    if "tx_month" in df.columns:
        df["tx_month"] = df["tx_month"].map(normalize_statement_month)
        missing_month = df["tx_month"] == ""
        if missing_month.any():
            df.loc[missing_month, "tx_month"] = df.loc[
                missing_month, "tx_date"
            ].map(normalize_statement_month)

    df = df[df["tx_date"] != ""].copy()
    return df


def load_daily_brief_log() -> pd.DataFrame:
    """daily_brief_log を正規化して読み込む（シート未存在時は空DataFrameを返す）。"""
    empty_cols = [
        "run_at",
        "brief_date",
        "level",
        "alert_reasons",
        "defense_month",
        "latest_bank_balance",
        "expected_remaining_income",
        "defense_card_projected",
        "remaining_bank_fixed_outflow",
        "min_reserve",
        "current_bank_surplus",
        "projected_bank_surplus",
        "pace_statement_month",
        "card_total",
        "card_monthly_budget",
        "projected_card_total",
        "pace_diff_pct",
        "daily_safe_spend",
        "unclassified_count",
        "ai_comment",
    ]
    try:
        df = _load_sheet_df("daily_brief")
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=empty_cols)

    if df.empty:
        return pd.DataFrame(columns=empty_cols)

    num_cols = (
        "latest_bank_balance",
        "expected_remaining_income",
        "defense_card_projected",
        "remaining_bank_fixed_outflow",
        "min_reserve",
        "current_bank_surplus",
        "projected_bank_surplus",
        "card_total",
        "card_monthly_budget",
        "projected_card_total",
        "pace_diff_pct",
        "daily_safe_spend",
        "unclassified_count",
    )
    for col in num_cols:
        if col in df.columns:
            df[col] = _to_numeric_series(df[col])
        else:
            df[col] = 0.0

    text_cols = (
        "run_at",
        "brief_date",
        "level",
        "alert_reasons",
        "defense_month",
        "pace_statement_month",
        "ai_comment",
    )
    for col in text_cols:
        if col in df.columns:
            df[col] = df[col].astype(str).str.strip()
        else:
            df[col] = ""

    df["defense_month"] = df["defense_month"].map(normalize_statement_month)
    df["pace_statement_month"] = df["pace_statement_month"].map(
        normalize_statement_month
    )
    df = df[df["brief_date"] != ""].copy()
    if df.empty:
        return pd.DataFrame(columns=empty_cols)

    df = df.sort_values(by=["brief_date", "run_at"], ascending=[True, True]).reset_index(
        drop=True
    )
    return df


def get_latest_daily_brief(brief_df: pd.DataFrame) -> dict[str, Any] | None:
    """daily_brief_log から最新1行を辞書形式で返す。"""
    if brief_df is None or brief_df.empty:
        return None

    ordered = brief_df.sort_values(by=["brief_date", "run_at"], ascending=[True, True])
    row = ordered.iloc[-1]
    return {
        "run_at": str(row.get("run_at", "")).strip() or "-",
        "brief_date": str(row.get("brief_date", "")).strip() or "-",
        "level": str(row.get("level", "")).strip() or "正常",
        "alert_reasons": str(row.get("alert_reasons", "")).strip(),
        "defense_month": str(row.get("defense_month", "")).strip() or "-",
        "latest_bank_balance": float(row.get("latest_bank_balance", 0.0)),
        "expected_remaining_income": float(row.get("expected_remaining_income", 0.0)),
        "defense_card_projected": float(row.get("defense_card_projected", 0.0)),
        "remaining_bank_fixed_outflow": float(
            row.get("remaining_bank_fixed_outflow", 0.0)
        ),
        "min_reserve": float(row.get("min_reserve", 0.0)),
        "current_bank_surplus": float(row.get("current_bank_surplus", 0.0)),
        "projected_bank_surplus": float(row.get("projected_bank_surplus", 0.0)),
        "pace_statement_month": str(row.get("pace_statement_month", "")).strip() or "-",
        "card_total": float(row.get("card_total", 0.0)),
        "card_monthly_budget": float(row.get("card_monthly_budget", 0.0)),
        "projected_card_total": float(row.get("projected_card_total", 0.0)),
        "pace_diff_pct": float(row.get("pace_diff_pct", 0.0)),
        "daily_safe_spend": float(row.get("daily_safe_spend", 0.0)),
        "unclassified_count": int(row.get("unclassified_count", 0)),
        "ai_comment": str(row.get("ai_comment", "")).strip(),
    }


def load_expense_bundle() -> dict[str, Any]:
    """5シートを一括取得し、正常系・部分エラーをまとめて返す。"""
    errors: list[str] = []

    def _safe_load(loader, label: str) -> pd.DataFrame:
        try:
            return loader()
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            return pd.DataFrame()

    ledger_df = _safe_load(load_ledger_view, "ledger_view")
    triage_df = _safe_load(load_triage_queue, "triage_queue")
    sync_log_df = _safe_load(load_sync_log, "sync_log")
    bank_tx_df = _safe_load(load_bank_tx_raw, "bank_tx_raw")
    daily_brief_df = _safe_load(load_daily_brief_log, "daily_brief_log")

    return {
        "ledger_view": ledger_df,
        "triage_queue": triage_df,
        "sync_log": sync_log_df,
        "bank_tx_raw": bank_tx_df,
        "daily_brief_log": daily_brief_df,
        "errors": errors,
    }


def clear_expense_cache() -> None:
    """手動更新ボタン用に expenseBase のキャッシュを破棄する。"""
    _fetch_sheet_values_cached.clear()


def get_latest_bank_balance(bank_df: pd.DataFrame) -> dict[str, Any]:
    """
    bank_tx_raw から最新残高情報を取得する。
    tx_date が最新の行のうち、シート上で最も後ろにある行を最新取引とみなす。
    """
    if bank_df is None or bank_df.empty:
        return {
            "balance": 0.0,
            "tx_date": "-",
            "tx_month": "-",
            "description": "-",
            "amount": 0.0,
            "row_count": 0,
        }

    df = bank_df.copy()
    if "_row_order" not in df.columns:
        df["_row_order"] = range(len(df))

    ordered = df.sort_values(by=["tx_date", "_row_order"], ascending=[True, True])
    latest = ordered.iloc[-1]

    desc = str(latest.get("description_norm", "")).strip() or str(
        latest.get("description_raw", "")
    ).strip()

    return {
        "balance": float(latest.get("balance_after", 0.0)),
        "tx_date": str(latest.get("tx_date", "-")) or "-",
        "tx_month": str(latest.get("tx_month", "-")) or "-",
        "description": desc or "-",
        "amount": float(latest.get("amount", 0.0)),
        "row_count": int(len(df)),
    }


def summarize_bank_monthly(bank_df: pd.DataFrame) -> pd.DataFrame:
    """月次 (tx_month) ごとの銀行キャッシュフロー集計を返す。"""
    cols = [
        "tx_month",
        "bank_expense",
        "bank_income",
        "card_settlement",
        "transfer_out",
        "month_end_balance",
    ]
    if bank_df is None or bank_df.empty or "tx_month" not in bank_df.columns:
        return pd.DataFrame(columns=cols)

    df = bank_df.copy()
    if "_row_order" not in df.columns:
        df["_row_order"] = range(len(df))

    ordered = df.sort_values(by=["tx_date", "_row_order"], ascending=[True, True])

    records: list[dict[str, Any]] = []
    for month, grp in ordered.groupby("tx_month", sort=True):
        if not month:
            continue

        expense_mask = (~grp["exclude_from_expense"]) & (grp["amount"] < 0)
        income_mask = grp["amount"] > 0
        card_mask = (grp["flow_type"] == "card_settlement") & (grp["amount"] < 0)
        transfer_mask = (grp["flow_type"] == "transfer") & (grp["amount"] < 0)

        records.append(
            {
                "tx_month": month,
                "bank_expense": float(grp.loc[expense_mask, "amount"].abs().sum()),
                "bank_income": float(grp.loc[income_mask, "amount"].sum()),
                "card_settlement": float(grp.loc[card_mask, "amount"].abs().sum()),
                "transfer_out": float(grp.loc[transfer_mask, "amount"].abs().sum()),
                "month_end_balance": float(grp.iloc[-1]["balance_after"]),
            }
        )

    return pd.DataFrame(records, columns=cols)


def summarize_monthly_expenses(
    ledger_df: pd.DataFrame,
    exclude_reimbursement: bool = False,
    reimbursement_group: str = "立替・精算",
) -> pd.DataFrame:
    """statement_month 昇順の月次支出サマリーを返す。"""
    if ledger_df.empty:
        return pd.DataFrame(columns=["statement_month", "amount", "tx_count"])

    df = ledger_df.copy()
    if exclude_reimbursement:
        df = df[df["group_name"] != reimbursement_group]

    summary = (
        df.groupby("statement_month", as_index=False)
        .agg(amount=("amount", "sum"), tx_count=("amount", "count"))
        .sort_values("statement_month")
    )
    return summary


def summarize_group_expenses(
    ledger_df: pd.DataFrame,
    statement_month: str | None = None,
    exclude_reimbursement: bool = False,
    reimbursement_group: str = "立替・精算",
) -> pd.DataFrame:
    """カテゴリ（group_name）別の支出集計を返す。"""
    if ledger_df.empty:
        return pd.DataFrame(columns=["group_name", "amount", "tx_count"])

    df = ledger_df.copy()
    if statement_month:
        df = df[df["statement_month"] == normalize_statement_month(statement_month)]
    if exclude_reimbursement:
        df = df[df["group_name"] != reimbursement_group]

    return (
        df.groupby("group_name", as_index=False)
        .agg(amount=("amount", "sum"), tx_count=("amount", "count"))
        .sort_values("amount", ascending=False)
    )


def summarize_triage_status(triage_df: pd.DataFrame) -> pd.DataFrame:
    """triage_queue のステータス別件数・金額を集計する。"""
    if triage_df.empty:
        return pd.DataFrame(columns=["status", "count", "amount"])

    return (
        triage_df.groupby("status", as_index=False)
        .agg(count=("status", "count"), amount=("amount", "sum"))
        .sort_values("count", ascending=False)
    )


def get_latest_sync_info(sync_log_df: pd.DataFrame) -> dict[str, Any]:
    """sync_log から最新同期情報を抽出する（no_file 行の空欄は直近有効行から補完）。"""
    empty_info = {
        "timestamp": "-",
        "statement_month": "-",
        "latest_statement_month": "-",
        "source_type": "-",
        "status": "unknown",
        "message": "同期ログなし",
        "last_success_timestamp": "-",
        "last_success_statement_month": "-",
    }
    if sync_log_df.empty:
        return empty_info

    latest_row = sync_log_df.iloc[-1]
    status = _clean_cell(latest_row, ("status", "result"), default="unknown")
    latest_ts = _clean_cell(latest_row, TIMESTAMP_COLS, default="-")
    latest_month = normalize_statement_month(
        _clean_cell(latest_row, MONTH_COLS, default="")
    )
    source_type = _clean_cell(latest_row, ("source_type", "source"), default="-")
    message = _clean_cell(latest_row, ("message", "note", "detail"), default="")

    last_success_ts = "-"
    last_success_month = ""
    if "status" in sync_log_df.columns:
        ok_df = sync_log_df[
            ~sync_log_df["status"]
            .astype(str)
            .str.strip()
            .str.lower()
            .isin({"no_file", "error", "failed", ""})
        ]
        if not ok_df.empty:
            ok_row = ok_df.iloc[-1]
            last_success_ts = _clean_cell(ok_row, TIMESTAMP_COLS, default="-")
            last_success_month = normalize_statement_month(
                _clean_cell(ok_row, MONTH_COLS, default="")
            )

    fallback_month = last_success_month
    if not fallback_month:
        for idx in range(len(sync_log_df) - 1, -1, -1):
            candidate = normalize_statement_month(
                _clean_cell(sync_log_df.iloc[idx], MONTH_COLS, default="")
            )
            if candidate:
                fallback_month = candidate
                break

    effective_month = latest_month or fallback_month or "-"

    return {
        "timestamp": latest_ts,
        "statement_month": effective_month,
        "latest_statement_month": latest_month or "-",
        "source_type": source_type,
        "status": status,
        "message": message,
        "last_success_timestamp": last_success_ts,
        "last_success_statement_month": last_success_month or "-",
    }