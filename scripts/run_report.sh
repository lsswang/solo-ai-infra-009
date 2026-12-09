#!/usr/bin/env bash
# 一键生成正式总报告：样例对账 + 热负载七次基准(含修订差额 + 内存探测)。
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m clothbatch.cli report --runs "${RUNS:-7}"
