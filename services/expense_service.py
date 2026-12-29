from __future__ import annotations

import re
from typing import Any

import gspread
import pandas as pd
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
        df["amount"] = pd.to_numeric(
            df["amount"].astype(str).str.replace(",", "", regex=False).str.strip(),
            errors="coerce",
        ).fillna(0.0)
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
        df["amount"] = pd.to_numeric(
            df["amount"].astype(str).str.replace(",", "", regex=False).str.strip(),
            errors="coerce",
        ).fillna(0.0)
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
            df[num_col] = pd.to_numeric(
                df[num_col].astype(str).str.replace(",", "", regex=False).str.strip(),
                errors="coerce",
            ).fillna(0.0)

    return df


def load_expense_bundle() -> dict[str, Any]:
    """3シートを一括取得し、正常系・部分エラーをまとめて返す。"""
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

    return {
        "ledger_view": ledger_df,
        "triage_queue": triage_df,
        "sync_log": sync_log_df,
        "errors": errors,
    }


def clear_expense_cache() -> None:
    """手動更新ボタン用に expenseBase のキャッシュを破棄する。"""
    _fetch_sheet_values_cached.clear()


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

    # 過去行を遡って空欄でない statement_month も控えておく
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