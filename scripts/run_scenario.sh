#!/usr/bin/env bash
# 端到端演示：启动服务 → 首次导入 → 并行换表 A/E → 断接批次 B → 自检
set -euo pipefail
cd "$(dirname "$0")/.."
BASE=${BASE:-http://127.0.0.1:8000}
JAR=$(mktemp)
trap 'rm -f "$JAR"' EXIT

token() {
  # any page with a form works; /verify always has one, even after import
  curl -sS -b "$JAR" -c "$JAR" "$BASE/verify" | grep -o 'name="csrf_token" value="[^"]*"' | head -1 | sed 's/.*value="//;s/"//'
}

curl -sS -c "$JAR" -o /dev/null "$BASE/"
curl -sS -b "$JAR" -c "$JAR" -d "csrf_token=$(token)" -o /dev/null -w '首次导入样例: %{http_code}\n' "$BASE/import/sample"
curl -sS -b "$JAR" -F "csrf_token=$(token)" -F 'label=A 线换表' -F 'routes=A' \
  -F "file=@samples/stop_times_v2_a.csv" -o /dev/null -w '上传 A: %{http_code}\n' "$BASE/upload"
curl -sS -b "$JAR" -F "csrf_token=$(token)" -F 'label=E 线换表' -F 'routes=E' \
  -F "file=@samples/stop_times_v2_b.csv" -o /dev/null -w '上传 E: %{http_code}\n' "$BASE/upload"
curl -sS -b "$JAR" -F "csrf_token=$(token)" -F 'label=B 线断接' -F 'routes=B' \
  -F "file=@samples/stop_times_v2_broken.csv" -o /dev/null -w '上传 B(断接): %{http_code}\n' "$BASE/upload"
curl -sS -b "$JAR" -d "csrf_token=$(token)" -o /dev/null -w '发布批次 2 (A): %{http_code}\n' "$BASE/batches/2/publish"
curl -sS -b "$JAR" -d "csrf_token=$(token)" -o /dev/null -w '发布批次 3 (E): %{http_code}\n' "$BASE/batches/3/publish"
curl -sS -b "$JAR" -o /tmp/verify_demo.html -d "csrf_token=$(token)" -w '数据自检: %{http_code}\n' "$BASE/verify"
grep -o '检查约定：[0-9]* 条' /tmp/verify_demo.html || true
grep -o '发现断接：[0-9]* 条' /tmp/verify_demo.html || true
grep -q '全部一致' /tmp/verify_demo.html && echo '自检结论：全部一致'
