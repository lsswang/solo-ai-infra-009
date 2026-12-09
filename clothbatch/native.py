"""native/cov.c 的 ctypes 绑定与视图整理。

三种进入方式（与 C ABI 的有符号字节步长对应）：
  contiguous : 五列均为紧凑 array，stride = 元素字节宽（零拷贝传入）；
  strided    : 每列构造带空洞的间隔视图（元素间距 = 2 个槽位），
               用 array 扩展切片批量落位，stride = 2*itemsize；
  negative   : 紧凑列但基址移到最后一个逻辑元素、stride 取负，
               直接验证负步长反向视图（零拷贝）。

`native_run` 的计时覆盖三段：入参整理(prepare) -> 跨语言调用(call)
-> 结果还原(restore)，与纯 Python 标量路径在同一批次数据上比较。
"""
from __future__ import annotations

import ctypes
import time
from array import array
from dataclasses import dataclass
from pathlib import Path

from .model import SegmentTable

ROOT = Path(__file__).resolve().parent.parent
LIB_PATH = ROOT / "native" / "libcov.so"

COV_OK = 0
COV_E_ARG = -1
COV_E_NOMEM = -2

VIEW_CONTIGUOUS = "contiguous"
VIEW_STRIDED = "strided"
VIEW_NEGATIVE = "negative"
VIEWS = (VIEW_CONTIGUOUS, VIEW_STRIDED, VIEW_NEGATIVE)


class NativeCovError(RuntimeError):
    pass


_lib: ctypes.CDLL | None = None


def load_library(path: str | Path | None = None) -> ctypes.CDLL:
    global _lib
    if _lib is not None and path is None:
        return _lib
    lib_path = Path(path) if path else LIB_PATH
    if not lib_path.exists():
        raise NativeCovError(
            f"未找到原生库 {lib_path}；请先在项目根目录运行 `make` "
            f"或 `python -m clothbatch.cli build`")
    lib = ctypes.CDLL(str(lib_path))
    lib.cov_compute_cols.argtypes = [
        ctypes.c_void_p, ctypes.c_int64,   # y base, byte stride
        ctypes.c_void_p, ctypes.c_int64,   # x0
        ctypes.c_void_p, ctypes.c_int64,   # x1
        ctypes.c_void_p, ctypes.c_int64,   # fabric index (int32)
        ctypes.c_void_p, ctypes.c_int64,   # layer index (int32)
        ctypes.c_size_t,                   # n
        ctypes.c_int32,                    # n_fab
        ctypes.c_int32,                    # n_lay
        ctypes.POINTER(ctypes.c_int64),    # fab_out
        ctypes.POINTER(ctypes.c_int64),    # lay_out
    ]
    lib.cov_compute_cols.restype = ctypes.c_int
    if path is None:
        _lib = lib
    return lib


def build_library() -> Path:
    """调用 Makefile 本地构建；返回库路径。"""
    import subprocess
    root = ROOT
    proc = subprocess.run(["make", "-C", str(root)], capture_output=True,
                          text=True)
    if proc.returncode != 0:
        raise NativeCovError(
            f"make 构建失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    if not LIB_PATH.exists():
        raise NativeCovError("make 结束但仍未生成 native/libcov.so")
    # 重新加载以确保拿到新库
    global _lib
    _lib = None
    load_library()
    return LIB_PATH


@dataclass
class NativeResult:
    fabric_total: list[int]
    layer_points: list[list[int]]
    rc: int


@dataclass
class PreparedCall:
    args: tuple
    fout: ctypes.Array
    lout: ctypes.Array
    keepalive: list  # 持有间隔视图缓冲，防止调用期间被回收


def _addr(arr: array) -> int:
    return arr.buffer_info()[0]


def _gap_column(src: array, gap_slots: int) -> array:
    """把紧凑列放进每 gap_slots 个槽位用 1 个的带空洞数组。"""
    out = array(src.typecode, [0]) * (len(src) * gap_slots)
    out[::gap_slots] = src  # array 扩展切片批量赋值（C 层拷贝）
    return out


def prepare_call(table: SegmentTable, view: str = VIEW_CONTIGUOUS
                  ) -> PreparedCall:
    """把同一份列存表整理成 C ABI 参数（含输出数组）。"""
    n = len(table)
    fout = (ctypes.c_int64 * table.n_fab)()
    lout = (ctypes.c_int64 * (table.n_fab * table.n_lay))()
    keepalive: list = [table, fout, lout]

    if view == VIEW_CONTIGUOUS:
        yb, ys = _addr(table.y), table.y.itemsize
        x0b, x0s = _addr(table.x0), table.x0.itemsize
        x1b, x1s = _addr(table.x1), table.x1.itemsize
        fb, fs = _addr(table.f), table.f.itemsize
        lb, ls = _addr(table.l), table.l.itemsize

    elif view == VIEW_STRIDED:
        # 非连续间隔视图：int64 列步长 16 字节（每两个槽位取一个），
        # int32 索引列步长 8 字节。
        gy = _gap_column(table.y, 2)
        gx0 = _gap_column(table.x0, 2)
        gx1 = _gap_column(table.x1, 2)
        gf = _gap_column(table.f, 2)
        gl = _gap_column(table.l, 2)
        keepalive.extend([gy, gx0, gx1, gf, gl])
        yb, ys = _addr(gy), gy.itemsize * 2
        x0b, x0s = _addr(gx0), gx0.itemsize * 2
        x1b, x1s = _addr(gx1), gx1.itemsize * 2
        fb, fs = _addr(gf), gf.itemsize * 2
        lb, ls = _addr(gl), gl.itemsize * 2

    elif view == VIEW_NEGATIVE:
        # 负步长反向视图：基址指向最后一个逻辑元素，步长取负。
        # C 端逻辑下标 i 读到物理第 n-1-i 条记录；排序使结果不变。
        if n == 0:
            raise NativeCovError("负步长视图需要至少一条记录")
        yb = _addr(table.y) + (n - 1) * table.y.itemsize
        x0b = _addr(table.x0) + (n - 1) * table.x0.itemsize
        x1b = _addr(table.x1) + (n - 1) * table.x1.itemsize
        fb = _addr(table.f) + (n - 1) * table.f.itemsize
        lb = _addr(table.l) + (n - 1) * table.l.itemsize
        ys = -table.y.itemsize
        x0s = -table.x0.itemsize
        x1s = -table.x1.itemsize
        fs = -table.f.itemsize
        ls = -table.l.itemsize
    else:
        raise NativeCovError(f"未知视图模式: {view}")

    args = (
        ctypes.c_void_p(yb), ctypes.c_int64(ys),
        ctypes.c_void_p(x0b), ctypes.c_int64(x0s),
        ctypes.c_void_p(x1b), ctypes.c_int64(x1s),
        ctypes.c_void_p(fb), ctypes.c_int64(fs),
        ctypes.c_void_p(lb), ctypes.c_int64(ls),
        ctypes.c_size_t(n),
        ctypes.c_int32(table.n_fab),
        ctypes.c_int32(table.n_lay),
        fout, lout,
    )
    return PreparedCall(args=args, fout=fout, lout=lout, keepalive=keepalive)


def restore_result(table: SegmentTable, prepared: PreparedCall) -> NativeResult:
    fab_total = list(prepared.fout)
    flat = list(prepared.lout)
    L = table.n_lay
    layer_points = [flat[f * L:(f + 1) * L] for f in range(table.n_fab)]
    return NativeResult(fabric_total=fab_total,
                        layer_points=layer_points, rc=COV_OK)


def native_run(table: SegmentTable, view: str = VIEW_CONTIGUOUS,
               lib: ctypes.CDLL | None = None) -> tuple[NativeResult, dict[str, float]]:
    """完整三段式原生调用，返回结果与各阶段毫秒耗时（计时含整理/还原）。"""
    t0 = time.perf_counter()
    prepared = prepare_call(table, view)
    t1 = time.perf_counter()
    rc = (lib or load_library()).cov_compute_cols(*prepared.args)
    t2 = time.perf_counter()
    if rc != COV_OK:
        raise NativeCovError(f"cov_compute_cols 返回错误码 {rc}")
    result = restore_result(table, prepared)
    t3 = time.perf_counter()
    phases = {
        "prepare_ms": (t1 - t0) * 1000.0,
        "call_ms": (t2 - t1) * 1000.0,
        "restore_ms": (t3 - t2) * 1000.0,
        "total_ms": (t3 - t0) * 1000.0,
    }
    return result, phases


def native_counts(table: SegmentTable, view: str = VIEW_CONTIGUOUS,
                  lib: ctypes.CDLL | None = None
                  ) -> tuple[list[int], list[list[int]]]:
    """便捷接口：只取计数矩阵。"""
    res, _ = native_run(table, view, lib=lib)
    return res.fabric_total, res.layer_points
