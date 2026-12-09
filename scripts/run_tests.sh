#!/usr/bin/env bash
# 本地构建原生库并运行全部对照/台账测试。
set -euo pipefail
cd "$(dirname "$0")/.."
make test
