#!/usr/bin/env bash
# 端到端自测：对运行中的服务执行完整业务流（左右分台领词版）。
# 用法: bash scripts/e2e.sh [BASE_URL]
set -u
BASE="${1:-http://127.0.0.1:8000}"
PASS=0
FAIL=0

check() { # check <描述> <期望子串> <实际JSON>；固定字符串匹配，方括号无需转义
  if echo "$3" | grep -Fq "$2"; then
    echo "  PASS: $1"
    PASS=$((PASS+1))
  else
    echo "  FAIL: $1"
    echo "        期望包含: $2"
    echo "        实际: $3"
    FAIL=$((FAIL+1))
  fi
}

post() { curl -sS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }
get()  { curl -sS "$BASE$1"; }

echo "== 0. 重置到开场状态（需服务以 ALLOW_TEST_RESET=1 启动） =="
RR=$(post /internal/reset '{}')
check "自测重置生效" '"status":"reset"' "$RR"

echo "== 1. 开场状态 =="
check "两台进度均为 0" '"last_line_no":0' "$(get /api/progress)"
check "暂无稿件" '"total_lines":0' "$(get /api/script)"

echo "== 2. 提交分台稿（共用/1号/2号/共用） =="
RESP=$(post /api/script '{"lines":[
  {"line_no":1,"text":"共用开场","prompters":[1,2]},
  {"line_no":2,"text":"左台专属","prompters":[1]},
  {"line_no":3,"text":"右台专属","prompters":[2]},
  {"line_no":4,"text":"共用结尾","prompters":[1,2]}]}')
check "收稿成功 version=1" '"version":1' "$RESP"
check "全稿查询含归属" '"line_no":2,"text":"左台专属","prompters":[1]' "$(get /api/script/lines)"

echo "== 3. 两台开场凭 0 领共用行 =="
R1=$(post /api/prompters/1/lines '{"last_line_no":0}')
check "1号机领第1行" '"line_no":1,"text":"共用开场"' "$R1"
check "第1行为两台共用" '"line":{"line_no":1,"text":"共用开场","prompters":[1,2]}' "$R1"
R2=$(post /api/prompters/2/lines '{"last_line_no":0}')
check "2号机领第1行" '"line_no":1,"text":"共用开场"' "$R2"

echo "== 4. 各领各的：1号跳过3号行、2号跳过2号行 =="
R1=$(post /api/prompters/1/lines '{"last_line_no":1}')
check "1号机领第2行(左台)" '"line":{"line_no":2,"text":"左台专属","prompters":[1]}' "$R1"
check "1号机进度=2" '"last_line_no":2' "$R1"
R2=$(post /api/prompters/2/lines '{"last_line_no":1}')
check "2号机跳过2行号领第3行" '"line":{"line_no":3,"text":"右台专属","prompters":[2]}' "$R2"
check "2号机进度=3" '"last_line_no":3' "$R2"

echo "== 5. 跳过的行号不能拿来领词 =="
RG=$(post /api/prompters/1/lines '{"last_line_no":3}')
check "1号拿未越过的3号行号->gap 409" '"reason":"gap"' "$RG"
check "gap 报当前进度2" '"current_last_line_no":2' "$RG"
check "拒绝后进度不动" '"prompter_id":1,"last_line_no":2' "$(get /api/prompters/1/progress)"

echo "== 6. 两台领到共用结尾，随后本台稿尾报暂无 =="
R1=$(post /api/prompters/1/lines '{"last_line_no":2}')
check "1号机跳过3领第4行" '"line_no":4,"text":"共用结尾"' "$R1"
R2=$(post /api/prompters/2/lines '{"last_line_no":3}')
check "2号机领第4行" '"line_no":4,"text":"共用结尾"' "$R2"
T1=$(post /api/prompters/1/lines '{"last_line_no":4}')
check "1号机稿尾 no_line" '"status":"no_line"' "$T1"
check "稿尾进度不动" '"last_line_no":4' "$T1"

echo "== 7. 重发幂等（含落在跳过行号上的旧值） =="
R1R=$(post /api/prompters/1/lines '{"last_line_no":0}')
check "重发last=0返回当前第4行" '"line_no":4,"text":"共用结尾"' "$R1R"
R1S=$(post /api/prompters/1/lines '{"last_line_no":3}')
check "用跳过行号3重发仍返回第4行" '"line_no":4,"text":"共用结尾"' "$R1S"
check "重发进度不回退" '"last_line_no":4' "$R1S"

echo "== 8. 换稿：未领行可改词改派，已领行受保护 =="
# 当前两台都领到第 4 行：1..4 全部被至少一台领过，其中第 2 行只 1 号领过、第 3 行只 2 号领过。
# 已领行文字不能动；未领视角的改派受"不得补派"限制。先验证补派 409：
RBAD=$(post /api/script '{"lines":[
  {"line_no":1,"text":"共用开场","prompters":[1,2]},
  {"line_no":2,"text":"左台专属","prompters":[1,2]},
  {"line_no":3,"text":"右台专属","prompters":[2]},
  {"line_no":4,"text":"共用结尾","prompters":[1,2]}]}')
check "换稿被拒：2号已越过第2行不能补派" '"reason":"backfill_forbidden"' "$RBAD"
check "补派违规首处报行号2" '"line_no":2' "$RBAD"
check "整份退回原稿仍4行" '"total_lines":4' "$(get /api/script)"

# 合规换稿：1..4 原文与归属全部保留（都已领过），仅追加第 5 行（续稿）。
ROK=$(post /api/script '{"lines":[
  {"line_no":1,"text":"共用开场","prompters":[1,2]},
  {"line_no":2,"text":"左台专属","prompters":[1]},
  {"line_no":3,"text":"右台专属","prompters":[2]},
  {"line_no":4,"text":"共用结尾","prompters":[1,2]},
  {"line_no":5,"text":"续写第五句","prompters":[1,2]}]}')
check "合规续稿 version=2" '"version":2' "$ROK"
check "续稿后共5行" '"total_lines":5' "$(get /api/script)"

echo "== 9. 换稿后续领与重发 =="
RR=$(post /api/prompters/1/lines '{"last_line_no":4}')
check "1号机续领第5行" '"line_no":5,"text":"续写第五句"' "$RR"
RID=$(post /api/prompters/2/lines '{"last_line_no":3}')
check "2号机重发旧请求幂等第4行" '"line_no":4,"text":"共用结尾"' "$RID"
RR2=$(post /api/prompters/2/lines '{"last_line_no":4}')
check "2号机再续领第5行" '"line_no":5,"text":"续写第五句"' "$RR2"

echo "== 10. 已领行保护：改词/撤派/缺行均 409 =="
RM=$(post /api/script '{"lines":[
  {"line_no":1,"text":"被篡改的开场","prompters":[1,2]},
  {"line_no":2,"text":"左台专属","prompters":[1]},
  {"line_no":3,"text":"右台专属","prompters":[2]},
  {"line_no":4,"text":"共用结尾","prompters":[1,2]},
  {"line_no":5,"text":"续写第五句","prompters":[1,2]}]}')
check "改已领行文字报行号1" '"line_no":1' "$RM"
check "reason=line_mismatch" '"reason":"line_mismatch"' "$RM"
RO=$(post /api/script '{"lines":[
  {"line_no":1,"text":"共用开场","prompters":[2]},
  {"line_no":2,"text":"左台专属","prompters":[1]},
  {"line_no":3,"text":"右台专属","prompters":[2]},
  {"line_no":4,"text":"共用结尾","prompters":[1,2]},
  {"line_no":5,"text":"续写第五句","prompters":[1,2]}]}')
check "撤掉1号对已领行1的归属" '"reason":"owner_removed_taken"' "$RO"
check "撤派违规报行号1" '"line_no":1' "$RO"
RDEL=$(post /api/script '{"lines":[
  {"line_no":1,"text":"共用开场","prompters":[1,2]},
  {"line_no":2,"text":"左台专属","prompters":[1]},
  {"line_no":3,"text":"右台专属","prompters":[2]},
  {"line_no":4,"text":"共用结尾","prompters":[1,2]}]}')
check "删掉已领的第5行" '"reason":"missing_taken_line"' "$RDEL"
check "缺行报行号5" '"line_no":5' "$RDEL"
check "退回后仍是5行版本" '"total_lines":5' "$(get /api/script)"

echo "== 11. 结构与归属校验 =="
RDUP=$(post /api/script '{"lines":[{"line_no":1,"text":"x"},{"line_no":1,"text":"y"}]}')
check "重复行号被拒" '"reason":"duplicate_line_no"' "$RDUP"
RGAP=$(post /api/script '{"lines":[{"line_no":1,"text":"x"},{"line_no":3,"text":"y"}]}')
check "缺号被拒" '"reason":"non_consecutive_line_no"' "$RGAP"
ROWN=$(post /api/script '{"lines":[{"line_no":1,"text":"x","prompters":[3]}]}')
check "非法归属被拒" '"reason":"invalid_owner"' "$ROWN"

echo
echo "结果: PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
