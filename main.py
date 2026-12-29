from __future__ import annotations

import streamlit as st

from pages.dividends_nisa import render_dividends_nisa_page

st.set_page_config(
    page_title="家計・資産形成最適化ダッシュボード",
    layout="wide",
)

pages = [
    st.Page(
        render_dividends_nisa_page,
        title="配当・NISA枠",
        icon="📈",
        default=True,
    ),
]

nav = st.navigation(pages)
nav.run()