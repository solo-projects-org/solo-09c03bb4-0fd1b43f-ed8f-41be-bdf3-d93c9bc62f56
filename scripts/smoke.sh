#!/usr/bin/env bash
# 端到端手工冒烟脚本：在已启动的服务上走一遍 建任务→裁决→换表→并发裁决→金标。
# 用法：先启动服务（python wsgi.py 或 docker compose up），再运行本脚本。
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:5000}"
JAR="$(mktemp -d)/cj.txt"
trap 'rm -rf "$(dirname "$JAR")"' EXIT
curl_s() { curl -s -c "$JAR" -b "$JAR" "$@"; }

echo "== 创建任务（samples 下的两张 v1 表，10000ms）"
curl_s -X POST "$BASE/jobs/new" \
  -F "name=smoke" -F "duration_ms=10000" \
  -F "csv_a=@samples/a_v1.csv;type=text/csv" \
  -F "csv_b=@samples/b_v1.csv;type=text/csv" -o /dev/null -w "http=%{http_code}\n"

echo "== 裁决分歧 2000-4000 -> 无人声"
curl_s -X POST "$BASE/jobs/1/adjudicate" \
  -d "start_ms=2000&end_ms=4000&label=silence&version_a=1&version_b=1" -o /dev/null

echo "== 换 A 表（切开分歧区间；原判未变的 2000-3000 应保留裁决）"
curl_s -X POST "$BASE/jobs/1/replace" \
  -F "annotator=A" -F "version_a=1" -F "version_b=1" \
  -F "csv_new=@samples/a_v2_split.csv;type=text/csv" -o /dev/null

echo "== 旧页面版本号再次提交裁决，应被退回"
curl_s -X POST "$BASE/jobs/1/adjudicate" \
  -d "start_ms=2000&end_ms=3000&label=voice&version_a=1&version_b=1" -o /dev/null
curl_s "$BASE/jobs/1" | grep -o "表已换新[^<]*" || true

echo "== 当前有效裁决与作废记录"
VAD_DB="${VAD_DB:-data/vad.sqlite3}" python3 - <<'PY'
import os, sqlite3
conn = sqlite3.connect(os.environ["VAD_DB"])
print("active :", conn.execute("SELECT start_ms,end_ms,label FROM adjudication WHERE active=1").fetchall())
print("voided :", conn.execute("SELECT COUNT(*) FROM adjudication WHERE active=0").fetchone()[0])
PY

echo "== 金标在存在缺标时应被拒（302）"
curl_s -o /dev/null -w "gold http=%{http_code} (期望 302)\n" "$BASE/jobs/1/gold.csv"

echo "== 并发演示：全段覆盖、两处分歧的任务（samples/full_*_v1.csv，12000ms）"
curl_s -X POST "$BASE/jobs/new" \
  -F "name=smoke-concurrent" -F "duration_ms=12000" \
  -F "csv_a=@samples/full_a_v1.csv;type=text/csv" \
  -F "csv_b=@samples/full_b_v1.csv;type=text/csv" -o /dev/null -w "http=%{http_code}\n"

echo "== 两个窗口同时各裁一处（并行发两个请求）"
curl_s -X POST "$BASE/jobs/2/adjudicate" \
  -d "start_ms=3000&end_ms=5000&label=silence&version_a=1&version_b=1" -o /dev/null &
curl_s -X POST "$BASE/jobs/2/adjudicate" \
  -d "start_ms=8000&end_ms=10000&label=silence&version_a=1&version_b=1" -o /dev/null &
wait

echo "== 两处并发裁决都保留 -> 金标应可下载（200）且包含两处结果"
curl_s -o /tmp/smoke_gold.csv -w "gold http=%{http_code} (期望 200)\n" "$BASE/jobs/2/gold.csv"
grep -q "3000,5000,无人声" /tmp/smoke_gold.csv && echo "  含裁决一：3000,5000,无人声"
grep -q "8000,10000,无人声" /tmp/smoke_gold.csv && echo "  含裁决二：8000,10000,无人声"
rm -f /tmp/smoke_gold.csv

echo "完成。打开 $BASE/jobs/1 与 $BASE/jobs/2 可继续在网页上操作。"
