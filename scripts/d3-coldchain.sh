#!/usr/bin/env bash
# d3-coldchain.sh — D3 OMS 冷链异常单自动处理 (Mac/Linux bash 版)
# 依赖: opencli browser + Browser Bridge Chrome 扩展
set -euo pipefail

SESSION="d3-coldchain"
BASE_URL="https://d3.diansan.com"
TIMEOUT_MS=30000
EXCEPTION_REASON="冷链"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SKU_FILE="$SCRIPT_DIR/d3-coldchain-skus.txt"
SKU_CODES=""

# D3 登录凭据从 scripts/config.env 读取（不入库）；缺配置时用 deploy/config.env.example 默认值
# shellcheck disable=SC1091
source "$SCRIPT_DIR/lib-config.sh"
: "${D3_TENANT:=REPLACE_WITH_YOUR_D3_TENANT}"
: "${D3_USERNAME:=}"
: "${D3_PASSWORD:=}"
