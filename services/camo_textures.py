"""涂装贴图解码：一条 CamouflageEntry → 逐 mfm stem 的 RGBA 图层。

对齐 wows-toolkit：

- ``crates/wowsunpack/src/export/camo_textures.rs::decode_mat_scheme``（分类 → 贴图 → 解码）
- ``crates/wowsunpack/src/export/texture.rs``（``bake_tiled_camo_png`` / ``zone_mask_fraction``）

**α 语义**：只有「烘焙出来的 zone mask」会带半透明 α（= 覆盖度，0 表示透出底色）；
真实手绘 albedo 一律强制 α=255（DDS 里存的 α 是光泽/高度，不是覆盖度）。
这条不变量是合成层判断「直通 / 重着色 / 不透明替换」的依据。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import numpy as np

from services.camo_service import (CamouflageEntry, classify_part_category,
                                   resolve_part_texture)

#: zone mask 判定：主色通道 / 近黑像素占比阈值（对齐上游 `zone_mask_fraction >= 0.90`）
ZONE_MASK_MIN_FRACTION = 0.90
#: 主色通道需比另两个通道高出多少倍才算「该 zone 的颜色」（避免灰蓝手绘贴图被误判为蓝区）
ZONE_DOMINANCE = 2.0
#: 近黑阈值（0-255）
ZONE_BLACK_MAX = 30


@dataclass(frozen=True)
class CamoLayer:
    """一张已解码的涂装贴图（部件 UV 空间）。"""

    width: int
    height: int
    rgba: np.ndarray           # (H, W, 4) uint8；α = 覆盖度（手绘 albedo 恒 255）
    source: str = ""           # 源贴图 VFS 路径（日志/探针用）


@dataclass(frozen=True)
class DecodedPart:
    """某个 mfm stem 解出的涂装部件：分类 + 贴图 + UV 变换键。"""

    category: str
    layer: CamoLayer


def zone_masks(rgba: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(黑, 红, 绿, 蓝) 四个 zone 掩膜。

    主色判定要求**明显占优**（≥ 另两通道的 :data:`ZONE_DOMINANCE` 倍），否则手绘 albedo
    里「略微偏蓝」的灰色船体也会被当成蓝区（实测 `mat_Steel_01_a.dds` 140/145/151 全被
    判成蓝区），烘焙出一张纯色图。
    """
    r = rgba[..., 0].astype(np.int32)
    g = rgba[..., 1].astype(np.int32)
    b = rgba[..., 2].astype(np.int32)
    near_black = (r <= ZONE_BLACK_MAX) & (g <= ZONE_BLACK_MAX) & (b <= ZONE_BLACK_MAX)
    red = (r > ZONE_BLACK_MAX) & (r >= g * ZONE_DOMINANCE) & (r >= b * ZONE_DOMINANCE)
    green = (g > ZONE_BLACK_MAX) & (g >= r * ZONE_DOMINANCE) & (g >= b * ZONE_DOMINANCE)
    blue = (b > ZONE_BLACK_MAX) & (b >= r * ZONE_DOMINANCE) & (b >= g * ZONE_DOMINANCE)
    return near_black, red, green, blue


def zone_mask_fraction(rgba: np.ndarray) -> float:
    """zone mask 像素占比（红/绿/蓝主导或近黑）。"""
    h, w = rgba.shape[:2]
    black, red, green, blue = zone_masks(rgba)
    return float((black | red | green | blue).sum()) / float(h * w)


def _linear_to_srgb(x: np.ndarray) -> np.ndarray:
    x = np.clip(x, 0.0, 1.0)
    return (np.where(x <= 0.0031308, x * 12.92,
                     1.055 * np.power(x, 1.0 / 2.4) - 0.055) * 255.0).astype(np.uint8)


def bake_zone_mask(rgba: np.ndarray, colors, tiled: bool) -> np.ndarray | None:
    """把 zone mask 按颜色方案上色为 RGBA；不是 zone mask 时返回 None。

    - zone 由主色通道判定：红→color1、绿→color2、蓝→color3、黑→color0；
    - 颜色是**线性**空间，写回前转 sRGB；
    - 黑区语义随 ``tiled``：``tiled=False`` → α=0（透出底色），``tiled=True`` → α=255
      （黑就是图案色）。
    """
    black, red, green, blue = zone_masks(rgba)
    h, w = rgba.shape[:2]
    frac = float((black | red | green | blue).sum()) / float(h * w)
    if frac < ZONE_MASK_MIN_FRACTION:
        return None
    c = np.asarray(colors, dtype=np.float64).reshape(4, 4)
    if c.max() > 1.001:
        c = c / 255.0
    srgb = [_linear_to_srgb(c[i][:3]) for i in range(4)]
    out = np.zeros((h, w, 4), np.uint8)
    for i, mask in enumerate((black, red, green, blue)):
        if not mask.any():
            continue
        col = srgb[i]
        out[..., 0][mask] = col[0]
        out[..., 1][mask] = col[1]
        out[..., 2][mask] = col[2]
    out[..., 3] = 255
    if not tiled:
        out[..., 3][black] = 0
    return out


def _dds_to_rgba(dds_bytes: bytes) -> np.ndarray | None:
    from services.export_service import dds_to_rgba
    return dds_to_rgba(dds_bytes)


class CamoTextureDecoder:
    """贴图解码 + 进程内缓存（同一张贴图被多艘船复用 → 只解码一次）。

    ``max_entries`` 限制缓存张数（512² RGBA ≈ 1MB/张）。
    """

    def __init__(self, max_entries: int = 48):
        self._lock = threading.Lock()
        self._cache: dict[tuple, CamoLayer | None] = {}
        self._order: list[tuple] = []
        self._max = max(1, int(max_entries))

    def decode_texture(self, path: str, dds_bytes: bytes | None, *,
                       colors=None, tiled: bool = False) -> CamoLayer | None:
        """单张贴图 → CamoLayer（zone mask 上色 / 手绘 albedo 原样强制不透明）。"""
        if not dds_bytes:
            return None
        colors_key = None
        if colors is not None:
            try:
                colors_key = tuple(round(float(v), 5) for v in np.asarray(colors).reshape(-1)[:16])
            except Exception:  # noqa: BLE001
                colors_key = None
        key = (path, colors_key, bool(tiled))
        with self._lock:
            if key in self._cache:
                self._touch(key)
                return self._cache[key]
        rgba = self._decode_uncached(path, dds_bytes, colors_key, tiled)
        with self._lock:
            self._cache[key] = rgba
            self._touch(key)
            while len(self._order) > self._max:
                drop = self._order.pop(0)
                self._cache.pop(drop, None)
        return rgba

    def _touch(self, key: tuple) -> None:
        try:
            self._order.remove(key)
        except ValueError:
            pass
        self._order.append(key)

    @staticmethod
    def _decode_uncached(path: str, dds_bytes: bytes, colors_key, tiled: bool) -> CamoLayer | None:
        try:
            rgba = _dds_to_rgba(dds_bytes)
        except Exception:  # noqa: BLE001
            return None
        if rgba is None or rgba.ndim != 3 or rgba.shape[2] < 4:
            return None
        out = None
        if colors_key is not None:
            out = bake_zone_mask(rgba, colors_key, tiled)
        if out is None:
            # 真实手绘 albedo：α 存的是光泽/高度 → 强制不透明（覆盖度 1）
            out = np.array(rgba, dtype=np.uint8, copy=True)
            out[..., 3] = 255
        h, w = out.shape[:2]
        return CamoLayer(width=w, height=h, rgba=out, source=path)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._order.clear()


#: 进程级共享解码器（跨船复用）
_DECODER = CamoTextureDecoder()


def shared_decoder() -> CamoTextureDecoder:
    return _DECODER


def decode_scheme(entry: CamouflageEntry, stems, loader,
                  decoder: CamoTextureDecoder | None = None) -> dict[str, DecodedPart]:
    """把一条 camo 条目解码成 ``{mfm stem: DecodedPart}``。

    ``stems``：该船实际用到的 mfm stem 去重集合（来自 HullMesh/MountMesh.mfm_path）；
    ``loader(path) -> bytes|None``：按 VFS 路径取贴图字节（调用方自带分级/缓存）。
    玻璃（glass）、网格（net）、以及手绘涂装未列出的部件**不产出**（保持原样）。
    """
    dec = decoder or _DECODER
    textures = entry.textures or {}
    out: dict[str, DecodedPart] = {}
    for stem in stems:
        if not stem:
            continue
        category = classify_part_category(stem)
        path = resolve_part_texture(textures, category, bool(entry.tiled))
        if not path:
            continue
        data = loader(path)
        if not data:
            continue
        layer = dec.decode_texture(path, data, colors=entry.colors,
                                   tiled=bool(entry.tiled))
        if layer is None:
            continue
        out[stem] = DecodedPart(category=category, layer=layer)
    return out
