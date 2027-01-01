"""
部署檔測試：相依版本、備份、更新前先備份。用假的 docker，不需要 Docker、不連外、不碰主機設定。

執行：cd backend && python -X utf8 test_deploy.py
"""
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_pass = _fail = 0


def check(name, cond, extra=""):
    global _pass, _fail
    if cond:
        _pass += 1; print(f"  ✓ {name}")
    else:
        _fail += 1; print(f"  ✗ {name}  ← 失敗 {extra}")


print("=== 相依版本 ===")


def reqs(name):
    """{套件: (原始版本條件, [(比較, 版本)])}"""
    out = {}
    for line in (ROOT / "backend" / name).read_text(encoding="utf-8").splitlines():
        m = re.match(r"([a-z0-9-]+)(?:\[\w+\])?([<>=!~][^#]*)?", line.split("#")[0].strip())
        if m:
            out[m[1]] = [(op, tuple(map(int, v.split(".")))) for op, v in re.findall(r"(==|>=|<=|<|>)\s*([\d.]+)", m[2] or "")]
    return out


OPS = {">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, "==": lambda a, b: a == b}
deploy, dev = reqs("requirements-deploy.txt"), reqs("requirements.txt")
check("部署版本全部固定", deploy and all([op for op, _ in v] == ["=="] for v in deploy.values()), deploy)
check("部署用的套件都列在 requirements.txt", set(deploy) <= set(dev), set(deploy) - set(dev))
for name, pin in deploy.items():
    check(f"{name} 在 requirements.txt 的範圍內", all(OPS[op](pin[0][1], v) for op, v in dev.get(name, [])))
check("tokenizers 兩邊都在 1.0 以下", deploy["tokenizers"][0][1] < (1,) and ("<", (1,)) in dev["tokenizers"])

compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
check("停止前等 60 秒、紀錄檔有上限", "stop_grace_period: 60s" in compose and compose.count("logging: *logging") == 2 and "max-size" in compose)

if sys.platform == "win32" or not all(map(shutil.which, ("bash", "openssl", "tar"))):
    print("（這台電腦沒有 bash／openssl／tar，略過備份腳本的測試）")
    print(f"\n通過 {_pass} / {_pass + _fail}"); sys.exit(_fail != 0)

T = Path(tempfile.mkdtemp(prefix="deploy_"))
DATA, BIN, APP = T / "data", T / "bin", T / "base" / "app"
for d in (DATA, BIN, APP):
    d.mkdir(parents=True)
# 假的 docker：在本機執行原本要在容器裡跑的指令，把 /app/data 換成暫存資料夾；呼叫過程記在 docker.log
(BIN / "docker").write_text(f"""#!/usr/bin/env bash
echo "$*" >> {T}/docker.log
case "$*" in
  "compose ps"*) [ -n "$STOPPED" ] || echo abc ;;
  "volume ls"*) [ -z "$FIRST" ] && echo app_app_data; exit 0 ;;
  "compose exec"*|"compose run"*) [ -z "$BROKEN" ] || exit 1; bash -c "$(printf '%s' "${{!#}}" | sed 's#/app/data#{DATA}#g')" ;;
esac
""")
(BIN / "python").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
(BIN / "git").write_text("#!/bin/sh\nexit 0\n")
(BIN / "curl").write_text("#!/bin/sh\necho ok\n")
for f in BIN.iterdir():
    f.chmod(0o755)
pw = T / "pass"
pw.write_text("test-password\n"); pw.chmod(0o600)
env = {**os.environ, "PATH": f"{BIN}:{os.environ['PATH']}", "BACKUP_PASS_FILE": str(pw), "BACKUP_DIR": str(T / "backups"),
       "BASE": str(T / "base"), "CRON_FILE": str(T / "cron")}
env.pop("COMPOSE", None)
LAST = DATA / "last_backup"


def run(script, **extra):
    (T / "docker.log").write_text("")
    r = subprocess.run(["bash", str(script)], cwd=APP, env={**env, **extra}, input="\n\n\n\n", capture_output=True, text=True, encoding="utf-8")
    return r, (T / "docker.log").read_text()


def files():
    return sorted(p.name for p in (T / "backups").glob("*")) if (T / "backups").exists() else []


print("\n=== 備份 ===")
BACKUP = ROOT / "deploy" / "backup.sh"
r, _ = run(BACKUP)
check("還沒有資料庫：結束代碼 3、不留檔案、不記成功時間", r.returncode == 3 and not files() and not LAST.exists(), r.stderr)
con = sqlite3.connect(DATA / "tumor_bot.sqlite3")
con.execute("CREATE TABLE t (x)"); con.execute("INSERT INTO t VALUES ('資料')"); con.commit(); con.close()
r, log = run(BACKUP)
(DATA / "leaflets" / "hemato-oncology").mkdir(parents=True)
for i in range(40):        # 上架過的單張排在資料庫後面，讀取檔案清單時不可以提早中斷
    (DATA / "leaflets" / "hemato-oncology" / f"ONC-{i}.md").write_text("單張" * 2000, encoding="utf-8")
LAST.unlink(missing_ok=True); [p.unlink() for p in (T / "backups").glob("*")]
r, log = run(BACKUP)
check("備份成功，只留一個加密檔", r.returncode == 0 and len(files()) == 1 and files()[0].endswith(".tar.gz.enc"), r.stdout + r.stderr)
at = datetime.fromisoformat(LAST.read_text().strip())
check("last_backup 是含時區的 ISO 時間", abs((datetime.now(timezone.utc) - at).total_seconds()) < 60)
out = subprocess.run(f"openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass file:{pw} -in {T}/backups/{files()[0]} | tar -xzO ./tumor_bot.sqlite3",
                     shell=True, capture_output=True).stdout
check("解得開，資料在裡面", out.startswith(b"SQLite format 3") and "資料".encode() in out)
r, log = run(BACKUP, STOPPED="1")
check("服務沒在執行時改用一次性容器，仍能備份", r.returncode == 0 and "compose run --rm --no-deps" in log and "compose exec" not in log, r.stderr)
LAST.write_text("old"); before = files()
r, _ = run(BACKUP, BROKEN="1")
check("讀不到資料夾：失敗（不是當成沒有資料庫）", r.returncode == 1 and LAST.read_text() == "old" and files() == before, r.stderr)
good = (DATA / "tumor_bot.sqlite3").read_bytes()
(DATA / "tumor_bot.sqlite3").write_bytes(b"not a database" * 100)
r, _ = run(BACKUP)
check("資料庫損壞：失敗、不留半個檔案、不更新時間", r.returncode == 1 and LAST.read_text() == "old" and not any(f.endswith(".part") for f in files()), r.stderr)
(DATA / "tumor_bot.sqlite3").write_bytes(good)

print("\n=== 更新（install.sh）===")
INSTALL = ROOT / "deploy" / "aws" / "install.sh"
if os.geteuid() != 0:
    print("  （不是 root，略過）")
else:
    (T / "base" / ".bootstrap-done").touch(); (T / "base" / "deploy_key").touch()
    (APP / ".git").mkdir(); (APP / ".env").write_text("DOMAIN=x\n")
    shutil.copytree(ROOT / "deploy", APP / "deploy")
    r, log = run(INSTALL)
    steps = log.splitlines()
    i_up = next((i for i, s in enumerate(steps) if "up -d --build" in s), -1)
    i_bk = next((i for i, s in enumerate(steps) if "compose exec" in s), 99)
    check("先備份，再更新", r.returncode == 0 and 0 <= i_bk < i_up, r.stdout[-500:] + r.stderr)
    cron = (T / "cron").read_text()
    check("設定每日備份", re.match(r"\d\d \d\d \* \* \* root cd \S+/app && bash deploy/backup.sh", cron), cron)
    r, log = run(INSTALL, BROKEN="1")
    check("備份失敗就停止，不更新", r.returncode == 1 and "up -d" not in log and "已停止更新" in r.stderr, r.stderr)
    new_pw = T / "newpass"
    r, log = run(INSTALL, FIRST="1", BACKUP_PASS_FILE=str(new_pw))
    check("第一次安裝：產生密碼檔並顯示一次，沒有舊資料所以不備份",
          r.returncode == 0 and new_pw.stat().st_mode & 0o777 == 0o600 and new_pw.read_text().strip() in r.stdout and "compose exec" not in log, r.stderr)
    old = T / "base" / "install.sh"
    old.write_text("#!/usr/bin/env bash\n" + INSTALL.read_text(encoding="utf-8"), encoding="utf-8")
    r, log = run(old)
    check("主機上的舊腳本會換成新的，並用新的繼續", r.returncode == 0 and old.read_bytes() == INSTALL.read_bytes() and log.count("up -d --build") == 1, r.stderr)

shutil.rmtree(T)
print(f"\n{'=' * 40}\n通過 {_pass} / {_pass + _fail}")
sys.exit(_fail != 0)
