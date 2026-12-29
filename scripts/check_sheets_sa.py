from __future__ import annotations

from pathlib import Path
import tomllib

import gspread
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


def main() -> None:
    secrets_path = Path(".streamlit/secrets.toml")
    if not secrets_path.exists():
        raise FileNotFoundError(f"Secretsファイルが見つかりません: {secrets_path.resolve()}")

    secrets = tomllib.loads(secrets_path.read_text(encoding="utf-8"))
    exp_cfg = secrets.get("expense_base", {})
    spreadsheet_id = str(exp_cfg.get("spreadsheet_id", "")).strip()
    if not spreadsheet_id:
        raise ValueError("expense_base.spreadsheet_id が未設定です。")

    sa_info = secrets.get("gcp_service_account") or exp_cfg.get("service_account")
    if not sa_info:
        raise ValueError("gcp_service_account が未設定です。")

    sheet_names = dict(DEFAULT_SHEETS)
    sheet_names.update({k: v for k, v in (exp_cfg.get("sheets") or {}).items() if v})

    creds = Credentials.from_service_account_info(dict(sa_info), scopes=SCOPES)
    client = gspread.authorize(creds)

    ss = client.open_by_key(spreadsheet_id)
    print(f"[OK] スプレッドシート接続成功: {ss.title}")
    print(f"     Service Account : {sa_info.get('client_email')}")

    for key, name in sheet_names.items():
        ws = ss.worksheet(name)
        rows = ws.get_all_values()
        row_count = max(len(rows) - 1, 0)
        header = rows[0] if rows else []
        print(f"[OK] {key} ({name}): データ {row_count} 行 / 列数 {len(header)}")


if __name__ == "__main__":
    main()