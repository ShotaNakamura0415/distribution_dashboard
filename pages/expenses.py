from __future__ import annotations

import pandas as pd
import plotly.express as px
import streamlit as st

from services.expense_service import (
    clear_expense_cache,
    get_latest_bank_balance,
    get_latest_daily_brief,
    get_latest_sync_info,
    load_expense_bundle,
    normalize_statement_month,
    summarize_bank_monthly,
    summarize_group_expenses,
    summarize_monthly_expenses,
    trigger_gas_pipeline,
)

REIMBURSEMENT_GROUP = "立替・精算"
UNCLASSIFIED_GROUP = "未分類"


def _resolve_columns(ledger_df: pd.DataFrame) -> dict[str, str | None]:
    """ledger_view の列名ゆらぎを吸収して解決する。"""
    cols = set(ledger_df.columns)

    def _pick(*candidates: str) -> str | None:
        for c in candidates:
            if c in cols:
                return c
        return None

    return {
        "month": _pick("statement_month", "請求月"),
        "date": _pick("tx_date", "利用日"),
        "merchant": _pick("merchant_raw", "merchant_norm", "利用店名・商品名"),
        "amount": _pick("amount", "利用金額"),
        "group": _pick("group_name", "カテゴリ"),
        "subgroup": _pick("subgroup_name", "サブカテゴリ"),
        "source": _pick("source_type", "source_file", "データ元"),
        "fp": _pick("tx_fingerprint"),
    }


def _render_daily_brief_section(brief_df: pd.DataFrame) -> None:
    """daily_brief_log の最新ブリーフカードと日次推移グラフ（2日分以上）を描画する。"""
    latest = get_latest_daily_brief(brief_df)
    if latest is None:
        return

    st.subheader("🤖 日次AI余力防衛ブリーフ")

    level = latest["level"]
    header_line = (
        f"**ステータス: {level}** ｜ 基準日: {latest['brief_date']} "
        f"（更新: {latest['run_at']}）"
    )
    comment_body = latest["ai_comment"] or "AIコメントなし"
    box_text = f"{header_line}\n\n{comment_body}"
    if latest["alert_reasons"]:
        box_text += f"\n\n検知理由: {latest['alert_reasons']}"

    if level == "警戒":
        st.error(box_text)
    elif level == "注意":
        st.warning(box_text)
    elif level == "正常":
        st.success(box_text)
    else:
        st.info(box_text)

    pace_sign = "+" if latest["pace_diff_pct"] >= 0 else ""
    m1, m2, m3, m4 = st.columns(4)
    m1.metric(
        f"予測余力（{latest['defense_month']}防衛）",
        f"{latest['projected_bank_surplus']:,.0f} 円",
        delta=f"現時点: {latest['current_bank_surplus']:,.0f} 円",
        delta_color="off",
    )
    m2.metric(
        f"カード着地予測（{latest['pace_statement_month']}請求）",
        f"{latest['projected_card_total']:,.0f} 円",
        delta=f"予算比 {pace_sign}{latest['pace_diff_pct']:.0f}% / 予算 {latest['card_monthly_budget']:,.0f} 円",
        delta_color="off",
    )
    m3.metric(
        "1日あたり上限目安",
        f"{latest['daily_safe_spend']:,.0f} 円/日",
        delta=f"累計: {latest['card_total']:,.0f} 円",
        delta_color="off",
    )
    m4.metric(
        "未分類明細 (inbox)",
        f"{latest['unclassified_count']} 件",
        delta="mobile_inbox 残件",
        delta_color="off",
    )

    if len(brief_df) >= 2:
        t1, t2 = st.columns(2)
        with t1:
            fig_surplus = px.line(
                brief_df,
                x="brief_date",
                y="projected_bank_surplus",
                markers=True,
                labels={
                    "brief_date": "日付",
                    "projected_bank_surplus": "着地ベース予測余力(円)",
                },
                title="着地ベース予測余力の日次推移",
            )
            fig_surplus.update_xaxes(type="category")
            fig_surplus.add_hline(y=0, line_dash="dash", line_color="red")
            st.plotly_chart(fig_surplus, use_container_width=True)

        with t2:
            fig_card = px.line(
                brief_df,
                x="brief_date",
                y="projected_card_total",
                markers=True,
                labels={
                    "brief_date": "日付",
                    "projected_card_total": "カード月末着地予測(円)",
                },
                title="カード月末着地予測の日次推移",
            )
            fig_card.update_xaxes(type="category")
            if latest["card_monthly_budget"] > 0:
                fig_card.add_hline(
                    y=latest["card_monthly_budget"],
                    line_dash="dash",
                    line_color="orange",
                    annotation_text="月間予算",
                )
            st.plotly_chart(fig_card, use_container_width=True)


def render_expenses_page() -> None:
    st.title("💳 支出モニタリング")
    st.caption(
        "expenseBase（Google Sheets）の ledger_view / bank_tx_raw / sync_log / daily_brief_log を参照し、"
        "カード支出・銀行実支出・メインバンク残高の把握と投資余力シミュレーターへの受け渡し額を算出します。"
    )

    with st.sidebar:
        st.header("🧾 支出データ設定")
        if st.button("expenseBase を再読込（キャッシュ破棄）", use_container_width=True):
            clear_expense_cache()
            st.rerun()

        st.divider()
        st.subheader("⚡ GAS 手動実行")
        send_brief_email = st.checkbox(
            "実行時にGmail通知も送る",
            value=False,
            key="exp_gas_send_email",
        )
        if st.button("🔄 CSV取込＋ブリーフ再実行", use_container_width=True, type="primary"):
            with st.spinner("GASでCSV取込とブリーフ再計算を実行中..."):
                try:
                    res = trigger_gas_pipeline(send_email=send_brief_email)
                    st.session_state["gas_pipeline_result"] = res
                    clear_expense_cache()
                    st.rerun()
                except Exception as exc:
                    st.session_state["gas_pipeline_result"] = {
                        "ok": False,
                        "error": str(exc),
                    }

        st.divider()
        exclude_reimbursement = st.toggle(
            f"「{REIMBURSEMENT_GROUP}」を除外",
            value=True,
            key="exp_exclude_reimbursement",
        )
        include_unclassified_in_forecast = st.toggle(
            "支出見込に「未分類」を含める（保守的）",
            value=True,
            key="exp_include_unclassified",
        )

    # 手動実行結果のフィードバック表示（1回のみ表示して消去）
    pipeline_res = st.session_state.pop("gas_pipeline_result", None)
    if pipeline_res:
        if pipeline_res.get("ok"):
            steps = pipeline_res.get("steps", {})
            detail_parts = [
                f"カードCSV: {steps.get('card_csv', {}).get('message', '-')}",
                f"銀行CSV: {steps.get('bank_csv', {}).get('message', '-')}",
                f"ブリーフ: {steps.get('daily_brief', {}).get('message', '-')}",
            ]
            st.success(
                f"GAS手動実行が完了しました（{pipeline_res.get('executed_at', '')}）｜ "
                + " / ".join(detail_parts)
            )
            step_errors = [
                f"{k}: {v.get('message')}"
                for k, v in steps.items()
                if isinstance(v, dict) and v.get("status") == "error"
            ]
            if step_errors:
                st.warning("一部ステップでエラーが発生しました: " + " | ".join(step_errors))
        else:
            st.error(f"GAS手動実行に失敗しました: {pipeline_res.get('error', '不明なエラー')}")

    with st.spinner("expenseBase から支出・銀行データを読み込み中..."):
        bundle = load_expense_bundle()

    errors: list[str] = bundle.get("errors", [])
    if errors:
        with st.expander(f"読込エラー / 警告（{len(errors)}件）", expanded=True):
            for err in errors:
                st.error(err)

    ledger_df: pd.DataFrame = bundle.get("ledger_view", pd.DataFrame())
    triage_df: pd.DataFrame = bundle.get("triage_queue", pd.DataFrame())
    sync_log_df: pd.DataFrame = bundle.get("sync_log", pd.DataFrame())
    bank_df: pd.DataFrame = bundle.get("bank_tx_raw", pd.DataFrame())
    brief_df: pd.DataFrame = bundle.get("daily_brief_log", pd.DataFrame())

    if ledger_df.empty and bank_df.empty:
        st.info(
            "ledger_view / bank_tx_raw のデータが空か、取得できませんでした。"
            "Secrets の spreadsheet_id およびサービスアカウントの共有権限を確認してください。"
        )
        return

    # --- 1. 同期・鮮度バナー ---
    sync_info = get_latest_sync_info(sync_log_df)
    pending_count = 0
    conflict_count = 0
    if not triage_df.empty and "status" in triage_df.columns:
        status_series = triage_df["status"].astype(str).str.lower()
        pending_count = int((status_series == "pending").sum())
        conflict_count = int((status_series == "conflict").sum())

    ts_display = sync_info["timestamp"]
    if ts_display == "-" and sync_info.get("last_success_timestamp", "-") != "-":
        ts_display = f"- (最終成功: {sync_info['last_success_timestamp']})"

    st.info(
        f"最終同期: **{ts_display or '-'}** | "
        f"対象月: **{sync_info['statement_month'] or '-'}** | "
        f"種別: **{sync_info['source_type'] or '-'}** | "
        f"状態: **{sync_info['status'] or '-'}** | "
        f"triage残件: **pending {pending_count}件 / conflict {conflict_count}件**"
    )

    # --- 1.5. 日次AI余力防衛ブリーフ（daily_brief_log） ---
    _render_daily_brief_section(brief_df)

    # --- 2. 対象月の選択 ---
    months = sorted(
        {
            normalize_statement_month(m)
            for m in ledger_df["statement_month"].dropna().tolist()
            if normalize_statement_month(m)
        }
    ) if not ledger_df.empty and "statement_month" in ledger_df.columns else []

    if not months:
        st.warning("有効な statement_month が見つかりません。")
        return

    default_month_idx = len(months) - 1
    prev_month = st.session_state.get("selected_statement_month")
    if prev_month in months:
        default_month_idx = months.index(prev_month)

    selected_month = st.selectbox(
        "対象請求月 (statement_month)",
        options=months,
        index=default_month_idx,
        key="exp_selected_month",
    )
    st.session_state["selected_statement_month"] = selected_month

    month_df = ledger_df[ledger_df["statement_month"] == selected_month].copy()
    month_filtered_df = month_df.copy()
    if exclude_reimbursement:
        month_filtered_df = month_filtered_df[
            month_filtered_df["group_name"] != REIMBURSEMENT_GROUP
        ]

    # 投資余力シミュレーターへ渡す支出見込の算出
    forecast_df = month_filtered_df.copy()
    if not include_unclassified_in_forecast:
        forecast_df = forecast_df[forecast_df["group_name"] != UNCLASSIFIED_GROUP]

    total_raw_month = float(month_df["amount"].sum()) if not month_df.empty else 0.0
    total_filtered_month = (
        float(month_filtered_df["amount"].sum()) if not month_filtered_df.empty else 0.0
    )
    reimbursement_month = (
        float(
            month_df[month_df["group_name"] == REIMBURSEMENT_GROUP]["amount"].sum()
        )
        if not month_df.empty
        else 0.0
    )
    unclassified_df = (
        month_df[month_df["group_name"] == UNCLASSIFIED_GROUP]
        if not month_df.empty
        else pd.DataFrame()
    )
    unclassified_count = int(len(unclassified_df))
    unclassified_amount = (
        float(unclassified_df["amount"].sum()) if not unclassified_df.empty else 0.0
    )
    expected_expense = float(forecast_df["amount"].sum()) if not forecast_df.empty else 0.0

    # --- 銀行データの集計 ---
    bank_latest = get_latest_bank_balance(bank_df)
    bank_monthly = summarize_bank_monthly(bank_df)
    latest_brief = get_latest_daily_brief(brief_df)

    bank_target_month = "-"
    bank_expense_month = 0.0
    bank_income_month = 0.0
    bank_card_settlement_month = 0.0
    if not bank_monthly.empty:
        matched_bank = bank_monthly[bank_monthly["tx_month"] == selected_month]
        if not matched_bank.empty:
            bank_row = matched_bank.iloc[-1]
        else:
            bank_row = bank_monthly.iloc[-1]
        bank_target_month = str(bank_row["tx_month"])
        bank_expense_month = float(bank_row["bank_expense"])
        bank_income_month = float(bank_row["bank_income"])
        bank_card_settlement_month = float(bank_row["card_settlement"])

    # 共有契約（投資余力シミュレーター向け）
    st.session_state["expense_forecast_summary"] = {
        "statement_month": selected_month,
        "exclude_reimbursement": exclude_reimbursement,
        "include_unclassified": include_unclassified_in_forecast,
        "expected_expense": expected_expense,
        "raw_total": total_raw_month,
        "reimbursement_amount": reimbursement_month,
        "unclassified_count": unclassified_count,
        "unclassified_amount": unclassified_amount,
        "bank_latest_balance": bank_latest["balance"],
        "bank_latest_tx_date": bank_latest["tx_date"],
        "bank_target_month": bank_target_month,
        "bank_expense_month": bank_expense_month,
        "defense_month": latest_brief["defense_month"] if latest_brief else "-",
        "remaining_bank_fixed_outflow": (
            latest_brief["remaining_bank_fixed_outflow"]
            if latest_brief
            else bank_expense_month
        ),
    }

    # --- 3. KPI（上段：メインバンク / 下段：カード支出） ---
    if not bank_df.empty:
        st.subheader("🏦 メインバンク概況")
        b1, b2, b3, b4 = st.columns(4)
        b1.metric(
            "メインバンク最新残高",
            f"{bank_latest['balance']:,.0f} 円",
            delta=f"最終取引日: {bank_latest['tx_date']}",
            delta_color="off",
        )
        b2.metric(
            f"{bank_target_month} 銀行実支出",
            f"{bank_expense_month:,.0f} 円",
            delta="ローン・iDeCo・ATM等（カード引落除外）",
            delta_color="off",
        )
        b3.metric(
            f"{bank_target_month} 銀行入金合計",
            f"{bank_income_month:,.0f} 円",
        )
        b4.metric(
            f"{bank_target_month} カード引落（除外済）",
            f"{bank_card_settlement_month:,.0f} 円",
        )

    st.subheader(f"💳 カード支出概況（{selected_month}）")
    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        f"{selected_month} カード支出合計",
        f"{total_filtered_month:,.0f} 円",
        delta=f"立替除外 -{reimbursement_month:,.0f} 円"
        if exclude_reimbursement and reimbursement_month > 0
        else None,
        delta_color="off",
    )
    k2.metric("余力計算への引渡額（カード）", f"{expected_expense:,.0f} 円")
    k3.metric(
        "未分類残件",
        f"{unclassified_count} 件",
        delta=f"{unclassified_amount:,.0f} 円" if unclassified_amount > 0 else None,
        delta_color="off",
    )
    k4.metric("立替・精算（参考）", f"{reimbursement_month:,.0f} 円")

    # --- 4. グラフ（カード月次推移 ＆ カテゴリ別内訳） ---
    monthly_summary = summarize_monthly_expenses(
        ledger_df,
        exclude_reimbursement=exclude_reimbursement,
        reimbursement_group=REIMBURSEMENT_GROUP,
    )
    group_summary = summarize_group_expenses(
        ledger_df,
        statement_month=selected_month,
        exclude_reimbursement=exclude_reimbursement,
        reimbursement_group=REIMBURSEMENT_GROUP,
    )

    g_col1, g_col2 = st.columns([1.3, 1.0])
    with g_col1:
        st.subheader("📈 カード月次支出推移（昇順）")
        if monthly_summary.empty:
            st.info("月次集計データがありません。")
        else:
            fig_m = px.bar(
                monthly_summary,
                x="statement_month",
                y="amount",
                text_auto=".0f",
                labels={"statement_month": "請求月", "amount": "支出額(円)"},
            )
            st.plotly_chart(fig_m, use_container_width=True)

    with g_col2:
        st.subheader(f"🧩 カテゴリ別内訳（{selected_month}）")
        if group_summary.empty:
            st.info("カテゴリ集計データがありません。")
        else:
            fig_g = px.bar(
                group_summary.sort_values("amount", ascending=True),
                x="amount",
                y="group_name",
                orientation="h",
                text_auto=".0f",
                labels={"amount": "支出額(円)", "group_name": "カテゴリ"},
            )
            st.plotly_chart(fig_g, use_container_width=True)

    # --- 5. メインバンク月次推移・実支出明細 ---
    if not bank_df.empty and not bank_monthly.empty:
        st.divider()
        st.subheader("🏦 メインバンク月次推移（実支出・月末残高）")
        bg1, bg2 = st.columns(2)
        with bg1:
            fig_bank_exp = px.bar(
                bank_monthly,
                x="tx_month",
                y="bank_expense",
                text_auto=".0f",
                labels={"tx_month": "取引月", "bank_expense": "銀行実支出(円)"},
                title="月次銀行実支出（カード引落・証券振替除外）",
            )
            st.plotly_chart(fig_bank_exp, use_container_width=True)

        with bg2:
            fig_bank_bal = px.line(
                bank_monthly,
                x="tx_month",
                y="month_end_balance",
                markers=True,
                labels={"tx_month": "取引月", "month_end_balance": "月末残高(円)"},
                title="月末残高推移",
            )
            st.plotly_chart(fig_bank_bal, use_container_width=True)

        with st.expander(f"🏦 銀行明細一覧（{bank_target_month}）", expanded=False):
            only_bank_expense = st.checkbox(
                "銀行実支出のみ表示（カード引落・入金・証券振替を除外）",
                value=True,
                key="exp_bank_only_expense",
            )
            bank_detail_df = bank_df[bank_df["tx_month"] == bank_target_month].copy()
            if only_bank_expense:
                bank_detail_df = bank_detail_df[
                    (~bank_detail_df["exclude_from_expense"]) & (bank_detail_df["amount"] < 0)
                ]
            bank_detail_df = bank_detail_df.sort_values(
                by=["tx_date", "_row_order"], ascending=[False, False]
            )
            if bank_detail_df.empty:
                st.info("該当月の銀行明細はありません。")
            else:
                bank_show_cols = [
                    c
                    for c in [
                        "tx_date",
                        "description_norm",
                        "amount",
                        "balance_after",
                        "flow_type",
                        "exclude_from_expense",
                    ]
                    if c in bank_detail_df.columns
                ]
                st.dataframe(
                    bank_detail_df[bank_show_cols].style.format(
                        {"amount": "{:,.0f}", "balance_after": "{:,.0f}"}
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

    # --- 6. カード明細テーブル（検索・未分類フィルタ・高額順） ---
    st.divider()
    st.subheader(f"📋 カード明細一覧（{selected_month}）")
    f_col1, f_col2, f_col3 = st.columns([1.5, 1.2, 2.0])
    group_options = ["すべて"] + sorted(
        month_df["group_name"].dropna().astype(str).unique().tolist()
    )
    selected_group = f_col1.selectbox("カテゴリ絞込", options=group_options, key="exp_group_filter")
    only_unclassified = f_col2.checkbox("未分類のみ表示", value=False, key="exp_only_unclass")
    keyword = f_col3.text_input("店名・摘要検索", value="", key="exp_keyword").strip().lower()

    detail_df = month_df.copy()
    if exclude_reimbursement and selected_group == "すべて":
        detail_df = detail_df[detail_df["group_name"] != REIMBURSEMENT_GROUP]
    if selected_group != "すべて":
        detail_df = detail_df[detail_df["group_name"] == selected_group]
    if only_unclassified:
        detail_df = detail_df[detail_df["group_name"] == UNCLASSIFIED_GROUP]

    col_map = _resolve_columns(detail_df)
    merchant_col = col_map["merchant"]
    if keyword and merchant_col:
        detail_df = detail_df[
            detail_df[merchant_col].astype(str).str.lower().str.contains(keyword, na=False)
        ]

    detail_df = detail_df.sort_values("amount", ascending=False)
    if detail_df.empty:
        st.info("条件に一致する明細はありません。")
        return

    show_cols = [
        c
        for c in [
            col_map["month"],
            col_map["date"],
            col_map["group"],
            col_map["subgroup"],
            merchant_col,
            col_map["amount"],
            col_map["source"],
        ]
        if c and c in detail_df.columns
    ]

    format_dict = {}
    if col_map["amount"] and col_map["amount"] in show_cols:
        format_dict[col_map["amount"]] = "{:,.0f}"

    st.dataframe(
        detail_df[show_cols].style.format(format_dict),
        use_container_width=True,
        hide_index=True,
    )