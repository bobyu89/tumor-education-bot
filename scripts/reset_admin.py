"""
管理者忘記密碼、沒有其他管理者可以幫忙重設時用。產生一組一次性密碼，登入後系統會要求設定新密碼。

在主機上執行（docker-compose.yml 所在的資料夾）：
    sudo docker compose exec app python -X utf8 scripts/reset_admin.py            # 只有一位管理者
    sudo docker compose exec app python -X utf8 scripts/reset_admin.py admin      # 指定帳號
本機（專案根目錄）：python -X utf8 scripts/reset_admin.py

帳號若已停用會一併恢復；這個帳號在其他地方的登入都會失效。執行會留在「人員操作紀錄」。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import auth  # noqa: E402
import db    # noqa: E402

BY = "主機指令"


def main(argv: list[str]) -> int:
    if not db.DB_PATH.exists():
        print("找不到資料庫。請先啟動過系統一次，並確認執行的位置正確。")
        return 1
    db.init_db()
    admins = [u["account"] for u in auth.list_staff() if u["role"] == "admin"]
    account = argv[0] if argv else admins[0] if len(admins) == 1 else None
    if account not in admins:
        print("請在指令後面加上管理者帳號：" + ("、".join(admins) if admins else "目前沒有管理者帳號。"
              "請在 .env 設定 ADMIN_ACCOUNT 和 ADMIN_PASSWORD 後重新啟動"))
        return 1
    auth.set_disabled(account, False, BY)
    result = auth.reset_password(account, BY)
    print(f"管理者帳號：{account}\n一次性密碼：{result['password']}\n請登入後立刻設定新密碼。這組密碼只顯示這一次。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
