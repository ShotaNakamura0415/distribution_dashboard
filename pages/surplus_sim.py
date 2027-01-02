from __future__ import annotations

from datetime import datetime

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from services.expense_service import (
    clear_expense_cache,
    get_latest_bank_balance,
    get_latest_daily_brief,
    load_expense_bundle,
    normalize_statement_month,
    summarize_bank_monthly,
)

REIMBURSEMENT_GROUP = "立替・精算"
UNCLASSIFIED_GROUP = "未分類"
TAX_RATE_TAXABLE = 0.20315
DEFAULT_MIN_RESERVE = 50_000
DEFAULT_NISA_REMAINING = 2_400_000

BANK_COST_MODE_OPTIONS = (
    "固定費マスタ残（推奨）",
    "直近月実績",
    "直近3か月平均",
)

PERSIST_KEY = "sim_persisted"
WIDGET_KEYS = (
    "sim_bank_balance",
    "sim_broker_cash",
    "sim_include_my_salary",
    "sim_my_salary",
    "sim_include_wife_salary",
    "sim_wife_salary",
    "sim_include_child_allowance",
    "sim_child_allowance",
    "sim_other_income",
    "sim_card_expense",
    "sim_bank_expense",
    "sim_special_expense",
    "sim_min_reserve",
    "sim_include_dividend_reinvest",
    "sim_dividend_reinvest",
    "sim_buy_amount",
    "sim_expected_yield",
    "sim_account_type",
    "sim_nisa_remaining",
)


def _prev_month(month: int) -> int:
    """1〜12月の前月を返す（1月の前月は12月）。"""
    return 12 if month == 1 else month - 1


def _resolve_dividend_ref_month(target_month: int, dividend_timing: str) -> int:
    """分配金の参照月（前月分 or 当月分）を返す。"""
    if dividend_timing.startswith("前月分"):
        return _prev_month(target_month)
    return target_month


def _extract_latest_salary(bank_df: pd.DataFrame) -> tuple[int, str]:
    """bank_tx_raw から直近の給与入金額と取引日を抽出する。"""
    if bank_df is None or bank_df.empty:
        return 0, "-"

    df = bank_df.copy()
    if "_row_order" not in df.columns:
        df["_row_order"] = range(len(df))

    desc_col = "description_norm" if "description_norm" in df.columns else "description_raw"
    if desc_col not in df.columns or "amount" not in df.columns:
        return 0, "-"

    salary_df = df[
        (df["amount"] > 0)
        & (df[desc_col].astype(str).str.contains("給与", na=False))
    ]
    if salary_df.empty:
        return 0, "-"

    ordered = salary_df.sort_values(by=["tx_date", "_row_order"], ascending=[True, True])
    latest = ordered.iloc[-1]
    return int(round(float(latest["amount"]))), str(latest.get("tx_date", "-"))


def _get_linked_dividend_for_month(
    ref_month: int,
    target_month: int,
    dividend_mode: str,
    dividend_timing: str,
) -> tuple[int, str]:
    """dividends_nisa ページの集計結果から参照月の税引後分配金を取得する（1月前月分は前年12月実績を参照）。"""
    summary = st.session_state.get("dividend_forecast_summary")
    is_prev_month_mode = dividend_timing.startswith("前月分")
    timing_tag = (
        f"{ref_month}月着金→{target_month}月再投資"
        if is_prev_month_mode
        else f"{ref_month}月当月分"
    )
    if not isinstance(summary, dict):
        return 0, f"配当モニタリングページ未読込（{timing_tag}・手動入力可）"

    year = summary.get("target_year", "")

    # 年またぎ（1月実行時の前月分）は今年12月の見込みではなく前年12月の実績を参照する
    if is_prev_month_mode and target_month == 1:
        prev_year = summary.get("prev_year", (int(year) - 1) if str(year).isdigit() else "前年")
        if summary.get("has_history_csv"):
            amount = int(summary.get("prev_year_dec_actual", 0))
            return (
                amount,
                f"配当モニタリングページ連携 ({prev_year}年12月着金→{year}年1月再投資・前年実績)",
            )
        return (
            0,
            f"配当モニタリングページ連携 ({prev_year}年12月実績CSV未読込・手動入力可)",
        )

    key = (
        "monthly_net_forecast"
        if dividend_mode == "未入金予測のみ"
        else "monthly_net_total"
    )
    monthly_map = summary.get(key, {})
    amount = int(monthly_map.get(ref_month, 0))
    mode_label = "未入金予測" if dividend_mode == "未入金予測のみ" else "実績＋予測"
    return amount, f"配当モニタリングページ連携 ({year}年・{timing_tag}・{mode_label})"


def _compute_defaults(
    bundle: dict,
    bank_cost_mode: str,
) -> dict:
    """expenseBase のデータと session_state からシミュレータ初期値を算出する。"""
    ledger_df: pd.DataFrame = bundle.get("ledger_view", pd.DataFrame())
    bank_df: pd.DataFrame = bundle.get("bank_tx_raw", pd.DataFrame())
    brief_df: pd.DataFrame = bundle.get("daily_brief_log", pd.DataFrame())

    # 1. メインバンク最新残高・直近給与・銀行固定支出見込
    bank_latest = get_latest_bank_balance(bank_df)
    bank_monthly = summarize_bank_monthly(bank_df)
    latest_brief = get_latest_daily_brief(brief_df)
    latest_salary, latest_salary_date = _extract_latest_salary(bank_df)

    bank_balance = float(bank_latest.get("balance", 0.0))
    bank_latest_date = str(bank_latest.get("tx_date", "-"))

    bank_expense_default = 0.0
    bank_expense_label = "データなし"
    if bank_cost_mode == "固定費マスタ残（推奨）":
        if latest_brief is not None:
            bank_expense_default = float(
                latest_brief.get("remaining_bank_fixed_outflow", 0.0)
            )
            bank_expense_label = (
                f"固定費マスタ残 ({latest_brief['defense_month']}防衛 / "
                f"{latest_brief['brief_date']}時点)"
            )
        elif not bank_monthly.empty:
            latest_row = bank_monthly.iloc[-1]
            bank_expense_default = float(latest_row["bank_expense"])
            bank_expense_label = (
                f"直近月実績フォールバック ({latest_row['tx_month']})"
            )
    elif not bank_monthly.empty:
        if bank_cost_mode == "直近3か月平均":
            recent = bank_monthly.tail(3)
            bank_expense_default = float(recent["bank_expense"].mean())
            bank_expense_label = (
                f"直近{len(recent)}か月平均 "
                f"({recent.iloc[0]['tx_month']}〜{recent.iloc[-1]['tx_month']})"
            )
        else:
            latest_row = bank_monthly.iloc[-1]
            bank_expense_default = float(latest_row["bank_expense"])
            bank_expense_label = f"直近月実績 ({latest_row['tx_month']})"

    # 2. カード引落予定額（支出ページの共有契約があれば優先、なければ ledger_view 最新月）
    shared = st.session_state.get("expense_forecast_summary")
    if isinstance(shared, dict) and shared.get("statement_month"):
        card_month = str(shared["statement_month"])
        card_expense_default = float(shared.get("expected_expense", 0.0))
        card_source_note = f"支出モニタリングページ連携 ({card_month})"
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
        "latest_salary": latest_salary,
        "latest_salary_date": latest_salary_date,
        "card_expense": int(round(card_expense_default)),
        "card_month": card_month,
        "card_source_note": card_source_note,
        "bank_expense": int(round(bank_expense_default)),
        "bank_expense_label": bank_expense_label,
    }


def _build_default_values(
    defaults: dict,
    target_month: int,
    ref_month: int,
    dividend_mode: str,
    dividend_timing: str,
) -> dict:
    """永続化・リセット用のデフォルト値辞書を組み立てる。"""
    div_amount, _ = _get_linked_dividend_for_month(
        ref_month, target_month, dividend_mode, dividend_timing
    )
    return {
        "sim_bank_balance": defaults["bank_balance"],
        "sim_broker_cash": 0,
        "sim_include_my_salary": False,
        "sim_my_salary": defaults["latest_salary"],
        "sim_include_wife_salary": False,
        "sim_wife_salary": 0,
        "sim_include_child_allowance": target_month % 2 == 0,
        "sim_child_allowance": 0,
        "sim_other_income": 0,
        "sim_card_expense": defaults["card_expense"],
        "sim_bank_expense": defaults["bank_expense"],
        "sim_special_expense": 0,
        "sim_min_reserve": DEFAULT_MIN_RESERVE,
        "sim_include_dividend_reinvest": True,
        "sim_dividend_reinvest": div_amount,
        "sim_buy_amount": div_amount,
        "sim_expected_yield": 4.0,
        "sim_account_type": "NISA 成長投資枠（非課税）",
        "sim_nisa_remaining": DEFAULT_NISA_REMAINING,
    }


def _apply_values_to_widgets(values: dict) -> None:
    """永続辞書とウィジェットキーの両方へ値を反映する。"""
    st.session_state[PERSIST_KEY] = dict(values)
    for k, v in values.items():
        st.session_state[k] = v


def _restore_missing_widgets(default_values: dict) -> None:
    """
    ページ遷移で Streamlit に破棄されたウィジェットキーを、
    永続辞書（sim_persisted）または最新デフォルト値から復元する。
    """
    persisted = st.session_state.get(PERSIST_KEY)
    if not isinstance(persisted, dict):
        persisted = dict(default_values)
        st.session_state[PERSIST_KEY] = persisted

    for k in WIDGET_KEYS:
        if k not in st.session_state:
            st.session_state[k] = persisted.get(k, default_values[k])


def _save_widgets_to_persisted() -> None:
    """現在のウィジェット値を非ウィジェットの永続辞書へ退避する。"""
    persisted = st.session_state.get(PERSIST_KEY)
    if not isinstance(persisted, dict):
        persisted = {}
    for k in WIDGET_KEYS:
        if k in st.session_state:
            persisted[k] = st.session_state[k]
    st.session_state[PERSIST_KEY] = persisted


def _build_waterfall_chart(
    bank_balance: int,
    broker_cash: int,
    my_salary_eff: int,
    wife_salary_eff: int,
    child_allowance_eff: int,
    other_income: int,
    card_expense: int,
    bank_expense: int,
    special_expense: int,
    min_reserve: int,
    bank_investable_surplus: int,
) -> go.Figure:
    labels: list[str] = ["メインバンク残高"]
    values: list[int] = [bank_balance]
    measures: list[str] = ["absolute"]

    if broker_cash > 0:
        labels.append("証券買付余力")
        values.append(broker_cash)
        measures.append("relative")

    if my_salary_eff > 0:
        labels.append("給与(自分)")
        values.append(my_salary_eff)
        measures.append("relative")

    if wife_salary_eff > 0:
        labels.append("給与(妻)")
        values.append(wife_salary_eff)
        measures.append("relative")

    if child_allowance_eff > 0:
        labels.append("児童手当")
        values.append(child_allowance_eff)
        measures.append("relative")

    if other_income > 0:
        labels.append("その他入金")
        values.append(other_income)
        measures.append("relative")

    labels.extend(["カード引落予定", "銀行固定支出見込"])
    values.extend([-card_expense, -bank_expense])
    measures.extend(["relative", "relative"])

    if special_expense > 0:
        labels.append("特別支出枠")
        values.append(-special_expense)
        measures.append("relative")

    labels.extend(["最低維持残高", "銀行由来余力"])
    values.extend([-min_reserve, bank_investable_surplus])
    measures.extend(["relative", "total"])

    text_labels = [
        f"{v:+,.0f}円" if m == "relative" else f"{v:,.0f}円"
        for v, m in zip(values, measures)
    ]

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
                    "color": "#1565C0" if bank_investable_surplus >= 0 else "#B71C1C"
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
    st.title("💰 投資余力シミュレーター")
    st.caption(
        "メインバンク残高・固定入金（給与・児童手当）・直近1回分の引き落とし見込から銀行由来の安全余力を算出し、"
        "前月着金の分配金100%再投資枠と合算して総買い増し可能額を試算します。"
    )

    now = datetime.now()
    saved_target_month = int(st.session_state.get("sim_saved_target_month", now.month))
    saved_bank_cost_mode = str(
        st.session_state.get("sim_saved_bank_cost_mode", BANK_COST_MODE_OPTIONS[0])
    )
    if saved_bank_cost_mode not in BANK_COST_MODE_OPTIONS:
        saved_bank_cost_mode = BANK_COST_MODE_OPTIONS[0]

    saved_dividend_timing = str(
        st.session_state.get(
            "sim_saved_dividend_timing", "前月分（今月再投資・推奨）"
        )
    )
    saved_dividend_mode = str(
        st.session_state.get("sim_saved_dividend_mode", "対象月合計（実績＋予測）")
    )

    with st.sidebar:
        st.header("⚙️ シミュレーター設定")
        if st.button("expenseBase を再読込（キャッシュ破棄）", use_container_width=True):
            clear_expense_cache()
            st.session_state.pop(PERSIST_KEY, None)
            for k in WIDGET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()

        target_month = int(
            st.selectbox(
                "判定対象月（児童手当・再投資実行月）",
                options=list(range(1, 13)),
                index=saved_target_month - 1,
                format_func=lambda m: f"{m}月（{'偶数月・児童手当あり' if m % 2 == 0 else '奇数月'}）",
            )
        )
        bank_cost_mode = st.radio(
            "銀行固定支出の初期値ベース",
            options=list(BANK_COST_MODE_OPTIONS),
            index=BANK_COST_MODE_OPTIONS.index(saved_bank_cost_mode),
        )
        dividend_timing = st.radio(
            "分配金の参照月",
            options=["前月分（今月再投資・推奨）", "当月分（参考）"],
            index=0 if saved_dividend_timing.startswith("前月分") else 1,
        )
        dividend_mode = st.radio(
            "配当モニタリングページからの連携対象",
            options=["対象月合計（実績＋予測）", "未入金予測のみ"],
            index=0 if saved_dividend_mode != "未入金予測のみ" else 1,
        )

    st.session_state["sim_saved_target_month"] = target_month
    st.session_state["sim_saved_bank_cost_mode"] = bank_cost_mode
    st.session_state["sim_saved_dividend_timing"] = dividend_timing
    st.session_state["sim_saved_dividend_mode"] = dividend_mode

    ref_month = _resolve_dividend_ref_month(target_month, dividend_timing)

    with st.spinner("expenseBase から最新残高・支出データを読み込み中..."):
        bundle = load_expense_bundle()

    errors: list[str] = bundle.get("errors", [])
    if errors:
        with st.expander(f"読込エラー / 警告（{len(errors)}件）", expanded=True):
            for err in errors:
                st.error(err)

    defaults = _compute_defaults(bundle, bank_cost_mode=bank_cost_mode)
    linked_div_amount, linked_div_note = _get_linked_dividend_for_month(
        ref_month, target_month, dividend_mode, dividend_timing
    )
    default_values = _build_default_values(
        defaults, target_month, ref_month, dividend_mode, dividend_timing
    )

    # 1. ページ遷移で消えたウィジェットキーを永続辞書（または最新defaults）から必ず復元
    _restore_missing_widgets(default_values)

    # 2. サイドバー設定の変更時は該当項目だけ最新値へ追従
    prev_mode = st.session_state.get("sim_prev_bank_cost_mode")
    prev_target_month = st.session_state.get("sim_prev_target_month")
    prev_div_timing = st.session_state.get("sim_prev_dividend_timing")
    prev_div_mode = st.session_state.get("sim_prev_dividend_mode")

    if prev_mode is not None and prev_mode != bank_cost_mode:
        st.session_state["sim_bank_expense"] = defaults["bank_expense"]
    if prev_target_month is not None and prev_target_month != target_month:
        st.session_state["sim_include_child_allowance"] = target_month % 2 == 0
        st.session_state["sim_dividend_reinvest"] = linked_div_amount
    if prev_div_timing is not None and prev_div_timing != dividend_timing:
        st.session_state["sim_dividend_reinvest"] = linked_div_amount
    if prev_div_mode is not None and prev_div_mode != dividend_mode:
        st.session_state["sim_dividend_reinvest"] = linked_div_amount

    # 配当ページを後から実行して戻ってきた場合、分配金が0のままなら自動反映
    if linked_div_amount > 0 and st.session_state.get("sim_dividend_reinvest", 0) == 0:
        st.session_state["sim_dividend_reinvest"] = linked_div_amount

    st.session_state["sim_prev_bank_cost_mode"] = bank_cost_mode
    st.session_state["sim_prev_target_month"] = target_month
    st.session_state["sim_prev_dividend_timing"] = dividend_timing
    st.session_state["sim_prev_dividend_mode"] = dividend_mode

    # 基準データの鮮度バナー
    st.info(
        f"基準データ — メインバンク最終取引日: **{defaults['bank_latest_date']}** "
        f"（残高 **{defaults['bank_balance']:,.0f} 円**） | "
        f"カード引落参照: **{defaults['card_source_note']}** | "
        f"銀行支出参照: **{defaults['bank_expense_label']}** | "
        f"分配金: **{linked_div_note}**"
    )

    # --- 1. 前提パラメータ入力 ---
    header_col, btn_col = st.columns([3.5, 1.0])
    with header_col:
        st.subheader(f"1️⃣ キャッシュフロー前提（{target_month}月・直近1回分の引き落としベース）")
    with btn_col:
        if st.button("最新データでリセット", use_container_width=True):
            _apply_values_to_widgets(default_values)
            st.rerun()

    in_col1, in_col2, in_col3 = st.columns(3)
    with in_col1:
        st.markdown("**① 手元キャッシュ・固定入金**")
        bank_balance = int(
            st.number_input(
                "メインバンク現在残高（円）",
                step=10_000,
                key="sim_bank_balance",
            )
        )
        broker_cash = int(
            st.number_input(
                "証券口座の買付余力（円・分配金除く任意）",
                min_value=0,
                step=10_000,
                key="sim_broker_cash",
                help="前月着金の分配金は右側の『分配金100%再投資枠』で別枠計上するため、重複しないよう除いて入力してください。",
            )
        )

        st.divider()
        include_my_salary = st.checkbox(
            f"給与収入（自分）を見込む（直近実績: {defaults['latest_salary']:,.0f}円 / {defaults['latest_salary_date']}）",
            key="sim_include_my_salary",
        )
        my_salary = int(
            st.number_input(
                "給与収入（自分・円）",
                min_value=0,
                step=10_000,
                key="sim_my_salary",
                disabled=not include_my_salary,
            )
        )

        include_wife_salary = st.checkbox(
            "給与収入（妻）を見込む",
            key="sim_include_wife_salary",
        )
        wife_salary = int(
            st.number_input(
                "給与収入（妻・円）",
                min_value=0,
                step=10_000,
                key="sim_wife_salary",
                disabled=not include_wife_salary,
            )
        )

        allowance_label = (
            f"児童手当を見込む（{target_month}月は偶数月・10日入金）"
            if target_month % 2 == 0
            else f"児童手当を見込む（{target_month}月は奇数月・通常なし）"
        )
        include_child_allowance = st.checkbox(
            allowance_label,
            key="sim_include_child_allowance",
        )
        child_allowance = int(
            st.number_input(
                "児童手当（2か月分まとめて入金・円）",
                min_value=0,
                step=10_000,
                key="sim_child_allowance",
                disabled=not include_child_allowance,
            )
        )

        other_income = int(
            st.number_input(
                "その他予定入金（還付・立替精算など・円）",
                min_value=0,
                step=10_000,
                key="sim_other_income",
            )
        )

    with in_col2:
        st.markdown("**② 直近1回分の出費（マイナス要因）**")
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
                help="デフォルトは fixed_expenses の未出現分（daily_brief 連携・消込済を除外）。ATM引出等を見込む場合はここで加算または特別支出枠に入力してください。",
            )
        )
        special_expense = int(
            st.number_input(
                "特別支出枠（円・任意）",
                min_value=0,
                step=10_000,
                key="sim_special_expense",
                help="旅行・車検・税金・大型購入・ATM引出予定など直近で控える単発支出",
            )
        )

    with in_col3:
        st.markdown("**③ 安全ライン ＆ 分配金100%再投資枠**")
        min_reserve = int(
            st.number_input(
                "最低維持残高（生活防衛バッファ・円）",
                min_value=0,
                step=50_000,
                key="sim_min_reserve",
                help="引き落とし完了後に口座へ必ず残しておく安全残高",
            )
        )

        st.divider()
        include_dividend_reinvest = st.checkbox(
            "分配金収入を100%再投資枠として加算",
            key="sim_include_dividend_reinvest",
            help="生活費バッファとは切り離し、前月着金した分配金をそのまま当月の買い増し原資に充てます。",
        )
        div_input_label = (
            f"{ref_month}月着金の分配金・税引後（{target_month}月に再投資・円）"
            if dividend_timing.startswith("前月分")
            else f"{ref_month}月の分配金収入・税引後（円）"
        )
        dividend_reinvest_input = int(
            st.number_input(
                div_input_label,
                min_value=0,
                step=1_000,
                key="sim_dividend_reinvest",
                disabled=not include_dividend_reinvest,
            )
        )
        if "dividend_forecast_summary" in st.session_state:
            st.caption(f"連携元: {linked_div_note}（自動反映: {linked_div_amount:,.0f} 円）")
            if st.button("配当・NISAページの最新値で上書き", use_container_width=True):
                st.session_state["sim_dividend_reinvest"] = linked_div_amount
                _save_widgets_to_persisted()
                st.rerun()
        else:
            st.caption(
                "※ 「📈 配当モニタリング」ページでCSV計算を実行すると、参照月の税引後分配金が自動連携されます。"
            )

    # --- 2. 余力計算（2階建てモデル） ---
    my_salary_eff = my_salary if include_my_salary else 0
    wife_salary_eff = wife_salary if include_wife_salary else 0
    child_allowance_eff = child_allowance if include_child_allowance else 0
    fixed_income_total = my_salary_eff + wife_salary_eff + child_allowance_eff + other_income

    total_cash_available = bank_balance + broker_cash + fixed_income_total
    total_planned_outflow = card_expense + bank_expense + special_expense
    balance_after_outflow = total_cash_available - total_planned_outflow

    # 1階：銀行由来の安全余力
    bank_investable_surplus = balance_after_outflow - min_reserve
    bank_safe_buy_cap = max(0, bank_investable_surplus)

    # 2階：分配金100%再投資枠（前月着金→当月再投資）
    dividend_reinvest_budget = dividend_reinvest_input if include_dividend_reinvest else 0

    # 総買い増し可能額
    total_buy_cap = bank_safe_buy_cap + dividend_reinvest_budget

    # --- 3. 結論KPI（4枚） ---
    st.divider()
    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "引落後の銀行着地残高（投資前）",
        f"{balance_after_outflow:,.0f} 円",
        delta=f"固定入金 +{fixed_income_total:,.0f} / 支出 -{total_planned_outflow:,.0f}",
        delta_color="off",
    )
    k2.metric(
        "① 銀行由来の安全余力",
        f"{bank_safe_buy_cap:,.0f} 円",
        delta=f"最低維持ライン比 {bank_investable_surplus:+,.0f} 円",
        delta_color="normal" if bank_investable_surplus >= 0 else "inverse",
    )
    div_delta_label = (
        f"{ref_month}月着金 → {target_month}月再投資"
        if dividend_timing.startswith("前月分")
        else f"{ref_month}月 税引後分配金"
    )
    k3.metric(
        "② 分配金 再投資枠（100%）",
        f"{dividend_reinvest_budget:,.0f} 円",
        delta=div_delta_label,
        delta_color="off",
    )
    k4.metric(
        "総買い増し可能額（①＋②）",
        f"{total_buy_cap:,.0f} 円",
        delta="投資可能" if total_buy_cap > 0 else "見送り推奨",
        delta_color="normal" if total_buy_cap > 0 else "inverse",
    )

    if bank_investable_surplus < 0:
        if dividend_reinvest_budget > 0:
            st.warning(
                f"銀行口座側は最低維持残高（{min_reserve:,.0f} 円）に対して "
                f"**{abs(bank_investable_surplus):,.0f} 円不足**していますが、"
                f"{ref_month}月着金の分配金再投資枠（**{dividend_reinvest_budget:,.0f} 円**）の範囲内であれば銀行残高を削らずに再投資できます。"
            )
        else:
            st.warning(
                f"直近1回分の引き落としと最低維持残高（{min_reserve:,.0f} 円）を考慮すると、"
                f"**{abs(bank_investable_surplus):,.0f} 円不足**しています。"
                "給与入金を ON にするか、支出前提・最低維持残高を見直してください。"
            )

    # --- 4. ウォーターフォールチャート（銀行キャッシュフロー側） ---
    st.subheader("2️⃣ 銀行由来の余力算出内訳（ウォーターフォール）")
    fig_wf = _build_waterfall_chart(
        bank_balance=bank_balance,
        broker_cash=broker_cash,
        my_salary_eff=my_salary_eff,
        wife_salary_eff=wife_salary_eff,
        child_allowance_eff=child_allowance_eff,
        other_income=other_income,
        card_expense=card_expense,
        bank_expense=bank_expense,
        special_expense=special_expense,
        min_reserve=min_reserve,
        bank_investable_surplus=bank_investable_surplus,
    )
    st.plotly_chart(fig_wf, use_container_width=True)

    # --- 5. 買い増し効果シミュレータ ---
    st.divider()
    st.subheader("3️⃣ 買い増し効果シミュレータ")

    s_col1, s_col2 = st.columns([1.2, 1.0])
    with s_col1:
        buy_amount = int(
            st.number_input(
                "今回の買い増し予定額（円）",
                min_value=0,
                step=10_000,
                key="sim_buy_amount",
            )
        )
        expected_yield_pct = float(
            st.slider(
                "想定配当・分配利回り（税引前・%）",
                min_value=0.5,
                max_value=8.0,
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
                step=100_000,
                key="sim_nisa_remaining",
            )
        )

    # ページ遷移に備えて現在の全ウィジェット値を永続辞書へ退避
    _save_widgets_to_persisted()

    is_nisa = account_type.startswith("NISA")
    tax_multiplier = 1.0 if is_nisa else (1.0 - TAX_RATE_TAXABLE)
    annual_gross_div = buy_amount * (expected_yield_pct / 100.0)
    annual_net_div = annual_gross_div * tax_multiplier
    monthly_net_div = annual_net_div / 12.0

    # 配当再投資枠から優先充当し、超過分のみ銀行残高から拠出する
    div_funded_buy = min(buy_amount, dividend_reinvest_budget)
    bank_funded_buy = max(0, buy_amount - dividend_reinvest_budget)
    post_buy_bank_balance = balance_after_outflow - bank_funded_buy
    post_buy_buffer_diff = post_buy_bank_balance - min_reserve

    with s_col2:
        st.markdown("**買い増しシミュレーション結果**")
        r1, r2 = st.columns(2)
        r1.metric("年間配当増（税引後）", f"+{annual_net_div:,.0f} 円 / 年")
        r2.metric("月平均キャッシュフロー増", f"+{monthly_net_div:,.0f} 円 / 月")

        r3, r4 = st.columns(2)
        r3.metric(
            "買い増し後の銀行着地残高",
            f"{post_buy_bank_balance:,.0f} 円",
            delta=f"最低維持ライン比 {post_buy_buffer_diff:+,.0f} 円",
            delta_color="normal" if post_buy_buffer_diff >= 0 else "inverse",
        )
        r4.metric(
            "原資内訳（配当充当 / 銀行拠出）",
            f"{div_funded_buy:,.0f} / {bank_funded_buy:,.0f} 円",
        )

        if buy_amount > total_buy_cap:
            st.error(
                f"買い増し予定額（{buy_amount:,.0f} 円）が総買い増し可能額（{total_buy_cap:,.0f} 円）を "
                f"**{buy_amount - total_buy_cap:,.0f} 円超過**しています。"
            )
        elif buy_amount > 0:
            st.success(
                f"安全枠内です（配当充当 {div_funded_buy:,.0f} 円 ＋ 銀行拠出 {bank_funded_buy:,.0f} 円）。"
            )

        if is_nisa and buy_amount > nisa_remaining:
            st.warning(
                f"NISA 成長投資枠の残り（{nisa_remaining:,.0f} 円）を "
                f"**{buy_amount - nisa_remaining:,.0f} 円超過**します。"
            )

    # 買い増し額ごとのクイック比較テーブル
    if total_buy_cap > 0:
        st.caption("参考：総買い増し可能額に対する配分パターン別シミュレーション")
        patterns: list[tuple[str, int]] = []
        if dividend_reinvest_budget > 0:
            patterns.append(("分配金再投資のみ", dividend_reinvest_budget))
        for ratio in (0.50, 0.75, 1.00):
            amt = int((total_buy_cap * ratio) // 10_000 * 10_000)
            if amt > 0:
                patterns.append((f"総可能額の {int(ratio * 100)}%", amt))

        seen_amts: set[int] = set()
        rows = []
        for label, amt in patterns:
            if amt in seen_amts:
                continue
            seen_amts.add(amt)
            div_part = min(amt, dividend_reinvest_budget)
            bank_part = max(0, amt - dividend_reinvest_budget)
            net_yr = amt * (expected_yield_pct / 100.0) * tax_multiplier
            rows.append(
                {
                    "パターン": label,
                    "買い増し額(円)": amt,
                    "配当充当(円)": div_part,
                    "銀行拠出(円)": bank_part,
                    "年間配当増・税引後(円)": round(net_yr),
                    "月平均増・税引後(円)": round(net_yr / 12.0),
                    "買い増し後銀行残高(円)": balance_after_outflow - bank_part,
                }
            )
        if rows:
            comp_df = pd.DataFrame(rows)
            st.dataframe(
                comp_df.style.format(
                    {
                        "買い増し額(円)": "{:,.0f}",
                        "配当充当(円)": "{:,.0f}",
                        "銀行拠出(円)": "{:,.0f}",
                        "年間配当増・税引後(円)": "+{:,.0f}",
                        "月平均増・税引後(円)": "+{:,.0f}",
                        "買い増し後銀行残高(円)": "{:,.0f}",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )