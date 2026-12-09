"""批次数据模型、逐布校验、紧凑列存与可重放二进制格式。

输入 JSON 中墨段支持两种写法：
  对象形式: {"y": 0, "x0": 1, "x1": 9}
  紧凑形式: [y, x0, x1]
所有坐标/扫描线均为整数；原生内核使用 int64，因此校验时要求落在
[-2^63, 2^63-1]。接近 32 位边界（如 ±2147483648）的合法墨段照常接受。
"""
from __future__ import annotations

import hashlib
import json
import struct
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1

SCHEMA = "cloth-batch/1"

# 紧凑二进制批次表魔数与头格式：magic(8) + n_fab/q? 这里统一用定长头。
_BIN_MAGIC = b"CLTHCOV1"
_BIN_HEADER = struct.Struct("<8sqqqI")  # magic, n_fab, n_lay, n_seg, meta_len


class BatchFormatError(ValueError):
    """批次文件本身无法解析（与“某张布无法形成有效墨段”不同）。"""


@dataclass(frozen=True)
class Segment:
    y: int
    x0: int
    x1: int

    def as_list(self) -> list[int]:
        return [self.y, self.x0, self.x1]


@dataclass
class Layer:
    layer_id: str
    segments: list[Segment] = field(default_factory=list)


@dataclass
class Fabric:
    fabric_id: str
    revision: int = 1
    layers: list[Layer] = field(default_factory=list)
    # 该布自身数据无法解析（如坐标类型错误）时记录原因；此时 layers 为空，
    # 校验/回执将其标记为 error，而同批其他布照常处理。
    parse_error: str | None = None


@dataclass
class Batch:
    batch_id: str
    fabrics: list[Fabric]
    schema: str = SCHEMA


# --------------------------------------------------------------------------- #
# JSON 解析
# --------------------------------------------------------------------------- #
def _as_int(value: Any) -> int:
    """把 JSON 数值严格转成整数；拒绝布尔、字符串、非整浮点。"""
    if isinstance(value, bool):
        raise ValueError("布尔值不是合法整数坐标")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError(f"需要整数，得到 {type(value).__name__}: {value!r}")


def parse_segment(raw: Any, where: str) -> Segment:
    if isinstance(raw, (list, tuple)):
        if len(raw) != 3:
            raise ValueError(f"{where}: 紧凑墨段必须是 [y,x0,x1] 三元素，得到 {raw!r}")
        y, x0, x1 = (_as_int(raw[0]), _as_int(raw[1]), _as_int(raw[2]))
    elif isinstance(raw, dict):
        try:
            y = _as_int(raw["y"])
            x0 = _as_int(raw["x0"])
            x1 = _as_int(raw["x1"])
        except KeyError as exc:
            raise ValueError(f"{where}: 墨段缺少字段 {exc}") from None
    else:
        raise ValueError(f"{where}: 墨段必须是对象或 [y,x0,x1]，得到 {raw!r}")
    for name, v in (("y", y), ("x0", x0), ("x1", x1)):
        if not (INT64_MIN <= v <= INT64_MAX):
            raise ValueError(f"{where}: {name}={v} 超出 int64 范围")
    return Segment(y=y, x0=x0, x1=x1)


def batch_from_dict(obj: dict[str, Any]) -> Batch:
    if not isinstance(obj, dict):
        raise BatchFormatError("批次根必须是 JSON 对象")
    batch_id = obj.get("batch_id")
    if not isinstance(batch_id, str) or not batch_id:
        raise BatchFormatError("缺少非空 batch_id")
    raw_fabrics = obj.get("fabrics")
    if not isinstance(raw_fabrics, list):
        raise BatchFormatError("缺少 fabrics 列表")
    fabrics: list[Fabric] = []
    for fi, raw_f in enumerate(raw_fabrics):
        where_f = f"fabrics[{fi}]"
        if not isinstance(raw_f, dict):
            # 整条布记录不是对象：用占位布承载原因，不影响其他布。
            fabrics.append(Fabric(fabric_id=f"fabrics[{fi}]",
                                 parse_error=f"{where_f}: 布记录必须是对象"))
            continue
        fid = raw_f.get("fabric_id")
        if not isinstance(fid, str) or not fid:
            fid = f"fabrics[{fi}]"
            fabrics.append(Fabric(fabric_id=fid,
                                  parse_error=f"{where_f}: 缺少非空 fabric_id"))
            continue
        try:
            rev = raw_f.get("revision", 1)
            if isinstance(rev, bool) or not isinstance(rev, int):
                raise ValueError(f"revision 必须是整数，得到 {rev!r}")
            raw_layers = raw_f.get("layers", [])
            if not isinstance(raw_layers, list):
                raise ValueError("layers 必须是列表")
            layers: list[Layer] = []
            for li, raw_l in enumerate(raw_layers):
                where_l = f"{where_f}({fid}).layers[{li}]"
                if not isinstance(raw_l, dict):
                    raise ValueError(f"{where_l}: 色层记录必须是对象")
                lid = raw_l.get("layer_id", f"L{li}")
                if not isinstance(lid, str) or not lid:
                    raise ValueError(f"{where_l}: 缺少非空 layer_id")
                raw_segs = raw_l.get("segments", [])
                if not isinstance(raw_segs, list):
                    raise ValueError(f"{where_l}({lid}): segments 必须是列表")
                segs = [parse_segment(s, f"{where_l}({lid}).segments[{si}]")
                        for si, s in enumerate(raw_segs)]
                layers.append(Layer(layer_id=lid, segments=segs))
            fabrics.append(Fabric(fabric_id=fid, revision=rev, layers=layers))
        except (ValueError, TypeError, KeyError) as exc:
            # 逐布隔离：解析失败的布登记原因，合法布继续进入同一批次。
            fabrics.append(Fabric(fabric_id=fid,
                                  parse_error=f"malformed_fabric: {exc}"))
    return Batch(batch_id=batch_id, fabrics=fabrics,
                 schema=str(obj.get("schema", SCHEMA)))


def load_batch_file(path: str | Path) -> tuple[Batch, bytes]:
    """读取批次 JSON，返回 (Batch, 原始字节)；原始字节哈希即输入对齐哈希。"""
    p = Path(path)
    raw = p.read_bytes()
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BatchFormatError(f"批次 JSON 解析失败 {p}: {exc}") from None
    return batch_from_dict(obj), raw


# --------------------------------------------------------------------------- #
# 规范化哈希 / 回执对齐
# --------------------------------------------------------------------------- #
def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_hash(obj: Any) -> str:
    return sha256_hex(canonical_json(obj))


def fabric_content_hash(fab: Fabric) -> str:
    """单张布（含版本与全部色层墨段）的内容指纹，用于幂等/冲突判定。"""
    payload = {
        "fabric_id": fab.fabric_id,
        "revision": fab.revision,
        "layers": [
            {"layer_id": lyr.layer_id,
            "segments": [seg.as_list() for seg in lyr.segments]}
            for lyr in fab.layers
        ],
    }
    return canonical_hash(payload)


# --------------------------------------------------------------------------- #
# 逐布校验：坏布报告原因，不影响相邻合法布
# --------------------------------------------------------------------------- #
@dataclass
class FabricStatus:
    index: int
    fabric_id: str
    revision: int
    ok: bool
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "fabric_id": self.fabric_id,
                "revision": self.revision, "ok": self.ok, "reason": self.reason}


@dataclass
class BatchValidation:
    statuses: list[FabricStatus]

    def __getitem__(self, fi: int) -> FabricStatus:
        return self.statuses[fi]

    @property
    def ok_indices(self) -> list[int]:
        return [s.index for s in self.statuses if s.ok]

    def to_dict(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.statuses]


def validate_batch(batch: Batch) -> BatchValidation:
    """逐布校验墨段能否形成有效左闭右开段。

    规则：坐标已在解析期保证为 int64 整数；这里要求每条段 x0 < x1
    （x0==x1 是空段，x0>x1 是反向段，都无法形成有效墨段）。
    一张布任一段无效则整布判为 error 并记录首个原因；其余布照常处理。
    """
    statuses: list[FabricStatus] = []
    for fi, fab in enumerate(batch.fabrics):
        reason: str | None = None
        if fab.parse_error:
            statuses.append(FabricStatus(
                index=fi, fabric_id=fab.fabric_id, revision=fab.revision,
                ok=False, reason=fab.parse_error))
            continue
        for li, lyr in enumerate(fab.layers):
            for si, seg in enumerate(lyr.segments):
                if seg.x0 >= seg.x1:
                    kind = "degenerate_interval" if seg.x0 == seg.x1 else "reversed_interval"
                    reason = (f"{kind}: 布 {fab.fabric_id} 色层 {lyr.layer_id}"
                              f"(layers[{li}]) 第 {si} 条墨段 "
                              f"y={seg.y} 的 x0={seg.x0} 必须严格小于 x1={seg.x1}")
                    break
            if reason:
                break
        statuses.append(FabricStatus(
            index=fi, fabric_id=fab.fabric_id, revision=fab.revision,
            ok=reason is None, reason=reason))
    return BatchValidation(statuses=statuses)


# --------------------------------------------------------------------------- #
# 紧凑列存表：两个引擎共享的同一份输入，零 Python 对象膨胀
# --------------------------------------------------------------------------- #
class SegmentTable:
    """五列 int64/int32 数组 + 布/层元数据。

    记录逻辑顺序任意（生成时按布/层/段追加）；原生内核按 (f,y,x0,...)
    排序，标量实现按 (f,l,y)/(f,y) 分组，故顺序不影响结果。
    """

    def __init__(self, batch_id: str, fabric_ids: list[str],
                 revisions: list[int], layer_ids: list[list[str]],
                 n_lay: int | None = None):
        self.batch_id = batch_id
        self.fabric_ids = list(fabric_ids)
        self.revisions = list(revisions)
        self.layer_ids = [list(x) for x in layer_ids]
        self.n_fab = len(fabric_ids)
        self.n_lay = n_lay if n_lay is not None else max(
            (len(x) for x in self.layer_ids), default=1)
        self.y = array("q")
        self.x0 = array("q")
        self.x1 = array("q")
        self.f = array("i")
        self.l = array("i")

    def add(self, fidx: int, lidx: int, y: int, x0: int, x1: int) -> None:
        self.y.append(y)
        self.x0.append(x0)
        self.x1.append(x1)
        self.f.append(fidx)
        self.l.append(lidx)

    def __len__(self) -> int:
        return len(self.y)

    def metadata(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "fabric_ids": self.fabric_ids,
            "revisions": self.revisions,
            "layer_ids": self.layer_ids,
            "n_lay": self.n_lay,
        }

    def canonical_bytes(self) -> bytes:
        meta = canonical_json(self.metadata())  # 已是 UTF-8 bytes
        head = _BIN_HEADER.pack(_BIN_MAGIC, self.n_fab, self.n_lay,
                                len(self), len(meta))
        return (head + meta
                + self.y.tobytes() + self.x0.tobytes() + self.x1.tobytes()
                + self.f.tobytes() + self.l.tobytes())

    @classmethod
    def from_bytes(cls, data: bytes) -> "SegmentTable":
        magic, n_fab, n_lay, n_seg, meta_len = _BIN_HEADER.unpack_from(data, 0)
        if magic != _BIN_MAGIC:
            raise BatchFormatError("非法的 clothbatch 二进制表魔数")
        off = _BIN_HEADER.size
        meta = json.loads(data[off:off + meta_len].decode("utf-8"))
        off += meta_len
        table = cls(meta["batch_id"], meta["fabric_ids"], meta["revisions"],
                    meta["layer_ids"], n_lay)
        sizes = {
            "y": (array("q"), n_seg * 8), "x0": (array("q"), n_seg * 8),
            "x1": (array("q"), n_seg * 8), "f": (array("i"), n_seg * 4),
            "l": (array("i"), n_seg * 4),
        }
        for name, (arr, nbytes) in sizes.items():
            chunk = data[off:off + nbytes]
            if len(chunk) != nbytes:
                raise BatchFormatError(f"二进制表列 {name} 长度不足")
            arr.frombytes(chunk)
            setattr(table, name, arr)
            off += nbytes
        if len(table) != n_seg:
            raise BatchFormatError("二进制表段数不一致")
        return table

    def write_binary(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self.canonical_bytes())
        return p


def table_from_batch(batch: Batch, validation: BatchValidation | None = None
                     ) -> SegmentTable:
    """把批次中校验通过的布整理为列存表；f 索引保留原始布序槽位。"""
    if validation is None:
        validation = validate_batch(batch)
    n_lay = max((len(fab.layers) for fab in batch.fabrics), default=1)
    table = SegmentTable(
        batch_id=batch.batch_id,
        fabric_ids=[fab.fabric_id for fab in batch.fabrics],
        revisions=[fab.revision for fab in batch.fabrics],
        layer_ids=[[lyr.layer_id for lyr in fab.layers] for fab in batch.fabrics],
        n_lay=max(1, n_lay),
    )
    for fi in validation.ok_indices:
        fab = batch.fabrics[fi]
        for li, lyr in enumerate(fab.layers):
            for seg in lyr.segments:
                table.add(fi, li, seg.y, seg.x0, seg.x1)
    return table
