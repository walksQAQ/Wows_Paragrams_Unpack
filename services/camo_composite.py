"""涂装合成：涂装图层 + 船底色层 → 最终贴图（对齐 wows-toolkit ``build_active_camo``）。

三分支（``crates/wows-toolkit-gpui/src/armor_viewer/camo.rs:121-250``）：

==================================  ==========================================
zone-mask 直通（涂装带 α<250）     按 α 合成到底色（α=0 的像素透出底色）
重着色 tile（``tiled && ucs``）     底色高频亮度处（舷号/徽标）透出原色
不透明替换                          直接用涂装 RGB
==================================  ==========================================

UV 变换在这里**烤进结果**（采样时把部件 UV 映射到涂装贴图 UV），所以渲染端不再需要
tiled 采样参数。输出统一 ``α=255``，同时返回一份覆盖度供 INDEXED artMap 使用。
"""

from __future__ import annotations

import numpy as np

from services.camo_service import UvTransform

#: 重着色 tile 的「底色细节」强度：涂装色按底色明暗做 ±25% 调制（结构/舷号以亮暗呈现，
#: 但**永远不会**让原图盖掉涂装色——取绝对差值混合会在结构密集的贴图（航母甲板/舷侧）
#: 上把整船透成深色原图，看起来就是「黑船 + 一块亮斑」）
_DETAIL_STRENGTH = 0.25
#: 调制用的相对亮度分母下限（避免暗部把微小起伏放大成过强的调制）
_DETAIL_MIN_BASE = 0.05
#: 「极亮细节」透出原色的阈值（ratio = 亮度/邻域模糊）：白舷号/徽标 ≈ 3+，普通面板 ≈ 1.1
_PUNCH_LO = 1.8
_PUNCH_HI = 2.8
#: 极亮细节最多透出多少原色（留一点涂装色调，避免结构把涂装整片顶掉）
_PUNCH_MAX = 0.7
#: 合成后的贴图边长上限：船体 albedo 常见 4096²，按原分辨率合成会（1）几十秒/张
#: （2）每张 64MB。涂装贴图本身只有 512²，放大没有收益 ⇒ 统一收进 1024²。
MAX_COMPOSITE_SIZE = 1024
#: 「重着色 tile」分支的上限：它要保留底色的高频细节（舷号/徽标），但合成流程
#: 要跑模糊 + 混合，按 1024² 做一艘船（70 个 mfm）要 4s 以上。512² 已足够看清舷号，
#: 换涂装的开销降到 1s 量级。
RECOLOR_MAX_SIZE = 512


def _box_blur(img: np.ndarray, radius: int) -> np.ndarray:
    """分离式盒式模糊（cumsum 实现，O(N)）。"""
    r = max(0, int(radius))
    if r <= 0:
        return img
    a = np.asarray(img, dtype=np.float32)

    def _blur_axis(x: np.ndarray, axis: int) -> np.ndarray:
        if axis == 0:
            p = np.pad(x, ((r, r), (0, 0)), mode="edge")
            cs = np.cumsum(p, axis=0, dtype=np.float32)
            cs = np.concatenate([np.zeros((1, cs.shape[1]), np.float32), cs], axis=0)
            return (cs[2 * r + 1:] - cs[:-(2 * r + 1)]) * (1.0 / (2 * r + 1))
        p = np.pad(x, ((0, 0), (r, r)), mode="edge")
        cs = np.cumsum(p, axis=1, dtype=np.float32)
        cs = np.concatenate([np.zeros((cs.shape[0], 1), np.float32), cs], axis=1)
        return (cs[:, 2 * r + 1:] - cs[:, :-(2 * r + 1)]) * (1.0 / (2 * r + 1))

    return _blur_axis(_blur_axis(a, 0), 1)


def _smoothstep(lo: float, hi: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - np.float32(lo)) * np.float32(1.0 / max(1e-6, hi - lo)), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def resample(rgba: np.ndarray, height: int, width: int,
             uv: UvTransform | None = None) -> np.ndarray:
    """把涂装贴图重采样到 ``height × width``，并烤进 UV 变换（双线性 + wrap）。

    ``uv`` 是「部件 UV → 涂装 UV」的变换（游戏内 ``uv * scale + offset``）。
    UV 为恒等变换时走 PIL 缩放（比手写双线性快一倍以上，绝大多数涂装都属此类）。
    """
    h, w = rgba.shape[:2]
    scale = uv.scale if uv is not None else (1.0, 1.0)
    offset = uv.offset if uv is not None else (0.0, 0.0)
    if (h, w) == (height, width):
        if abs(scale[0] - 1.0) < 1e-6 and abs(scale[1] - 1.0) < 1e-6 \
                and abs(offset[0]) < 1e-6 and abs(offset[1]) < 1e-6:
            return rgba
    elif abs(scale[0] - 1.0) < 1e-6 and abs(scale[1] - 1.0) < 1e-6 \
            and abs(offset[0]) < 1e-6 and abs(offset[1]) < 1e-6:
        return _resize(rgba, height, width)
    xs = (np.arange(width, dtype=np.float32) + 0.5) / float(width)
    ys = (np.arange(height, dtype=np.float32) + 0.5) / float(height)
    u = np.mod(xs * np.float32(scale[0]) + np.float32(offset[0]), 1.0) * w - 0.5
    v = np.mod(ys * np.float32(scale[1]) + np.float32(offset[1]), 1.0) * h - 0.5
    x = np.mod(u, w)
    y = np.mod(v, h)
    xf = np.floor(x)
    yf = np.floor(y)
    x0 = xf.astype(np.int32) % w
    y0 = yf.astype(np.int32) % h
    x1 = (x0 + 1) % w
    y1 = (y0 + 1) % h
    fx = (x - xf)[None, :, None]
    fy = (y - yf)[:, None, None]
    img = rgba.astype(np.float32)
    top = img[y0][:, x0] * (1.0 - fx) + img[y0][:, x1] * fx
    bot = img[y1][:, x0] * (1.0 - fx) + img[y1][:, x1] * fx
    out = top * (1.0 - fy) + bot * fy
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)


def _resize(rgba: np.ndarray, height: int, width: int) -> np.ndarray:
    """缩放（双线性）；已同尺寸时原样返回。"""
    if rgba.shape[0] == height and rgba.shape[1] == width:
        return rgba
    from PIL import Image
    img = Image.fromarray(np.ascontiguousarray(rgba))
    return np.asarray(img.resize((width, height), Image.BILINEAR), dtype=np.uint8)


def compose(camo_rgba: np.ndarray, stock_rgba: np.ndarray | None = None, *,
            uv: UvTransform | None = None, tiled: bool = False,
            use_color_scheme: bool = False,
            max_size: int = MAX_COMPOSITE_SIZE) -> tuple[np.ndarray, np.ndarray]:
    """涂装 + 底色 → ``(rgb(H,W,3) uint8, coverage(H,W) uint8)``。

    ``stock_rgba``：该部件原有的底色图层（PBS 用 diffuseMap；INDEXED 用 artMap）。
    为 None / 用不到时直接输出涂装本身（覆盖度 = 涂装 α），**不放大到船体贴图尺寸**：

    - 不透明替换（涂装 α 全 255 且非「重着色 tile」）根本用不到底色 ⇒ 保持涂装原尺寸；
    - 其余分支需要底色，目标尺寸 = 底色尺寸裁到 ``max_size`` 内（且不小于涂装尺寸）。

    三个分支（α 由涂装自己决定，输出统一 sRGB）：
    ① 涂装带透明像素 → 按 α 与底色混合（α=0 处透出底色）；
    ② ``tiled && use_color_scheme`` → 涂装色按底色明暗做 ±25% 调制（保留结构，不丢涂装色）；
    ③ 其余 → 涂装原色。
    """
    if camo_rgba is None or camo_rgba.ndim != 3 or camo_rgba.shape[2] < 4:
        raise ValueError("camo_rgba must be HxWx4 uint8")
    camo_h, camo_w = camo_rgba.shape[:2]
    need_stock = stock_rgba is not None and (
        bool((camo_rgba[..., 3] < 250).any()) or (tiled and use_color_scheme))
    if not need_stock:
        height, width = min(camo_h, max_size), min(camo_w, max_size)
    else:
        height = min(int(stock_rgba.shape[0]), int(max_size))
        width = min(int(stock_rgba.shape[1]), int(max_size))
    camo = resample(camo_rgba, height, width, uv)
    coverage = np.ascontiguousarray(camo[..., 3])
    camo_rgb = camo[..., :3].astype(np.float32)

    if not need_stock:
        return np.clip(camo_rgb + 0.5, 0, 255).astype(np.uint8), coverage

    stock_rgba = _resize(stock_rgba, height, width)
    stock_rgb = stock_rgba[..., :3].astype(np.float32)
    alpha = camo[..., 3].astype(np.float32) / 255.0
    # ① zone-mask 直通：α=0 的像素透出底色（非 tile 涂装的黑区）
    if bool((camo[..., 3] < 250).any()):
        rgb = camo_rgb * alpha[..., None] + stock_rgb * (1.0 - alpha[..., None])
    # ② 重着色 tile：涂装色按底色明暗做有界调制（甲板/舷侧结构以亮暗呈现），
    #    只有「比邻域亮很多」的极亮细节（白舷号/徽标）才按比例透出原色。
    else:
        lum = (0.2126 * stock_rgb[..., 0] + 0.7152 * stock_rgb[..., 1]
               + 0.0722 * stock_rgb[..., 2]) / 255.0
        radius = max(1, min(height, width) // 64)
        low = _box_blur(lum, radius)
        ratio = lum / np.maximum(low, _DETAIL_MIN_BASE)
        k = np.clip(ratio, 1.0 - _DETAIL_STRENGTH, 1.0 + _DETAIL_STRENGTH)
        rgb = camo_rgb * k[..., None]
        punch = _smoothstep(_PUNCH_LO, _PUNCH_HI, ratio) * _PUNCH_MAX
        if float(punch.max()) > 0.0:
            w = punch[..., None]
            rgb = rgb * (1.0 - w) + stock_rgb * w
    return np.clip(rgb + 0.5, 0, 255).astype(np.uint8), coverage


def rgba_to_dds_bgra(rgba: np.ndarray) -> bytes:
    """RGBA (H,W,4) uint8 → 未压缩 DDS（BGRA 像素；供 `_upload_texture` 未压缩分支上传）。"""
    import struct

    rgba = np.ascontiguousarray(np.asarray(rgba, dtype=np.uint8))
    h, w, _ = rgba.shape
    bgra = rgba[:, :, [2, 1, 0, 3]].copy()
    hdr = bytearray(128)
    hdr[0:4] = b"DDS "
    struct.pack_into("<I", hdr, 4, 124)        # dwSize
    struct.pack_into("<I", hdr, 8, 0x1007)     # flags: caps|height|width|pixelformat
    struct.pack_into("<I", hdr, 12, h)         # height
    struct.pack_into("<I", hdr, 16, w)         # width
    struct.pack_into("<I", hdr, 20, w * 4)     # pitch
    struct.pack_into("<I", hdr, 24, 0)         # depth
    struct.pack_into("<I", hdr, 28, 1)         # mip count
    struct.pack_into("<I", hdr, 76, 32)        # pixel format size
    struct.pack_into("<I", hdr, 80, 0x41)      # DDPF_RGB | DDPF_ALPHAPIXELS
    struct.pack_into("<I", hdr, 84, 0)         # fourcc = 0（未压缩）
    struct.pack_into("<I", hdr, 88, 32)        # RGB bit count
    struct.pack_into("<I", hdr, 92, 0x00ff0000)
    struct.pack_into("<I", hdr, 96, 0x0000ff00)
    struct.pack_into("<I", hdr, 100, 0x000000ff)
    struct.pack_into("<I", hdr, 104, 0xff000000)
    struct.pack_into("<I", hdr, 108, 0x1000)   # DDSCAPS_TEXTURE
    return bytes(hdr) + np.ascontiguousarray(bgra).tobytes()


def to_rgba_dds(rgb: np.ndarray, alpha: np.ndarray | None = None) -> bytes:
    """RGB(+α) → 未压缩 DDS。"""
    rgb = np.asarray(rgb, dtype=np.uint8)
    h, w = rgb.shape[:2]
    rgba = np.empty((h, w, 4), np.uint8)
    rgba[..., :3] = rgb
    rgba[..., 3] = 255 if alpha is None else np.asarray(alpha, dtype=np.uint8)
    return rgba_to_dds_bgra(rgba)
