#!/usr/bin/env bash
# 实测脚本：交杯前补一杯、交杯后整组撤回重冲。
# 用法: BASE=http://localhost:8000 ./scripts/demo.sh
set -euo pipefail
BASE="${BASE:-http://localhost:8000}"

step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

step "0. 重置并种子（两批豆、六名评员、六种摆法各发一组）"
curl -sS -X POST "$BASE/admin/reset" | jq .
curl -sS "$BASE/groups" | jq .

step "1. 交杯前发现配错：第1组杯位1冲错豆批"
G1=$(curl -sS "$BASE/groups" | jq -r '[.[] | select(.status=="open" and .taster!=null)][0].id')
CUP1=$(curl -sS "$BASE/groups/$G1" | jq -r '.cups[] | select(.position==1 and .status=="valid")')
CODE1=$(echo "$CUP1" | jq -r .code)
PLANNED1=$(echo "$CUP1" | jq -r .planned_batch_id)
WRONG=$(curl -sS "$BASE/bean-batches" | jq -r --argjson p "$PLANNED1" '.[] | select(.id!=$p) | .id')
echo "组$G1 杯码$CODE1 计划豆批$PLANNED1，实际错冲成豆批$WRONG"
curl -sS -X POST "$BASE/cups/$CODE1/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $WRONG}" | jq .

step "2. 按杯码报错 -> 只补这一杯（换码、原位、同豆批）"
SHEET1=$(curl -sS -X POST "$BASE/cups/$CODE1/report")
echo "$SHEET1" | jq .
NEW1=$(echo "$SHEET1" | jq -r .items[0].new_code)

step "3. 同一错杯重报 -> 返回原补冲单"
curl -sS -X POST "$BASE/cups/$CODE1/report" | jq .

step "4. 作废旧码不能交杯"
OLD3=$(curl -sS "$BASE/groups/$G1" | jq -c '[.cups[] | select(.position!=1 and .status=="valid") | .code][0:2] + ["'"$CODE1"'"]')
echo "用含作废旧码 $CODE1 的三个杯码交杯:"
curl -sS -X POST "$BASE/submissions" -H 'Content-Type: application/json' -d "{\"cup_codes\": $OLD3}" | jq .

step "5. 补冲杯登记实际用豆后，凭当前三个杯码交杯成功"
curl -sS -X POST "$BASE/cups/$NEW1/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $PLANNED1}" | jq .
CUR3=$(curl -sS "$BASE/groups/$G1" | jq -c '[.cups[] | select(.status=="valid") | .code]')
curl -sS -X POST "$BASE/submissions" -H 'Content-Type: application/json' -d "{\"cup_codes\": $CUR3}" \
  | jq '{id, status, submitted_at, taster}'

step "6. 交杯后发现配错：第2组杯位3冲错，先交杯再报错"
G2=$(curl -sS "$BASE/groups" | jq -r '[.[] | select(.status=="open" and .taster!=null)][0].id')
CUP3=$(curl -sS "$BASE/groups/$G2" | jq -r '.cups[] | select(.position==3 and .status=="valid")')
CODE3=$(echo "$CUP3" | jq -r .code)
PLANNED3=$(echo "$CUP3" | jq -r .planned_batch_id)
WRONG3=$(curl -sS "$BASE/bean-batches" | jq -r --argjson p "$PLANNED3" '.[] | select(.id!=$p) | .id')
curl -sS -X POST "$BASE/cups/$CODE3/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $WRONG3}" > /dev/null
CODES2=$(curl -sS "$BASE/groups/$G2" | jq -c '[.cups[] | select(.status=="valid") | .code]')
echo "组$G2 杯码$CODE3 错冲豆批$WRONG3（计划$PLANNED3），先交杯: $CODES2"
curl -sS -X POST "$BASE/submissions" -H 'Content-Type: application/json' -d "{\"cup_codes\": $CODES2}" \
  | jq '{id, status, submitted_at}'

step "7. 已交杯报错 -> 撤回整组，三杯换码重冲，原摆法新组待领"
SHEET2=$(curl -sS -X POST "$BASE/cups/$CODE3/report")
echo "$SHEET2" | jq .
NEWG=$(echo "$SHEET2" | jq -r .new_group_id)

step "8. 撤下的杯码不能再交杯"
curl -sS -X POST "$BASE/submissions" -H 'Content-Type: application/json' -d "{\"cup_codes\": $CODES2}" | jq .

step "9. 原摆法留给没领过杯的评员"
OLD_TASTER=$(curl -sS "$BASE/groups/$G2" | jq -r .taster_id)
echo "已领过杯的评员 $OLD_TASTER 领取新组 $NEWG:"
curl -sS -X POST "$BASE/groups/$NEWG/claim" -H 'Content-Type: application/json' \
  -d "{\"taster_id\": $OLD_TASTER}" | jq .
T7=$(curl -sS -X POST "$BASE/tasters" -H 'Content-Type: application/json' -d '{"name": "评员7"}' | jq -r .id)
echo "新评员 $T7（没领过杯）领取新组 $NEWG:"
curl -sS -X POST "$BASE/groups/$NEWG/claim" -H 'Content-Type: application/json' \
  -d "{\"taster_id\": $T7}" | jq '{id, status, origin, taster, arrangement: .arrangement.label, cups: [.cups[] | {code, position, planned_batch}]}'

step "10. 最终各组状态"
curl -sS "$BASE/groups" | jq .
