from __future__ import annotations

from datetime import datetime

import pandas as pd
import plotly.express as px
import streamlit as st

from services.dividend_service import (
    build_forecast_rows,
    build_simulation_rows_from_table,
    combine_dividend_dataframe,
    fetch_ticker_dividend_meta,
    load_dividend_history,
    load_portfolio_csv,
    summarize_by_month_and_category,
)

COLOR_MAP = {
    "実績(確定)": "#1f77b4",
    "予測(未入金)": "#00CC96",
    "シミュレーション(追加)": "#FFA15A",
}


def _resolve_effective_ref_month(
    target_year: int,
    current_year: int,
    current_month: int,
) -> int:
    """
    対象年に応じた予測・試算用の基準月を返す。
    - 来年以降: 1（1月〜12月すべてを予測対象）
    - 今年: current_month（今月以降を予測対象）
    - 過去年: 13（予測なし・実績のみ）
    """
    if target_year > current_year:
        return 1
    if target_year < current_year:
        return 13
    return current_month


def _build_editable_holdings_df(
    df_portfolio: pd.DataFrame,
    meta_by_code: dict[str, dict],
) -> pd.DataFrame:
    """現在の保有一覧に、シミュレーション用の追加株数・試算口座列を付与する。"""
    records = []
    for _, row in df_portfolio.iterrows():
        code = str(row["銘柄コード"]).strip().upper()
        meta = meta_by_code.get(code, {})
        price = float(meta.get("price") or 0.0)
        div_rate = float(meta.get("annual_dividend_per_share") or 0.0)
        pay_months = meta.get("pay_months") or []
        records.append(
            {
                "銘柄コード": code,
                "銘柄名称": str(row["銘柄名称"]),
                "口座区分": str(row["口座区分"]),
                "保有株数": float(row["保有株数"] or 0.0),
                "概算株価": price,
                "年間配当/株": div_rate,
                "受取月": ",".join(f"{m}月" for m in pay_months),
                "試算口座": "保有通り",
                "追加株数": 0.0,
            }
        )
    return pd.DataFrame(records)


def _zero_out_simulation_df(df: pd.DataFrame) -> pd.DataFrame:
    """追加株数をすべて0.0にし、試算口座を保有通りに戻す。"""
    reset_df = df.copy()
    if "追加株数" in reset_df.columns:
        reset_df["追加株数"] = 0.0
    if "試算口座" in reset_df.columns:
        reset_df["試算口座"] = "保有通り"
    return reset_df


def _bump_editor_version() -> None:
    """data_editor の内部編集キャッシュを確実に破棄するためバージョンを進める。"""
    current_version = int(st.session_state.get("holdings_editor_version", 0))
    old_key = f"holdings_data_editor_{current_version}"
    st.session_state.pop(old_key, None)
    st.session_state.pop("holdings_data_editor", None)
    st.session_state["holdings_editor_version"] = current_version + 1


def _clear_cached_csv_state() -> None:
    """保持中のCSVと計算結果をすべてクリアする。"""
    for k in (
        "div_portfolio_bytes",
        "div_portfolio_name",
        "div_history_bytes",
        "div_history_name",
        "div_meta_by_code",
        "div_actual_rows",
        "div_forecast_rows",
        "div_forecast_year",
        "div_fetch_errors",
        "div_forecast_errors",
        "div_errors",
        "div_holdings_editor",
        "div_holdings_editor_current",
        "dividend_forecast_summary",
    ):
        st.session_state.pop(k, None)
    _bump_editor_version()


def _publish_dividend_summary_to_state(
    df_detail: pd.DataFrame,
    target_year: int,
) -> None:
    """余力シミュレータ連携用に月別（1〜12月）の税引後配当サマリーを session_state へ保存する。"""
    monthly_total: dict[int, int] = {}
    monthly_forecast: dict[int, int] = {}
    monthly_actual: dict[int, int] = {}

    if df_detail is not None and not df_detail.empty:
        base_df = df_detail[df_detail["区分"].isin(["実績(確定)", "予測(未入金)"])]
        forecast_df = df_detail[df_detail["区分"] == "予測(未入金)"]
        actual_df = df_detail[df_detail["区分"] == "実績(確定)"]

        for m in range(1, 13):
            monthly_total[m] = int(round(float(base_df[base_df["月"] == m]["入金額"].sum())))
            monthly_forecast[m] = int(
                round(float(forecast_df[forecast_df["月"] == m]["入金額"].sum()))
            )
            monthly_actual[m] = int(
                round(float(actual_df[actual_df["月"] == m]["入金額"].sum()))
            )
    else:
        for m in range(1, 13):
            monthly_total[m] = 0
            monthly_forecast[m] = 0
            monthly_actual[m] = 0

    st.session_state["dividend_forecast_summary"] = {
        "target_year": int(target_year),
        "monthly_net_total": monthly_total,
        "monthly_net_forecast": monthly_forecast,
        "monthly_net_actual": monthly_actual,
        "annual_net_total": sum(monthly_total.values()),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def render_dividends_nisa_page() -> None:
    st.title("📈 配当・NISA枠ビュー")
    st.caption(
        "上段は現在の保有資産に基づく実績・予測、下段の編集テーブルで買い増しシミュレーションを重畳できます。"
    )

    now = datetime.now()
    current_year = now.year
    current_month = now.month

    if "holdings_editor_version" not in st.session_state:
        st.session_state["holdings_editor_version"] = 0

    # ページ遷移で破棄されたウィジェットキーを、非ウィジェットの退避先から復元
    if "div_target_year" not in st.session_state:
        st.session_state["div_target_year"] = int(
            st.session_state.get("div_saved_target_year", current_year)
        )
    if "div_apply_sim" not in st.session_state:
        st.session_state["div_apply_sim"] = bool(
            st.session_state.get("div_saved_apply_sim", True)
        )
    if "div_include_past" not in st.session_state:
        st.session_state["div_include_past"] = bool(
            st.session_state.get("div_saved_include_past", False)
        )

    with st.sidebar:
        st.header("📁 SBI証券CSVアップロード")
        portfolio_file = st.file_uploader(
            "1. 保有証券一覧CSV (SaveFile.csv)",
            type="csv",
            key="div_portfolio_csv",
        )
        history_file = st.file_uploader(
            "2. 配当金実績CSV (distribution.csv)",
            type="csv",
            key="div_history_csv",
        )

        # 新規アップロードがあれば非ウィジェット領域へ永続退避
        if portfolio_file is not None:
            st.session_state["div_portfolio_bytes"] = portfolio_file.getvalue()
            st.session_state["div_portfolio_name"] = portfolio_file.name
        if history_file is not None:
            st.session_state["div_history_bytes"] = history_file.getvalue()
            st.session_state["div_history_name"] = history_file.name

        cached_portfolio_name = st.session_state.get("div_portfolio_name")
        cached_history_name = st.session_state.get("div_history_name")
        if cached_portfolio_name or cached_history_name:
            st.caption(
                f"保持中CSV:\n"
                f"- 保有: {cached_portfolio_name or '未設定'}\n"
                f"- 実績: {cached_history_name or '未設定'}"
            )
            if st.button("保持中のCSVをクリア", use_container_width=True):
                _clear_cached_csv_state()
                st.rerun()

        target_year = int(
            st.number_input(
                "対象年",
                min_value=2020,
                max_value=2035,
                step=1,
                key="div_target_year",
            )
        )
        st.divider()
        st.header("🧪 シミュレーション設定")
        apply_simulation = st.toggle(
            "買い増しシミュレーションを反映",
            key="div_apply_sim",
        )
        include_past_in_sim = st.checkbox(
            "シミュレーションに過去月も含める（年次試算用）",
            key="div_include_past",
        )

    st.session_state["div_saved_target_year"] = target_year
    st.session_state["div_saved_apply_sim"] = apply_simulation
    st.session_state["div_saved_include_past"] = include_past_in_sim

    portfolio_bytes = st.session_state.get("div_portfolio_bytes")
    history_bytes = st.session_state.get("div_history_bytes")

    if not portfolio_bytes:
        st.info("サイドバーから保有証券一覧CSV（SaveFile.csv）をアップロードしてください。")
        return

    df_p = load_portfolio_csv(portfolio_bytes)
    if df_p.empty:
        st.warning("保有証券データを読み取れませんでした。CSVの形式を確認してください。")
        return

    effective_ref_month = _resolve_effective_ref_month(
        target_year=target_year,
        current_year=current_year,
        current_month=current_month,
    )

    actual_rows: list[dict] = []
    paid_codes_now: set[str] = set()
    if history_bytes:
        actual_rows, paid_codes_now = load_dividend_history(
            history_bytes,
            target_year=target_year,
            reference_month=current_month,
        )
    paid_codes_for_forecast = paid_codes_now if target_year == current_year else set()

    if st.sidebar.button("配当計算・更新を実行（キャッシュ利用）", type="primary"):
        meta_by_code: dict[str, dict] = {}
        fetch_errors: list[str] = []
        progress = st.progress(0.0)

        unique_codes = sorted(df_p["銘柄コード"].astype(str).unique().tolist())
        with st.spinner("キャッシュ／yfinanceから配当メタデータを取得中..."):
            for idx, code in enumerate(unique_codes):
                meta = fetch_ticker_dividend_meta(code)
                meta_by_code[code] = meta
                if not meta.get("ok"):
                    fetch_errors.append(f"{code}: {meta.get('error', '取得失敗')}")
                progress.progress((idx + 1) / max(len(unique_codes), 1))

        forecast_rows, forecast_errors = build_forecast_rows(
            df_portfolio=df_p,
            paid_codes_this_month=paid_codes_for_forecast,
            reference_month=effective_ref_month,
            meta_by_code=meta_by_code,
        )

        holdings_df = _build_editable_holdings_df(df_p, meta_by_code)
        st.session_state["div_meta_by_code"] = meta_by_code
        st.session_state["div_actual_rows"] = actual_rows
        st.session_state["div_forecast_rows"] = forecast_rows
        st.session_state["div_forecast_year"] = target_year
        st.session_state["div_fetch_errors"] = fetch_errors
        st.session_state["div_forecast_errors"] = forecast_errors
        st.session_state["div_errors"] = fetch_errors + forecast_errors
        st.session_state["div_holdings_editor"] = holdings_df
        st.session_state["div_holdings_editor_current"] = holdings_df.copy()
        _bump_editor_version()
        st.rerun()

    if "div_meta_by_code" not in st.session_state or "div_forecast_rows" not in st.session_state:
        st.info("サイドバーの「配当計算・更新を実行」を押すと、実績＋予測が描画されます。")
        return

    meta_by_code = st.session_state.get("div_meta_by_code", {})

    # 対象年が切り替わった場合は、キャッシュ済みメタデータから予測行を自動再計算
    if st.session_state.get("div_forecast_year") != target_year:
        forecast_rows, forecast_errors = build_forecast_rows(
            df_portfolio=df_p,
            paid_codes_this_month=paid_codes_for_forecast,
            reference_month=effective_ref_month,
            meta_by_code=meta_by_code,
        )
        fetch_errors = st.session_state.get("div_fetch_errors", [])
        st.session_state["div_forecast_rows"] = forecast_rows
        st.session_state["div_forecast_year"] = target_year
        st.session_state["div_forecast_errors"] = forecast_errors
        st.session_state["div_errors"] = fetch_errors + forecast_errors
    else:
        forecast_rows = st.session_state.get("div_forecast_rows", [])

    errors = st.session_state.get("div_errors", [])

    if errors:
        with st.expander(f"yfinance 取得警告（{len(errors)}件）"):
            for err in errors:
                st.write(f"- {err}")

    base_editor_df = st.session_state.get("div_holdings_editor")
    if base_editor_df is None or len(base_editor_df) != len(df_p):
        base_editor_df = _build_editable_holdings_df(df_p, meta_by_code)
        st.session_state["div_holdings_editor"] = base_editor_df

    sim_state_key = "div_holdings_editor_current"
    current_editor_df = st.session_state.get(sim_state_key, base_editor_df)

    if apply_simulation:
        simulation_rows, est_sim_cost = build_simulation_rows_from_table(
            df_edited=current_editor_df,
            meta_by_code=meta_by_code,
            reference_month=effective_ref_month,
            include_past_months=include_past_in_sim,
        )
    else:
        simulation_rows, est_sim_cost = [], 0.0

    df_detail = combine_dividend_dataframe(
        actual_rows=actual_rows,
        forecast_rows=forecast_rows,
        simulation_rows=simulation_rows,
    )
    df_sum = summarize_by_month_and_category(df_detail)

    # 余力＆買い増しシミュレータ向けに月別税引後配当サマリーを共有
    _publish_dividend_summary_to_state(df_detail, target_year=target_year)

    # --- 1. 上段 KPI（現状＋試算差分＋年単位の月平均） ---
    act_total = float(df_detail[df_detail["区分"] == "実績(確定)"]["入金額"].sum())
    pre_total = float(df_detail[df_detail["区分"] == "予測(未入金)"]["入金額"].sum())
    sim_total = float(
        df_detail[df_detail["区分"] == "シミュレーション(追加)"]["入金額"].sum()
    )
    after_total = act_total + pre_total + sim_total

    avg_act_month = act_total / 12.0
    avg_pre_month = pre_total / 12.0
    avg_sim_month = sim_total / 12.0
    avg_after_month = after_total / 12.0

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        f"{target_year}年の実績 (入金済み)",
        f"{act_total:,.0f} 円",
        delta=f"年平均 {avg_act_month:,.0f} 円/月",
        delta_color="off",
    )
    k2.metric(
        "今後の予測 (手取り)",
        f"{pre_total:,.0f} 円",
        delta=f"年平均 {avg_pre_month:,.0f} 円/月",
        delta_color="off",
    )
    k3.metric(
        "追加シミュレーション",
        f"+{sim_total:,.0f} 円",
        delta=(
            f"年平均 +{avg_sim_month:,.0f} 円/月 / 概算投資 {est_sim_cost:,.0f} 円"
            if est_sim_cost > 0
            else f"年平均 +{avg_sim_month:,.0f} 円/月"
        ),
        delta_color="off",
    )
    k4.metric(
        "合計着地予想 (試算後)",
        f"{after_total:,.0f} 円",
        delta=f"年平均 {avg_after_month:,.0f} 円/月",
        delta_color="normal" if sim_total > 0 else "off",
    )

    st.caption(
        f"📊 年単位の月平均（÷12）— 合計着地: **{avg_after_month:,.0f} 円/月** "
        f"（実績 {avg_act_month:,.0f} / 予測 {avg_pre_month:,.0f} / 追加 {avg_sim_month:,.0f}）"
    )

    # --- 2. 中段 積み上げ棒グラフ（年単位の月平均水平線付き） ---
    fig = px.bar(
        df_sum,
        x="月表示",
        y="入金額",
        color="区分",
        category_orders={"月表示": [f"{m}月" for m in range(1, 13)]},
        color_discrete_map=COLOR_MAP,
        text_auto=".0f",
        barmode="stack",
    )
    if after_total > 0:
        fig.add_hline(
            y=avg_after_month,
            line_dash="dash",
            line_width=2,
            line_color="#D62728",
            annotation_text=f"年平均: {avg_after_month:,.0f}円/月",
            annotation_position="top right",
            annotation_bgcolor="rgba(255,255,255,0.85)",
        )
    st.plotly_chart(fig, use_container_width=True)

    # --- 3. 月別詳細テーブル（現状＋シミュレーション内訳） ---
    st.subheader("🔍 月別の詳細内訳")
    default_month_index = 0 if target_year > current_year else current_month - 1
    selected_month_label = st.selectbox(
        "表示月を選択",
        [f"{m}月" for m in range(1, 13)],
        index=default_month_index,
    )
    m_int = int(selected_month_label.replace("月", ""))

    month_detail = df_detail[
        (df_detail["月"] == m_int)
        & ((df_detail["入金額"] > 0) | (df_detail["税引前金額"] > 0))
    ].copy()
    month_detail = month_detail.sort_values(
        ["区分", "入金額"], ascending=[False, False]
    )

    if month_detail.empty:
        st.info(f"{selected_month_label} のデータはありません。")
    else:
        def _format_unit_price(row: pd.Series) -> str:
            val = float(row["税引前金額"])
            qty = float(row["数量"])
            if qty > 0:
                return f"{val:,.0f} ({val / qty:,.0f})"
            return f"{val:,.0f} (0)"

        month_detail["税引前金額(単価)"] = month_detail.apply(_format_unit_price, axis=1)
        show_cols = [
            "区分",
            "口座",
            "コード",
            "銘柄名",
            "数量",
            "税引前金額(単価)",
            "入金額",
        ]
        st.dataframe(
            month_detail[show_cols].style.format({"数量": "{:,.0f}", "入金額": "{:,.0f}"}),
            use_container_width=True,
            hide_index=True,
        )

    # --- 4. 下部 買い増しシミュレーション（保有一覧テーブル編集） ---
    st.divider()
    with st.expander("🧮 買い増しシミュレーション（保有一覧テーブルを編集）", expanded=True):
        col_btn1, col_btn2, _ = st.columns([1.6, 1.8, 3.6])
        if col_btn1.button("追加株数をすべて0にリセット"):
            reset_df = _zero_out_simulation_df(base_editor_df)
            st.session_state["div_holdings_editor"] = reset_df
            st.session_state[sim_state_key] = reset_df.copy()
            _bump_editor_version()
            st.rerun()

        editor_key = f"holdings_data_editor_{st.session_state['holdings_editor_version']}"
        edited_df = st.data_editor(
            base_editor_df,
            key=editor_key,
            use_container_width=True,
            hide_index=True,
            disabled=[
                "銘柄コード",
                "銘柄名称",
                "口座区分",
                "保有株数",
                "概算株価",
                "年間配当/株",
                "受取月",
            ],
            column_config={
                "保有株数": st.column_config.NumberColumn(format="%.0f"),
                "概算株価": st.column_config.NumberColumn(format="%.0f円"),
                "年間配当/株": st.column_config.NumberColumn(format="%.1f円"),
                "試算口座": st.column_config.SelectboxColumn(
                    options=["保有通り", "NISA", "特定"],
                    required=True,
                ),
                "追加株数": st.column_config.NumberColumn(
                    min_value=0.0,
                    max_value=100000.0,
                    step=1.0,
                    format="%.0f",
                ),
            },
        )

        st.session_state[sim_state_key] = edited_df.copy()
        added_rows = edited_df[
            pd.to_numeric(edited_df["追加株数"], errors="coerce").fillna(0) > 0
        ]
        if not added_rows.empty:
            st.caption(
                f"反映中の追加銘柄: {len(added_rows)}件 / "
                f"合計追加株数: {pd.to_numeric(added_rows['追加株数'], errors='coerce').sum():,.0f}株 / "
                f"概算投資額: {est_sim_cost:,.0f}円"
            )
            if col_btn2.button("現在の編集内容をベース一覧に保存"):
                saved_df = edited_df.copy()
                st.session_state["div_holdings_editor"] = saved_df
                st.session_state[sim_state_key] = saved_df.copy()
                _bump_editor_version()
                st.rerun()