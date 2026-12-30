from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from services.expense_service import (
    clear_expense_cache,
    get_latest_bank_balance,
    load_expense_bundle,
    normalize_statement_month,
    summarize_bank_monthly,
)

REIMBURSEMENT_GROUP = "立替・精算"
UNCLASSIFIED_GROUP = "未分類"
TAX_RATE_TAXABLE = 0.20315
DEFAULT_MIN_RESERVE = 300_000
DEFAULT_NISA_REMAINING = 2_400_000


def _compute_defaults(
    bundle: dict,
    bank_cost_mode: str,
) -> dict:
    """expenseBase のデータと session_state からシミュレータ初期値を算出する。"""
    ledger_df: pd.DataFrame = bundle.get("ledger_view", pd.DataFrame())
    bank_df: pd.DataFrame = bundle.get("bank_tx_raw", pd.DataFrame())

    # 1. メインバンク最新残高と銀行実支出
    bank_latest = get_latest_bank_balance(bank_df)
    bank_monthly = summarize_bank_monthly(bank_df)

    bank_balance = float(bank_latest.get("balance", 0.0))
    bank_latest_date = str(bank_latest.get("tx_date", "-"))

    bank_expense_default = 0.0
    bank_expense_label = "データなし"
    if not bank_monthly.empty:
        if bank_cost_mode == "直近3か月平均":
            recent = bank_monthly.tail(3)
            bank_expense_default = float(recent["bank_expense"].mean())
            bank_expense_label = f"直近{len(recent)}か月平均 ({recent.iloc[0]['tx_month']}〜{recent.iloc[-1]['tx_month']})"
        else:
            latest_row = bank_monthly.iloc[-1]
            bank_expense_default = float(latest_row["bank_expense"])
            bank_expense_label = f"直近月実績 ({latest_row['tx_month']})"

    # 2. カード引落予定額（支出ページの共有契約があれば優先、なければ ledger_view 最新月）
    shared = st.session_state.get("expense_forecast_summary")
    if isinstance(shared, dict) and shared.get("statement_month"):
        card_month = str(shared["statement_month"])
        card_expense_default = float(shared.get("expected_expense", 0.0))
        card_source_note = f"支出ページ連携 ({card_month})"
    else:
        card_month = "-"
        card_expense_default = 0.0
        card_source_note = "ledger_view データなし"
        if not ledger_df.empty and "statement_month" in ledger_df.columns:
            months = sorted(
                {
                    normalize_statement_month(m)
                    for m in ledger_df["statement_month"].dropna().tolist()
                    if normalize_statement_month(m)
                }
            )
            if months:
                card_month = months[-1]
                month_df = ledger_df[ledger_df["statement_month"] == card_month].copy()
                if "group_name" in month_df.columns:
                    month_df = month_df[month_df["group_name"] != REIMBURSEMENT_GROUP]
                card_expense_default = float(month_df["amount"].sum())
                card_source_note = f"ledger_view 最新月・立替除外 ({card_month})"

    return {
        "bank_balance": int(round(bank_balance)),
        "bank_latest_date": bank_latest_date,
        "card_expense": int(round(card_expense_default)),
        "card_month": card_month,
        "card_source_note": card_source_note,
        "bank_expense": int(round(bank_expense_default)),
        "bank_expense_label": bank_expense_label,
    }


def _apply_defaults_to_state(defaults: dict) -> None:
    """入力ウィジェット用の session_state を最新デフォルト値で上書きする。"""
    st.session_state["sim_bank_balance"] = defaults["bank_balance"]
    st.session_state["sim_broker_cash"] = 0
    st.session_state["sim_planned_income"] = 0
    st.session_state["sim_card_expense"] = defaults["card_expense"]
    st.session_state["sim_bank_expense"] = defaults["bank_expense"]
    st.session_state["sim_special_expense"] = 0
    st.session_state["sim_min_reserve"] = DEFAULT_MIN_RESERVE


def _build_waterfall_chart(
    bank_balance: int,
    broker_cash: int,
    planned_income: int,
    card_expense: int,
    bank_expense: int,
    special_expense: int,
    min_reserve: int,
    investable_surplus: int,
) -> go.Figure:
    labels: list[str] = ["メインバンク残高"]
    values: list[int] = [bank_balance]
    measures: list[str] = ["absolute"]

    if broker_cash > 0:
        labels.append("証券買付余力")
        values.append(broker_cash)
        measures.append("relative")

    if planned_income > 0:
        labels.append("予定入金")
        values.append(planned_income)
        measures.append("relative")

    labels.extend(["カード引落予定", "銀行固定支出見込"])
    values.extend([-card_expense, -bank_expense])
    measures.extend(["relative", "relative"])

    if special_expense > 0:
        labels.append("特別支出枠")
        values.append(-special_expense)
        measures.append("relative")

    labels.extend(["最低維持残高", "投資可能余力"])
    values.extend([-min_reserve, investable_surplus])
    measures.extend(["relative", "total"])

    text_labels = [f"{v:+,.0f}円" if m == "relative" else f"{v:,.0f}円" for v, m in zip(values, measures)]

    fig = go.Figure(
        go.Waterfall(
            orientation="v",
            measure=measures,
            x=labels,
            y=values,
            text=text_labels,
            textposition="outside",
            connector={"line": {"color": "rgba(128,128,128,0.4)"}},
            increasing={"marker": {"color": "#2E7D32"}},
            decreasing={"marker": {"color": "#C62828"}},
            totals={
                "marker": {
                    "color": "#1565C0" if investable_surplus >= 0 else "#B71C1C"
                }
            },
        )
    )
    fig.update_layout(
        height=420,
        margin=dict(t=30, b=20, l=10, r=10),
        yaxis_title="金額（円）",
        yaxis_tickformat=",",
        showlegend=False,
    )
    fig.add_hline(y=0, line_width=1, line_dash="dash", line_color="gray")
    return fig


def render_surplus_sim_page() -> None:
    st.title("💰 余力＆買い増しシミュレータ")
    st.caption(
        "メインバンク最新残高と直近1回分の引き落とし見込（カード＋銀行固定支出）から、"
        "安全に投資へ回せる余力と買い増し後の配当増加額を試算します。"
    )

    with st.sidebar:
        st.header("⚙️ シミュレータ設定")
        if st.button("expenseBase を再読込（キャッシュ破棄）", use_container_width=True):
            clear_expense_cache()
            st.session_state.pop("sim_initialized", None)
            st.rerun()

        bank_cost_mode = st.radio(
            "銀行固定支出の初期値ベース",
            options=["直近月実績", "直近3か月平均"],
            index=0,
            key="sim_bank_cost_mode",
        )

    with st.spinner("expenseBase から最新残高・支出データを読み込み中..."):
        bundle = load_expense_bundle()

    errors: list[str] = bundle.get("errors", [])
    if errors:
        with st.expander(f"読込エラー / 警告（{len(errors)}件）", expanded=True):
            for err in errors:
                st.error(err)

    defaults = _compute_defaults(bundle, bank_cost_mode=bank_cost_mode)

    # 初回またはモード変更時にデフォルト値を反映
    prev_mode = st.session_state.get("sim_prev_bank_cost_mode")
    if not st.session_state.get("sim_initialized"):
        _apply_defaults_to_state(defaults)
        st.session_state["sim_initialized"] = True
        st.session_state["sim_prev_bank_cost_mode"] = bank_cost_mode
    elif prev_mode != bank_cost_mode:
        st.session_state["sim_bank_expense"] = defaults["bank_expense"]
        st.session_state["sim_prev_bank_cost_mode"] = bank_cost_mode

    # 基準データの鮮度バナー
    st.info(
        f"基準データ — メインバンク最終取引日: **{defaults['bank_latest_date']}** "
        f"（残高 **{defaults['bank_balance']:,.0f} 円**） | "
        f"カード引落参照: **{defaults['card_source_note']}** | "
        f"銀行支出参照: **{defaults['bank_expense_label']}**"
    )

    # --- 1. 前提パラメータ入力 ---
    header_col, btn_col = st.columns([3.5, 1.0])
    with header_col:
        st.subheader("1️⃣ キャッシュフロー前提（直近1回分の引き落としベース）")
    with btn_col:
        if st.button("最新データでリセット", use_container_width=True):
            _apply_defaults_to_state(defaults)
            st.rerun()

    in_col1, in_col2, in_col3 = st.columns(3)
    with in_col1:
        st.markdown("**プラス要因（手元キャッシュ）**")
        bank_balance = int(
            st.number_input(
                "メインバンク現在残高（円）",
                step=10_000,
                key="sim_bank_balance",
            )
        )
        broker_cash = int(
            st.number_input(
                "証券口座の買付余力（円・任意）",
                min_value=0,
                step=10_000,
                key="sim_broker_cash",
            )
        )
        planned_income = int(
            st.number_input(
                "引き落とし前の予定入金（円・任意）",
                min_value=0,
                step=10_000,
                key="sim_planned_income",
                help="今すぐ判定する場合は 0、次回給与や配当の着金を見込む場合はその額を入力",
            )
        )

    with in_col2:
        st.markdown("**マイナス要因（直近1回分の出費）**")
        card_expense = int(
            st.number_input(
                "カード引落予定額（円）",
                min_value=0,
                step=10_000,
                key="sim_card_expense",
            )
        )
        bank_expense = int(
            st.number_input(
                "銀行固定支出見込（円）",
                min_value=0,
                step=10_000,
                key="sim_bank_expense",
                help="住宅ローン・iDeCo・保険・ATM引出など（カード引落除外済）",
            )
        )
        special_expense = int(
            st.number_input(
                "特別支出枠（円・任意）",
                min_value=0,
                step=10_000,
                key="sim_special_expense",
                help="旅行・車検・税金・大型購入など直近で控える単発支出",
            )
        )

    with in_col3:
        st.markdown("**安全ライン（生活防衛バッファ）**")
        min_reserve = int(
            st.number_input(
                "最低維持残高（円）",
                min_value=0,
                step=50_000,
                key="sim_min_reserve",
                help="引き落とし完了後に口座へ必ず残しておく安全残高",
            )
        )

    # --- 2. 余力計算 ---
    total_cash_available = bank_balance + broker_cash + planned_income
    total_planned_outflow = card_expense + bank_expense + special_expense
    balance_after_outflow = total_cash_available - total_planned_outflow
    investable_surplus = balance_after_outflow - min_reserve
    safe_buy_cap = max(0, investable_surplus)

    # --- 3. 結論KPI（4枚） ---
    st.divider()
    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "利用可能キャッシュ合計",
        f"{total_cash_available:,.0f} 円",
        delta=f"銀行 {bank_balance:,.0f} 円",
        delta_color="off",
    )
    k2.metric(
        "直近1回分の予定支出合計",
        f"{total_planned_outflow:,.0f} 円",
        delta=f"カード {card_expense:,.0f} + 銀行 {bank_expense:,.0f}",
        delta_color="off",
    )
    k3.metric(
        "引落後の着地残高（投資前）",
        f"{balance_after_outflow:,.0f} 円",
        delta=f"最低維持ライン比 {investable_surplus:+,.0f} 円",
        delta_color="normal" if investable_surplus >= 0 else "inverse",
    )
    k4.metric(
        "投資可能余力（安全枠）",
        f"{safe_buy_cap:,.0f} 円",
        delta="投資可能" if investable_surplus > 0 else "バッファ不足（見送り推奨）",
        delta_color="normal" if investable_surplus > 0 else "inverse",
    )

    if investable_surplus < 0:
        st.warning(
            f"直近1回分の引き落としと最低維持残高（{min_reserve:,.0f} 円）を考慮すると、"
            f"**{abs(investable_surplus):,.0f} 円不足**しています。"
            "予定入金（次回給与など）を待つか、最低維持残高・支出前提を見直してください。"
        )

    # --- 4. ウォーターフォールチャート ---
    st.subheader("2️⃣ 余力算出内訳（ウォーターフォール）")
    fig_wf = _build_waterfall_chart(
        bank_balance=bank_balance,
        broker_cash=broker_cash,
        planned_income=planned_income,
        card_expense=card_expense,
        bank_expense=bank_expense,
        special_expense=special_expense,
        min_reserve=min_reserve,
        investable_surplus=investable_surplus,
    )
    st.plotly_chart(fig_wf, use_container_width=True)

    # --- 5. 買い増し効果シミュレータ ---
    st.divider()
    st.subheader("3️⃣ 買い増し効果シミュレータ")

    s_col1, s_col2 = st.columns([1.2, 1.0])
    with s_col1:
        default_buy = min(safe_buy_cap, 100_000) if safe_buy_cap > 0 else 0
        buy_amount = int(
            st.number_input(
                "今回の買い増し予定額（円）",
                min_value=0,
                value=default_buy,
                step=10_000,
                key="sim_buy_amount",
            )
        )
        expected_yield_pct = float(
            st.slider(
                "想定配当・分配利回り（税引前・%）",
                min_value=0.5,
                max_value=8.0,
                value=4.0,
                step=0.1,
                key="sim_expected_yield",
            )
        )
        account_type = st.radio(
            "購入口座区分",
            options=["NISA 成長投資枠（非課税）", "特定口座（税率 20.315%）"],
            horizontal=True,
            key="sim_account_type",
        )
        nisa_remaining = int(
            st.number_input(
                "NISA 成長投資枠の残り枠（円・参考）",
                min_value=0,
                value=DEFAULT_NISA_REMAINING,
                step=100_000,
                key="sim_nisa_remaining",
            )
        )

    is_nisa = account_type.startswith("NISA")
    tax_multiplier = 1.0 if is_nisa else (1.0 - TAX_RATE_TAXABLE)
    annual_gross_div = buy_amount * (expected_yield_pct / 100.0)
    annual_net_div = annual_gross_div * tax_multiplier
    monthly_net_div = annual_net_div / 12.0

    post_buy_balance = balance_after_outflow - buy_amount
    post_buy_buffer_diff = post_buy_balance - min_reserve

    with s_col2:
        st.markdown("**買い増しシミュレーション結果**")
        r1, r2 = st.columns(2)
        r1.metric("年間配当増（税引後）", f"+{annual_net_div:,.0f} 円 / 年")
        r2.metric("月平均キャッシュフロー増", f"+{monthly_net_div:,.0f} 円 / 月")

        r3, r4 = st.columns(2)
        r3.metric(
            "買い増し後の着地残高",
            f"{post_buy_balance:,.0f} 円",
            delta=f"最低維持ライン比 {post_buy_buffer_diff:+,.0f} 円",
            delta_color="normal" if post_buy_buffer_diff >= 0 else "inverse",
        )
        r4.metric(
            "実効利回り（税引後）",
            f"{expected_yield_pct * tax_multiplier:.2f} %",
        )

        if buy_amount > safe_buy_cap:
            st.error(
                f"買い増し予定額（{buy_amount:,.0f} 円）が安全余力（{safe_buy_cap:,.0f} 円）を "
                f"**{buy_amount - safe_buy_cap:,.0f} 円超過**しています。"
            )
        elif buy_amount > 0:
            st.success(
                f"安全枠内です。買い増し後も最低維持残高に加えて "
                f"**{post_buy_buffer_diff:,.0f} 円** の余裕が残ります。"
            )

        if is_nisa and buy_amount > nisa_remaining:
            st.warning(
                f"NISA 成長投資枠の残り（{nisa_remaining:,.0f} 円）を "
                f"**{buy_amount - nisa_remaining:,.0f} 円超過**します。"
            )

    # 買い増し額ごとのクイック比較テーブル
    if safe_buy_cap > 0:
        st.caption("参考：安全余力に対する配分パターン別シミュレーション")
        ratios = [0.25, 0.50, 0.75, 1.00]
        rows = []
        for ratio in ratios:
            amt = int((safe_buy_cap * ratio) // 10_000 * 10_000)
            if amt <= 0:
                continue
            net_yr = amt * (expected_yield_pct / 100.0) * tax_multiplier
            rows.append(
                {
                    "余力使用率": f"{int(ratio * 100)}%",
                    "買い増し額(円)": amt,
                    "年間配当増・税引後(円)": round(net_yr),
                    "月平均増・税引後(円)": round(net_yr / 12.0),
                    "買い増し後着地残高(円)": balance_after_outflow - amt,
                }
            )
        if rows:
            comp_df = pd.DataFrame(rows)
            st.dataframe(
                comp_df.style.format(
                    {
                        "買い増し額(円)": "{:,.0f}",
                        "年間配当増・税引後(円)": "+{:,.0f}",
                        "月平均増・税引後(円)": "+{:,.0f}",
                        "買い増し後着地残高(円)": "{:,.0f}",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )