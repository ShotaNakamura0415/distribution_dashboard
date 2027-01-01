distribution_dashboard/
├── main.py                      # アプリエントリポイント・マルチページナビゲーション
├── pages/                       # 画面（UI）層
│   ├── surplus_sim.py           # 💰 投資余力シミュレーター（月次発注コックピット：アクセル役）
│   ├── expenses.py              # 💳 支出モニタリング（日次AIブリーフカード・推移グラフ含む）
│   ├── dividends_nisa.py        # 📈 配当モニタリング（デフォルト表示）
│   └── audit_triage.py          # 🕵️ 監査・トリアージ（任意読込）
├── services/                    # データアクセス・ビジネスロジック層
│   ├── expense_service.py       # Google Sheets (expenseBase) 5シート連携・銀行/カード/ブリーフ集計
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
  [ローカル Python (.venv)]          [Google Drive + GAS (時間主導トリガー / onOpenメニュー)]
  ・extract_pdf.py(Gemini API)          ├─ カードCSV受信 (expense_inbox_csv)
  ・extract_csv.py                      │   └ importCsvFromInbox
  ・sync_sheets.py(OAuth認証)           │       ├ 月次洗い替え取込 / 重複・PDFガード
     └ statement_month単位で            │       ├ 処理済移動 (expense_processed_csv)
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
  ・triage_queue    : 未分類明細の振り分け処理キュー（override / rule / skip）
  ・mobile_inbox    : 未分類明細のスマホ向けトリアージ入力キュー
  ・sync_log        : 取込・洗い替えの実行履歴ログ（カード・銀行共通）
  ・daily_brief_log : 日次AIブリーフの実行結果・予測余力・AIコメント履歴（同日Upsert）
                            │                                 ▲
                            │                                 │ (結果蓄積: 同日Upsert)
                            ├─────────────────────────────────┼──────────────────────────────────┐
                            │                                 │                                  │
                            │ (GCPサービスアカウント           │                                  ▼
                            │  / 読み取り専用 / TTL 5分)      │   ===============================================
                            │                                 │     [3.5. 日次防衛・通知層 : GAS (daily_brief.gs)]
                            │                                 │   ===============================================
                            │                                 │     時間主導トリガー（毎日13:30前後 / CSV取込後）
                            │                                 │     ・参照: ledger_view / bank_tx_raw / mobile_inbox
                            │                                 │     ・2軸分離監視ロジック（非LLM）
                            │                                 │        ① 口座防衛軸 (defenseMonth)
                            │                                 │           - 当月引落済なら自動で翌月へ切替
                            │                                 │           - 本人給与/妻給与/偶数月児童手当の未入金判定
                            │                                 │        ② 利用ペース監視軸 (paceStatementMonth)
                            │                                 │           - 最新請求月の予算ペース・1日上限目安・高額検知
                            │                                 │     ・Gemini API (gemini-3.5-flash-lite)
                            │                                 │        └ サマリーJSONから3〜5行のフィードバック生成
                            │                                 │     ・出力先
                            │                                 │        ├─ ✉ Gmail 日次通知（ブレーキ役：防衛レーダー）
                            │                                 │        └─ 📝 daily_brief_log へ同日Upsert蓄積 ──┘
                            ▼
================================================================================
  [4. 可視化・意思決定層 : distribution_dashboard（Streamlit / 読み取り系）]
================================================================================
  [services/]                                   [外部・手動入力]
  ・expense_service.py  ◀───────────────────    (Google Sheets: expenseBase 5シート)
  ・dividend_service.py ◀───────────────────    ④ SBI証券CSV (SaveFile / distribution)
                         └───────────────────    ⑤ yfinance (株価・配当・受取月 / TTL 12h)
                            │
                            ▼
  [pages/ (st.navigation マルチページ + session_state連携)]
  ├── 📈 配当モニタリング (dividends_nisa.py)
  │     └ 実績＋予測＋買い増し試算、年単位月平均、月別税引後配当をシミュレータへ連携
  ├── 💳 支出モニタリング (expenses.py)
  │     ├ 🤖 日次AIブリーフカード（正常/注意/警戒・AIコメント・予測余力/上限目安）
  │     ├ 📉 予測余力・カード着地予測の日次推移グラフ（daily_brief_log 2日分以上で自動表示）
  │     └ カード請求予定額・銀行固定支出・最新残高の可視化、カード予定額を連携
  ├── 💰 投資余力シミュレーター (surplus_sim.py)  ※発注コックピット（アクセル役）
  │     └ 銀行由来余力（残高＋給与・児童手当－支出－最低維持）＋ 前月分配金100%再投資枠
  └── 🕵️ 監査・トリアージ (audit_triage.py)
        └ 未分類明細・取込ログの確認 ◀───────────────────▶    (Google Sheets: expenseBase)