distribution_dashboard/
├── main.py                      # アプリエントリポイント・マルチページナビゲーション
├── pages/                       # 画面（UI）層
│   ├── surplus_sim.py           # 💰 余力＆買い増しシミュレータ
│   ├── expenses.py              # 💳 支出・キャッシュアウト
│   ├── dividends_nisa.py        # 📈 配当モニタリング（デフォルト表示）
│   └── audit_triage.py          # 🕵️ 監査・トリアージ（任意読込）
├── services/                    # データアクセス・ビジネスロジック層
│   ├── expense_service.py       # Google Sheets (expenseBase) 連携・銀行/カード集計
│   └── dividend_service.py      # SBI証券CSV解析・yfinance取得・配当予測/試算ロジック
├── .streamlit/
│   └── secrets.toml             # 認証情報（GCPサービスアカウント鍵・シートID等 ※Git除外）
├── requirements.txt             # 依存パッケージ定義
└── .gitignore                   # secrets.toml / .venv / キャッシュ等の除外設定

================================================================================
  [1. 外部データソース]
================================================================================
  ① 楽天カード確定明細 (PDF)       ② 楽天e-NAVI 未確定明細 (CSV)    ③ 銀行入出金明細 (CSV)
             │                                │                              │
             ▼                                ▼                              ▼
================================================================================
  [2. データ収集・ETL層 : expenseAnalysis（書き込み系）]
================================================================================
  [ローカル Python (.venv)]          [Google Drive + GAS (時間主導トリガー)]
  ・extract_pdf.py(Gemini API)          ├─ カードCSV受信 (expense_inbox_csv)
  ・extract_csv.py                      │   └ importCsvFromInbox
  ・sync_sheets.py(OAuth認証)           │       ├ 月次洗い替え取込 / 重複・PDFガード
     └statement_month単位で             │       ├ 処理済移動 (expense_processed_csv)
        月次洗い替えアップロード         │       └ トリアージ自動化
                                        │         (refreshTriageQueue / applyTriageQueue)
                                        │
                                        └─ 銀行CSV受信 (bank_inbox_csv)  ← 時間主導トリガー
                                         └ 銀行明細自動取込 (importBankCsvFromInbox)
                                             ├ 摘要正規化（カタカナ・記号正規化）
                                             ├ 重複検知・支出/振替/カード引落の自動区分
                                             ├ bank_tx_raw へ追記・sync_log 記録
                                             └ 処理済フォルダへ移動
             │                                │                              │
             └──────────────┬─────────────────┴──────────────────────────────┘
                            ▼
================================================================================
  [3. データ基盤・マスタ層 : Google Sheets (expenseBase)]
================================================================================
  ・tx_raw          : カード明細生データ（月次洗い替え）
  ・bank_tx_raw     : 銀行入出金生データ（残高・給与・固定支出・カード引落除外）
  ・rules_group     : 店舗名正規表現 → カテゴリ自動分類マスタ（NFKC正規化）
  ・overrides       : 個別明細の手動カテゴリ上書きマスタ
  ・ledger_view     : tx_raw + rules_group + overrides を統合した集計用ビュー
  ・mobile_inbox    : 未分類明細のスマホ向けトリアージ入力キュー
  ・sync_log        : 取込・洗い替えの実行履歴ログ（カード・銀行共通）
                            │
                            │ (GCPサービスアカウント / 読み取り専用 / TTL 5分キャッシュ)
                            ▼
================================================================================
  [4. 可視化・意思決定層 : distribution_dashboard（Streamlit / 読み取り系）]
================================================================================
  [services/]                                   [外部・手動入力]
  ・expense_service.py  ◀───────────────────    (Google Sheets: expenseBase)
  ・dividend_service.py ◀───────────────────    ④ SBI証券CSV (SaveFile / distribution)
                         └───────────────────    ⑤ yfinance (株価・配当・受取月 / TTL 12h)
                            │
                            ▼
  [pages/ (st.navigation マルチページ + session_state連携)]
  ├── 📈 配当モニタリング (dividends_nisa.py)
  │     └ 実績＋予測＋買い増し試算、年単位月平均、月別税引後配当をシミュレータへ連携
  ├── 💳 支出モニタリング (expenses.py)
  │     └ カード請求予定額・銀行固定支出・最新残高の可視化、カード予定額を連携
  ├── 💰 投資余力シミュレーター (surplus_sim.py▶
  │     └ 銀行由来余力（残高＋給与・児童手当－支出－最低維持）＋ 前月分配金100%再投資枠
  └── 🕵️ 監査・トリアージ (audit_triage.py)
        └ 未分類明細・取込ログの確認　◀───────────────────▶    (Google Sheets: expenseBase)