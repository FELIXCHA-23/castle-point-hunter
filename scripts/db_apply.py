"""db/migrations/*.sql 을 이름 순서대로 헌터스 DB 에 적용 (이미 적용한 파일은 건너뜀).
환경변수: HUNTERS_URL, HUNTERS_SERVICE_KEY
"""
import glob, json, os, sys
import requests

url, key = os.environ["HUNTERS_URL"], os.environ["HUNTERS_SERVICE_KEY"]
h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
fail = 0
for path in sorted(glob.glob("db/migrations/*.sql")):
    name = os.path.basename(path)
    sql = open(path, encoding="utf-8").read()
    r = requests.post(f"{url}/rest/v1/rpc/db_apply", headers=h, data=json.dumps({"p_name": name, "p_sql": sql}), timeout=120)
    if r.status_code == 404 or "PGRST202" in r.text:
        print("::error::헌터스 DB 에 db_apply 함수가 없습니다. SQL Editor 에서 supabase_setup.sql 의 'DB 변경 자동 적용' 부분을 한 번 실행해 주세요.")
        sys.exit(1)
    if r.ok:
        print(f"{name}: {r.json()}")
    else:
        fail += 1
        print(f"::error::{name}: {r.status_code} {r.text[:300]}")
sys.exit(1 if fail else 0)
