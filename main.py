from __future__ import annotations

import streamlit as st

from pages.dividends_nisa import render_dividends_nisa_page
from pages.expenses import render_expenses_page
from pages.surplus_sim import render_surplus_sim_page

st.set_page_config(
    page_title="家計・資産形成最適化ダッシュボード",
    layout="wide",
)

pages = [
    st.Page(
        render_surplus_sim_page,
        title="余力＆買い増しシミュレータ",
        icon="💰",
    ),
    st.Page(
        render_expenses_page,
        title="支出・キャッシュアウト",
        icon="💳",
    ),
    st.Page(
        render_dividends_nisa_page,
        title="配当・NISA枠",
        icon="📈",
        default=True,
    ),
]

try:
    from pages.audit_triage import render_audit_triage_page

    pages.append(
        st.Page(
            render_audit_triage_page,
            title="監査・トリアージ",
            icon="🕵️",
        )
    )
except ImportError:
    pass

nav = st.navigation(pages)
nav.run()