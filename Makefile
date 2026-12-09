# 本地构建原生覆盖内核 libcov.so（无需网络、无需第三方依赖）
CC      ?= gcc
CFLAGS  ?= -O3 -std=c11 -Wall -Wextra -Wpedantic -fPIC
LDFLAGS ?= -shared

NATIVE_DIR := native
LIB := $(NATIVE_DIR)/libcov.so
SRC := $(NATIVE_DIR)/cov.c

.PHONY: all clean test sample report

all: $(LIB)

$(LIB): $(SRC)
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $<

clean:
	rm -f $(LIB)

# 便捷入口：构建并运行单元/对照测试
test: $(LIB)
	python3 -m unittest discover -s tests -v

# 边界样例双引擎对账 + 样例台账
sample: $(LIB)
	python3 -m clothbatch.cli sample --fresh

# 一键正式报告（样例 + 七次基准 + 内存探测 + 修订差额）
report: $(LIB)
	python3 -m clothbatch.cli report --runs $(RUNS)
