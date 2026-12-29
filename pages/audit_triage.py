from __future__ import annotations

import pandas as pd
import streamlit as st

from services.expense_service import (
    clear_expense_cache,
    get_latest_sync_info,
    load_expense_bundle,
    normalize_statement_month,
    summarize_triage_status,
)

UNCLASSIFIED_GROUP = "未分類"


def _get_expense_base_url() -> str | None:
    """Streamlit Secrets の spreadsheet_id から expenseBase のURLを組み立てる。"""
    secrets = st.secrets
    spreadsheet_id = ""
    if "expense_base" in secrets and "spreadsheet_id" in secrets["expense_base"]:
        spreadsheet_id = str(secrets["expense_base"]["spreadsheet_id"]).strip()
    elif "EXPENSE_BASE_SPREADSHEET_ID" in secrets:
        spreadsheet_id = str(secrets["EXPENSE_BASE_SPREADSHEET_ID"]).strip()

    if not spreadsheet_id:
        return None
    return f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"


def _pick_existing_cols(df: pd.DataFrame, candidates: list[str]) -> list[str]:
    return [c for c in candidates if c in df.columns]


def render_audit_triage_page() -> None:
    st.title("🕵️ 監査・トリアージ状況")
    st.caption(
        "triage_queue の処理状況・conflict確認と、ledger_view の未分類残件・sync_log 履歴を確認する閲覧専用ビューです。"
        "ルール編集や一括反映は expenseBase（スプレッドシート / GAS）側で実行してください。"
    )

    sheet_url = _get_expense_base_url()

    with st.sidebar:
        st.header("🔧 監査ツール")
        if st.button("expenseBase を再読込（キャッシュ破棄）", use_container_width=True):
            clear_expense_cache()
            st.rerun()

        if sheet_url:
            st.link_button(
                "expenseBase を開く（編集・GAS反映）",
                url=sheet_url,
                use_container_width=True,
            )

    with st.spinner("expenseBase から監査データを読み込み中..."):
        bundle = load_expense_bundle()

    errors: list[str] = bundle.get("errors", [])
    if errors:
        with st.expander(f"読込エラー / 警告（{len(errors)}件）", expanded=True):
            for err in errors:
                st.error(err)

    ledger_df: pd.DataFrame = bundle.get("ledger_view", pd.DataFrame())
    triage_df: pd.DataFrame = bundle.get("triage_queue", pd.DataFrame())
    sync_log_df: pd.DataFrame = bundle.get("sync_log", pd.DataFrame())

    # --- 1. 同期・鮮度サマリー + 直リンク ---
    sync_info = get_latest_sync_info(sync_log_df)
    top_col1, top_col2 = st.columns([4, 1.3])
    with top_col1:
        st.info(
            f"最終同期: **{sync_info['timestamp'] or '-'}** | "
            f"対象月: **{sync_info['statement_month'] or '-'}** | "
            f"種別: **{sync_info['source_type'] or '-'}** | "
            f"状態: **{sync_info['status'] or '-'}**"
        )
    with top_col2:
        if sheet_url:
            st.link_button("↗ expenseBase を開く", url=sheet_url, use_container_width=True)

    # --- 2. サマリーKPI（4枚） ---
    pending_count = 0
    pending_amount = 0.0
    conflict_count = 0
    done_count = 0

    if not triage_df.empty and "status" in triage_df.columns:
        status_series = triage_df["status"].astype(str).str.strip().str.lower()
        pending_df = triage_df[status_series == "pending"]
        conflict_df = triage_df[status_series == "conflict"]
        done_df = triage_df[status_series.isin({"applied", "skipped"})]

        pending_count = int(len(pending_df))
        pending_amount = (
            float(pending_df["amount"].sum()) if "amount" in pending_df.columns else 0.0
        )
        conflict_count = int(len(conflict_df))
        done_count = int(len(done_df))

    unclassified_df = (
        ledger_df[ledger_df["group_name"] == UNCLASSIFIED_GROUP].copy()
        if not ledger_df.empty and "group_name" in ledger_df.columns
        else pd.DataFrame()
    )
    unclassified_count = int(len(unclassified_df))
    unclassified_amount = (
        float(unclassified_df["amount"].sum())
        if not unclassified_df.empty and "amount" in unclassified_df.columns
        else 0.0
    )

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "pending（未処理）",
        f"{pending_count} 件",
        delta=f"{pending_amount:,.0f} 円" if pending_amount > 0 else None,
        delta_color="off",
    )
    k2.metric("conflict（競合）", f"{conflict_count} 件")
    k3.metric("applied / skipped", f"{done_count} 件")
    k4.metric(
        "台帳の未分類残件",
        f"{unclassified_count} 件",
        delta=f"{unclassified_amount:,.0f} 円" if unclassified_amount > 0 else None,
        delta_color="off",
    )

    # --- 3. triage_queue ステータス別集計 & 明細テーブル ---
    st.subheader("📋 triage_queue 確認")
    if triage_df.empty:
        st.info("triage_queue のデータがありません。")
    else:
        status_summary = summarize_triage_status(triage_df)
        if not status_summary.empty:
            with st.expander("ステータス別件数・金額サマリー", expanded=False):
                st.dataframe(
                    status_summary.style.format({"amount": "{:,.0f}"}),
                    use_container_width=True,
                    hide_index=True,
                )

        f1, f2, f3 = st.columns([1.8, 1.2, 2.0])
        all_statuses = sorted(
            triage_df["status"].dropna().astype(str).str.strip().str.lower().unique().tolist()
        )
        default_statuses = [s for s in ("pending", "conflict") if s in all_statuses]
        if not default_statuses:
            default_statuses = all_statuses

        selected_statuses = f1.multiselect(
            "ステータス絞込",
            options=all_statuses,
            default=default_statuses,
            key="audit_triage_statuses",
        )

        month_options = ["すべて"]
        if "statement_month" in triage_df.columns:
            month_options += sorted(
                {
                    normalize_statement_month(m)
                    for m in triage_df["statement_month"].dropna().tolist()
                    if normalize_statement_month(m)
                },
                reverse=True,
            )
        selected_month = f2.selectbox(
            "対象月 (statement_month)",
            options=month_options,
            index=0,
            key="audit_triage_month",
        )
        keyword = f3.text_input(
            "店名・note検索",
            value="",
            key="audit_triage_keyword",
        ).strip().lower()

        filtered_triage = triage_df.copy()
        if selected_statuses:
            filtered_triage = filtered_triage[
                filtered_triage["status"].astype(str).str.strip().str.lower().isin(selected_statuses)
            ]
        else:
            filtered_triage = filtered_triage.iloc[0:0]

        if selected_month != "すべて" and "statement_month" in filtered_triage.columns:
            filtered_triage = filtered_triage[
                filtered_triage["statement_month"] == selected_month
            ]

        if keyword:
            search_cols = _pick_existing_cols(
                filtered_triage, ["merchant_raw", "note", "rule_pattern", "new_group_name"]
            )
            if search_cols:
                mask = pd.Series(False, index=filtered_triage.index)
                for col in search_cols:
                    mask |= (
                        filtered_triage[col]
                        .astype(str)
                        .str.lower()
                        .str.contains(keyword, na=False)
                    )
                filtered_triage = filtered_triage[mask]

        if "amount" in filtered_triage.columns:
            filtered_triage = filtered_triage.sort_values("amount", ascending=False)

        if filtered_triage.empty:
            st.info("条件に一致する triage_queue の行はありません。")
        else:
            show_triage_cols = _pick_existing_cols(
                filtered_triage,
                [
                    "status",
                    "statement_month",
                    "tx_date",
                    "merchant_raw",
                    "amount",
                    "action_type",
                    "new_group_name",
                    "new_subgroup_name",
                    "rule_pattern",
                    "note",
                ],
            )
            if not show_triage_cols:
                show_triage_cols = list(filtered_triage.columns)

            fmt = {"amount": "{:,.0f}"} if "amount" in show_triage_cols else {}
            st.dataframe(
                filtered_triage[show_triage_cols].style.format(fmt),
                use_container_width=True,
                hide_index=True,
            )

    # --- 4. 下段タブ（未分類明細 / sync_log 履歴） ---
    st.divider()
    tab_unclass, tab_sync = st.tabs(["🧩 台帳の未分類明細", "🕒 sync_log 実行履歴"])

    with tab_unclass:
        if unclassified_df.empty:
            st.success("現在、ledger_view に未分類の明細はありません。")
        else:
            unclass_sorted = unclassified_df.sort_values("amount", ascending=False)
            show_unclass_cols = _pick_existing_cols(
                unclass_sorted,
                [
                    "statement_month",
                    "tx_date",
                    "merchant_raw",
                    "amount",
                    "group_name",
                    "subgroup_name",
                    "source_type",
                ],
            )
            if not show_unclass_cols:
                show_unclass_cols = list(unclass_sorted.columns)

            fmt = {"amount": "{:,.0f}"} if "amount" in show_unclass_cols else {}
            st.dataframe(
                unclass_sorted[show_unclass_cols].style.format(fmt),
                use_container_width=True,
                hide_index=True,
            )

    with tab_sync:
        if sync_log_df.empty:
            st.info("sync_log の履歴がありません。")
        else:
            sync_disp = sync_log_df.iloc[::-1].copy()
            fmt_sync = {}
            for col in ("row_count", "total_amount"):
                if col in sync_disp.columns:
                    fmt_sync[col] = "{:,.0f}"
            st.dataframe(
                sync_disp.style.format(fmt_sync),
                use_container_width=True,
                hide_index=True,
            )