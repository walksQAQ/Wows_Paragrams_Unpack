"""
geometry_service.py —— 舰船 3D 几何与装甲提取服务。

职责：
  1. 发现舰船（GameParams 键、model 路径、装甲厚度字典、显示名）——DB-first：
     优先主库 ship_models/entity_snapshots 表；data/split JSON 仅作旧库回退
  2. 用 data_extractor.GameExtractor 从游戏客户端读取该舰所有 .geometry 部件文件
  3. 解析并合并为可直接上传 GPU 的 HullMesh / ArmorMesh / 碰撞模型

内存约定：逐文件读取→解析→合并，随即释放原始 bytes；大船（数十万顶点）
总占用控制在合理范围（遵守 2GB 红线）。后台线程中调用，通过 progress_cb 汇报。
"""

from __future__ import annotations

import re
import struct
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.application import app as app_ctx
from app.signals import bus
from models.geometry_parser import parse_geometry, ArmorModel, GeometryError
from models.collision_materials import collision_material_name, thickness_to_color
from services.fx_mapping import tech_family as fx_tech_family
from utils.threading_utils import TaskCancelled


@dataclass
class ShipInfo:
    """发现到的舰船（用于舰船列表下拉框）。"""
    game_key: str          # GameParams 键，如 "PFSB510_Bourgogne"
    display_name: str      # 本地化名称，如 "勃艮第"
    model_folder: str      # 几何文件夹名，如 "FSB025_Bourgogne_1945"
    model_path: str        # 完整 model VFS 路径
    nation: str = ""
    ship_type: str = ""    # 舰种（shiptype），如 "Battleship"
    tier: int = 0          # 等级 1..11
    group: str = ""        # 船型分组 group_status_key（可研发/加值/特种）
    has_geometry: bool = False


#: 模型部件归属（component / 归属分类，用于挂载与装甲按归属筛选显示）
COMPONENT_HULL = "船体"
COMPONENT_MAIN = "主炮塔"
COMPONENT_SECONDARY = "副炮塔"
COMPONENT_TORPEDOES = "鱼雷发射管"
COMPONENT_DEPTH_CHARGE = "深弹发射器"
COMPONENT_AA = "防空"
COMPONENT_DIRECTOR = "指挥仪"
COMPONENT_FINDER = "测距仪"
COMPONENT_RADAR = "雷达"
COMPONENT_DECK = "甲板设备"
COMPONENT_AIRCRAFT = "舰载机"
COMPONENT_OTHER = "其他"

#: 舰载机机型 → 显示名（与详情面板机种标签一致）
AIRCRAFT_TYPE_LABEL = {
    "Fighter": "攻击机", "DiveBomber": "轰炸机",
    "TorpedoBomber": "鱼雷机", "SkipBomber": "弹跳轰炸机",
    "MineBomber": "水雷轰炸机",
}

#: 飞机骨架上的**弹药挂点**前缀（按弹药种类）：模型挂在这些节点上
_AIR_AMMO_BONE_PREFIX = {
    "Rocket": "HP_Air_rocket_",
    "Bomb": "HP_Air_bomb_",
    "Torpedo": "HP_Air_torpedo_",
}

#: 飞行甲板停机位节点名（航母 / 混合型战舰骨架里按编号一路排开）
_DECK_MOUNT_RE = re.compile(r"^HP_Deck_(\d+)$")

#: `flightControl.squadrons` 里的机队名 → `ship_module_aircraft.plane_type`
#: （客户端 `AirplaneConstants.PLANETYPE_2_PARAMSNAME` 的对应关系：
#:   Bomber 是**鱼雷机**、Dive 是**轰炸机**）
_SQUADRON_TO_PLANE_TYPE = {
    "Fighter": "Fighter",
    "Bomber": "TorpedoBomber",
    "Dive": "DiveBomber",
    "Skip": "SkipBomber",
    "Mine": "MineBomber",
    "Auxiliary": "Auxiliary",
}

#: `arrangeSquadronsOnDeck` 里排在**前面**的机队（子类型为 NONE 的那批，如辅助机）
_DECK_FIRST_PLANE_TYPES = frozenset({"Auxiliary"})


def _deck_weight(plane: dict) -> int:
    """该机型占甲板时的「目标架数」：`arrangeSize`（-1 时用 `attackerSize`）。

    对应客户端 `arrangeSquadronsOnDeck` 里
    ``sq.attackerSize if sq.arrangeSize == -1 else sq.arrangeSize``。
    """
    arr = plane.get("arrange_size")
    try:
        arr = int(arr)
    except (TypeError, ValueError):
        arr = -1
    if arr != -1 and arr > 0:
        return arr
    try:
        att = int(plane.get("attacker_size") or 0)
    except (TypeError, ValueError):
        att = 0
    return max(att, 1)


def _natural_key(name: str) -> tuple:
    """自然排序键：`HP_Air_bomb_2` 排在 `HP_Air_bomb_10` 前面。"""
    return tuple(int(p) if p.isdigit() else p
                 for p in re.split(r"(\d+)", str(name)))

#: 游戏内装甲查看器隐藏的「通用 Hull 材质」集合（wows-toolkit hidden 语义）：
#: 原本借鉴 wows-toolkit 把 Hull 区通用材质（Trans/Deck/Belt 等）标记为隐藏，
#: 但这些板有真实厚度数据，在我们的查看器中应默认显示。清空该集合即可。
HIDDEN_GENERIC_MATERIALS: set[str] = set()


def _is_magenta_placeholder(dds_bytes: bytes, sample: int = 256) -> bool:
    """检测贴图是否为「洋红占位纹理」（缺失贴图常用纯色洋红，BC7 全 mode0）。

    只抽前若干 BC7 块解码颜色端点求平均色；平均 RGB 偏洋红(R>180,G<110,B>90)
    即视为占位。非 BC7 / 解析失败返回 False（不误判正常 camo）。
    实例图集(CIA000_instances_atlas_art)实测全 mode0 纯洋红 (238,51,127)。
    """
    try:
        from models.dds_reader import parse_dds
        dds = parse_dds(dds_bytes)
        if dds.bc_kind != 8 or not dds.mips:
            return False
        mip0 = dds.mips[0]
        w, h = dds.width, dds.height
        nblocks = (w // 4) * (h // 4)
        if nblocks == 0:
            return False

        def _unpack(b: bytes, off: int, n: int) -> int:
            v = 0
            for i in range(n):
                bit = (off + i) // 8
                biti = (off + i) % 8
                if bit < len(b):
                    v |= ((b[bit] >> biti) & 1) << i
            return v

        def _ep(b: bytes, offs) -> list:
            """按 (off, bits) 解码 3 通道端点色，返回 0~255 值。"""
            out = []
            for off, bits in offs:
                v = _unpack(b, off, bits)
                out.append(v / ((1 << bits) - 1) * 255.0)
            return out

        total = [0.0, 0.0, 0.0]
        cnt = 0
        stride = max(1, nblocks // sample)
        for bi in range(0, nblocks, stride):
            if cnt >= sample:
                break
            blk = mip0[bi * 16: bi * 16 + 16]
            if len(blk) < 16:
                break
            m = 0
            for k in range(8):
                if (blk[0] >> (7 - k)) & 1:
                    m += 1
                else:
                    break
            if m == 0:
                p0 = _ep(blk, [(7, 4), (11, 4), (15, 4)])
                p1 = _ep(blk, [(22, 4), (26, 4), (30, 4)])
            elif m == 1:
                p0 = _ep(blk, [(8, 6), (14, 6), (20, 6)])
                p1 = _ep(blk, [(50, 6), (56, 6), (62, 6)])
            elif m == 2:
                p0 = _ep(blk, [(8, 5), (17, 5), (26, 5)])
                p1 = _ep(blk, [(56, 5), (65, 5), (74, 5)])
            elif m == 3:
                p0 = _ep(blk, [(8, 7), (15, 7), (22, 7)])
                p1 = _ep(blk, [(50, 7), (57, 7), (64, 7)])
            elif m == 4:
                p0 = _ep(blk, [(8, 5), (19, 5), (30, 5)])
                p1 = _ep(blk, [(49, 5), (60, 5), (71, 5)])
            elif m == 5:
                p0 = _ep(blk, [(8, 7), (15, 7), (22, 7)])
                p1 = _ep(blk, [(49, 7), (56, 7), (63, 7)])
            elif m == 6:
                p0 = _ep(blk, [(8, 7), (15, 7), (22, 7)])
                p1 = _ep(blk, [(43, 7), (50, 7), (57, 7)])
            elif m == 7:
                p0 = _ep(blk, [(8, 5), (17, 5), (26, 5)])
                p1 = _ep(blk, [(56, 5), (65, 5), (74, 5)])
            else:
                continue
            total[0] += (p0[0] + p1[0]) * 0.5
            total[1] += (p0[1] + p1[1]) * 0.5
            total[2] += (p0[2] + p1[2]) * 0.5
            cnt += 1
        if cnt == 0:
            return False
        r, g, b = total[0] / cnt, total[1] / cnt, total[2] / cnt
        return r > 180.0 and g < 110.0 and b > 90.0
    except Exception:
        return False

#: GameParams 组件键 → 归属分类（按 base 组件名匹配任意前缀变体）
#: 键格式 {PREFIX}_{BASE}，如 AB1_Artillery / B_AirDefense / A1_Torpedoes
_COMPONENT_BY_BASE = {
    "Artillery": COMPONENT_MAIN,            # 主炮塔（A1_/AB1_/B_/C_/X_... 前缀）
    "ATBA": COMPONENT_SECONDARY,            # 副炮（A_/B_...）
    "SecondaryArtillery": COMPONENT_MAIN,
    "AirDefense": COMPONENT_AA,             # 防空（A_/B_...）
    "AirSupport": COMPONENT_OTHER,
    "Directors": COMPONENT_DIRECTOR,        # 指挥仪（A_/AB_...）
    "Finders": COMPONENT_FINDER,            # 测距仪（A_/AB_...）
    "Radars": COMPONENT_RADAR,              # 雷达（A_/AB_...）
    "AirArmament": COMPONENT_OTHER,         # 弹射器（HP_JC_*）
    "Torpedoes": COMPONENT_TORPEDOES,        # 鱼雷发射管（HP_*GT_*）
    "DepthChargeGuns": COMPONENT_DEPTH_CHARGE,  # 深水炸弹炮塔（HP_*GB_*）
}


def _component_base(comp_key: str) -> str:
    """组件键的 base 组件名：`AB1_Artillery` → `Artillery`。"""
    if not comp_key:
        return ""
    return comp_key.split("_", 1)[1] if "_" in comp_key else comp_key


def component_for_key(comp_key: str) -> str:
    """GameParams 组件键 → 归属分类（未知键归"其他"）。

    键格式 {PREFIX}_{BASE}，BASE 匹配任意前缀变体（A1_/AB_/B_/C_/X_...），
    避免固定键列表遗漏合法变体（如 PGSB207 的 AB1_Artillery、AB_Directors、
    B_AirDefense、A1_Torpedoes 等）。
    """
    return _COMPONENT_BY_BASE.get(_component_base(comp_key), COMPONENT_OTHER)


def is_known_component_key(comp_key: str) -> bool:
    """组件键是否已被识别（按 base 组件名匹配任意前缀变体）。"""
    return _component_base(comp_key) in _COMPONENT_BY_BASE


def iter_component_groups(data: dict):
    """遍历快照中所有组件分组，产出 (component_key, category, group_dict)。

    不依赖固定键列表：按 base 组件名匹配任意前缀变体，其余归「其他」。
    或归「其他」。调用方据此加载挂载引用/装甲厚度，并可选告警未知组件。
    """
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        yield key, component_for_key(key), value


# ── MP 甲板设备节点 → misc 模型映射（纯命名约定，数据驱动校验 99.99% 命中）──
# MP_{baseID}_{desc}_{instance}[_INDEX_N] → 去 MP_ 前缀 → 首个「字母+数字」token
# 即 baseID；国家目录由 baseID 首字母决定；模型目录 = baseID（几何在
# content/gameplay/{nation}/misc/{baseID}/{baseID}.geometry，与 HP 挂载同一
# 目录索引/渲染集/贴图管线加载）。
_MP_NATION_BY_LETTER = {
    "A": "usa", "B": "uk", "C": "common", "F": "france", "G": "germany",
    "H": "netherlands", "I": "italy", "J": "japan", "R": "russia",
    "S": "spain", "U": "commonwealth", "V": "panamerica", "W": "europe",
    "X": "events", "Z": "panasia",
}
_MP_BASE_RE = re.compile(r"^([A-Z][A-Z0-9]*?\d+)")


def mp_base_id(mp_name: str) -> str:
    """MP 节点名 → baseID（模型目录名）；无法解析返回空串。

    例：MP_AM003_Fairlead_1 / MP_AM003_Fairlead_1_INDEX_2 → "AM003"
    """
    body = mp_name[3:] if mp_name.startswith("MP_") else mp_name
    m = _MP_BASE_RE.match(body)
    return m.group(1) if m else ""


def mp_nation(base_id: str) -> str:
    """baseID 首字母 → 国家目录名；未知返回空串。"""
    return _MP_NATION_BY_LETTER.get(base_id[:1], "") if base_id else ""


def _variant_rank(variant) -> int:
    """舰载机模块型号序号（"2" → 2）；无法解析返回 0（视为 stock）。"""
    try:
        return int(str(variant).strip())
    except (TypeError, ValueError):
        return 0


@dataclass
class HullMesh:
    """一个舰体部件网格（顶点/法线/UV/索引，已合并该部件全部 primitive）。

    若按材质拆分（不同模型使用不同贴图），material/texture_dds 记录该分片的
    材质与独立贴图；否则 material=None，使用舰体默认贴图。
    """
    name: str
    positions: np.ndarray          # (N,3) f32
    normals: np.ndarray            # (N,3) f32
    indices: np.ndarray            # (M,) u32
    vertex_count: int = 0
    uvs: np.ndarray | None = None  # (N,2) f32（贴图用）
    #: 第二套 UV（格式含 uv2 时）
    uv2: np.ndarray | None = None
    #: 切线/副切线（格式含 tb 时）
    tangents: np.ndarray | None = None
    binormals: np.ndarray | None = None
    #: 单独 t 属性的原始 4 字节（语义未知，原样保留）
    t4: np.ndarray | None = None
    #: ``r`` 属性原始 4 字节（(N,4) uint8，不做语义解释）
    extra: np.ndarray | None = None
    material: str | None = None    # 材质名（如 TL2_SHIPMAT_PBS_DeckHouse）
    texture_dds: bytes | None = None   # 该材质独立贴图（.mfm diffuseMap 或 INDEXED albedoArray）
    texture_path: str = ""
    #: 是否声明了颜色贴图（mfm 有 diffuseMap / indexed 有 albedoArray）。False=无色：
    #: 按透明/不参与颜色计算处理（如仅 normalMap 的贴花层），避免误渲成白色/串错贴图。
    has_color: bool = True
    tech_family: str = "pbs"           # shader 技术族：pbs(0x0005)/indexed(0x0009)/other
    material_textures: dict = field(default_factory=dict)  # {贴图键: (vfs_path, bytes)}
    indexed_params: dict | None = None  # INDEXED 分块参数 {arrays, grid, offset}
    #: emissive 自发光强度（mfm emissivePower 属性；None=默认 1.0）
    emissive_power: float | None = None
    opaque: bool = True                 # 半透明材质（玻璃等）用 alpha 混合
    is_wire: bool = False               # wire 线框辅助网格：用 GL_LINES 渲染（非实体面）
    #: crack/damage 损伤网格（查看器不显示，导出保留用）
    is_crack: bool = False
    #: bind pose 蒙皮已实际施加到顶点（Root_BlendBone 已烘焙进几何）；
    #: 挂载矩阵不得再乘 rb，否则双重镜像 → 朝向翻转（PASB111 副炮 AGS542 实证）
    skinned_applied: bool = False
    #: 蒙皮权重（GLB 导出 glTF skin 用；非蒙皮网格为 None）
    bone_indices: np.ndarray | None = None   # (N,4) uint8（调色板 slot × 3）
    bone_weights: np.ndarray | None = None   # (N,4) float32
    #: 蒙皮调色板骨骼名与 bind 世界矩阵（游戏空间），导出时转 glTF 空间
    skin_bones: list = field(default_factory=list)
    skin_bind: list = field(default_factory=list)
    #: 构成该网格的形状名（*.vertices 去后缀，如 BIA454_Bollard_bigShape）与
    #: 对应绑定的骨骼节点名（如 BIA454_Bollard_big_6）；调试模式 3 标签用。
    shape_names: list = field(default_factory=list)
    node_names: list = field(default_factory=list)
    #: 逐节点实例矩阵（渲染空间 4x4 行主序）；非空时该网格是一份原始几何，
    #: 渲染时按其每个矩阵各画一次（左右舷/多处实例，如切锯机 _0/_1）。
    instance_matrices: list = field(default_factory=list)
    #: 按 shape 切片的区间：[(shape_name, node_name, v_start, v_count, i_start,
    #: i_count), ...]，与 `_merge_hull` 的合并顺序一致。GLB 导出据此把合并网格
    #: 重新拆成 .visual 的每个 renderSet（一个 Shape 一个网格对象）。
    shape_spans: list = field(default_factory=list)
    #: 顶点格式串（原样，如 ``set3/xyznuvtpcencd``；多格式合并时用 " / " 连接）
    format_name: str = ""
    #: 该网格材质 ``.mfm`` 的完整 VFS 路径（涂装按 mfm stem 分类/索引）
    mfm_path: str = ""

    @property
    def mfm_stem(self) -> str:
        """材质名（``.mfm`` 去目录与扩展名）；无 mfm 时为空串。"""
        p = self.mfm_path or ""
        if not p:
            return ""
        name = p.rsplit("/", 1)[-1]
        return name[:-4] if name.lower().endswith(".mfm") else name


@dataclass
class MountMesh:
    """一个挂载实例（炮塔/副炮/防空/指挥仪等）。

    - 几何为该部件模型目录（本地坐标），经 model_matrix 变换到舰船空间
    - 每个部件使用自己的独立贴图（`{stem}_a.dd0` 等命名约定）
    - component 为归属分类（主炮塔/副炮/防空/...），支持按归属筛选显示
    """
    name: str                      # HP_JGM_1
    component: str                 # 归属分类
    positions: np.ndarray          # (N,3) f32 本地坐标
    normals: np.ndarray            # (N,3) f32
    indices: np.ndarray            # (M,) u32
    uvs: np.ndarray | None = None  # (N,2) f32
    #: 第二套 UV / 切线 / 副切线 / 未知 t4 / r 属性（与 HullMesh 同义）
    uv2: np.ndarray | None = None
    tangents: np.ndarray | None = None
    binormals: np.ndarray | None = None
    t4: np.ndarray | None = None
    extra: np.ndarray | None = None
    model_matrix: np.ndarray | None = None  # (4,4) f32 行主序（渲染空间）
    texture_dds: bytes | None = None
    texture_path: str = ""
    model_folder: str = ""         # 来源模型目录
    vertex_count: int = 0
    is_wire: bool = False          # wire 线框辅助网格：GL_LINES 渲染
    #: 是否声明了颜色贴图（mfm 有 diffuseMap / indexed 有 albedoArray）。False=无色：
    #: 按透明/不参与颜色计算处理（如仅 normalMap 的贴花层）。
    has_color: bool = True
    tech_family: str = "pbs"      # shader 技术族：pbs/indexed/other/grid
    #: 材质贴图集 {贴图键: (vfs_path, bytes)}（INDEXED：albedoArray/materialIdMap/artMap）
    material_textures: dict = field(default_factory=dict)
    #: INDEXED 分块参数 {arrays, grid, offset}（炮塔等分块涂装）
    indexed_params: dict | None = None
    #: emissive 自发光强度（mfm emissivePower 属性；None=默认 1.0）
    emissive_power: float | None = None
    #: crack/damage 损伤网格（查看器不显示，导出保留用）
    is_crack: bool = False
    #: 蒙皮权重（GLB 导出 glTF skin 用；非蒙皮为 None）
    bone_indices: np.ndarray | None = None
    bone_weights: np.ndarray | None = None
    skin_bones: list = field(default_factory=list)
    skin_bind: list = field(default_factory=list)
    #: 构成该网格的形状名与绑定的骨骼节点名（调试模式 3 标签用）。
    shape_names: list = field(default_factory=list)
    node_names: list = field(default_factory=list)
    #: 逐节点实例矩阵（渲染空间 4x4 行主序）；非空时该网格是一份原始几何，
    #: 渲染时按其每个矩阵各画一次（挂载模型内的多处实例）。
    instance_matrices: list = field(default_factory=list)
    #: 与 instance_matrices 对应的节点名（HP_/MP_ 挂点名）；GLB 导出用它命名
    #: 每个实例的空物体，缺省时回退到网格名。
    instance_labels: list = field(default_factory=list)
    #: 部件树分组路径（"/" 分隔，可多级）；空 = 用 component 作单级分组。
    #: 舰载机用它做成「舰载机/机型/弹药」的层级。
    part_group: str = ""
    #: 按 shape 切片的区间（同 HullMesh.shape_spans）。
    shape_spans: list = field(default_factory=list)
    #: 顶点格式串（原样，如 ``set3/xyznuvtpcencd``；多格式合并时用 " / " 连接）
    format_name: str = ""
    #: 该网格材质 ``.mfm`` 的完整 VFS 路径（涂装按 mfm stem 分类/索引）
    mfm_path: str = ""

    @property
    def mfm_stem(self) -> str:
        """材质名（``.mfm`` 去目录与扩展名）；无 mfm 时为空串。"""
        p = self.mfm_path or ""
        if not p:
            return ""
        name = p.rsplit("/", 1)[-1]
        return name[:-4] if name.lower().endswith(".mfm") else name

    def bounds_in_world(self) -> tuple[np.ndarray, np.ndarray]:
        """本地包围盒经 model_matrix 变换后的世界包围盒。"""
        pts = np.empty((8, 3), dtype=np.float32)
        if self.model_matrix is not None:
            mn = self.positions.min(axis=0)
            mx = self.positions.max(axis=0)
            corners = np.array([
                [mn[0], mn[1], mn[2]], [mx[0], mn[1], mn[2]],
                [mn[0], mx[1], mn[2]], [mx[0], mx[1], mn[2]],
                [mn[0], mn[1], mx[2]], [mx[0], mn[1], mx[2]],
                [mn[0], mx[1], mx[2]], [mx[0], mx[1], mx[2]],
            ], dtype=np.float32)
            hom = np.hstack([corners, np.ones((8, 1), dtype=np.float32)])
            w = hom @ self.model_matrix.T
            return w[:, :3].min(axis=0), w[:, :3].max(axis=0)
        return self.positions.min(axis=0), self.positions.max(axis=0)


@dataclass
class ArmorTriangleInfo:
    material_id: int
    material_name: str
    layer_index: int
    thickness_mm: float
    color: tuple[float, float, float, float]
    zone: str
    #: 该材质所有非零层厚度（Dual 多层材质，升序；tooltip 展示堆叠）
    layers: list[float] = field(default_factory=list)
    #: 游戏内装甲查看器隐藏的板（Hull 区通用材质 Trans/Deck/Belt 等）
    hidden: bool = False
    #: 板块键 (zone, material_name, thickness_tenths)；高亮/显隐/描边判别
    plate_key: tuple = ()


@dataclass
class ArmorMesh:
    name: str
    positions: np.ndarray          # (N,3) f32（N = 三角形数×3）
    normals: np.ndarray            # (N,3) f32
    colors: np.ndarray             # (N,4) f32（每个三角形三顶点同色）
    indices: np.ndarray            # (M,) u32
    triangles: list[ArmorTriangleInfo] = field(default_factory=list)
    #: 归属分类（船体/主炮塔/副炮/防空/...），用于按归属筛选显示
    component: str = COMPONENT_HULL
    #: 舰船空间变换（挂载装甲需经挂点矩阵定位；舰体装甲为 None）
    model_matrix: np.ndarray | None = None

    def bounds_in_world(self) -> tuple[np.ndarray, np.ndarray]:
        """装甲本地包围盒经 model_matrix 变换后的世界包围盒（舰体装甲恒等）。"""
        pts = self.positions
        if self.model_matrix is not None and pts.size:
            corners = np.array([
                [pts[:, 0].min(), pts[:, 1].min(), pts[:, 2].min()],
                [pts[:, 0].max(), pts[:, 1].min(), pts[:, 2].min()],
                [pts[:, 0].min(), pts[:, 1].max(), pts[:, 2].min()],
                [pts[:, 0].max(), pts[:, 1].max(), pts[:, 2].min()],
                [pts[:, 0].min(), pts[:, 1].min(), pts[:, 2].max()],
                [pts[:, 0].max(), pts[:, 1].min(), pts[:, 2].max()],
                [pts[:, 0].min(), pts[:, 1].max(), pts[:, 2].max()],
                [pts[:, 0].max(), pts[:, 1].max(), pts[:, 2].max()],
            ], dtype=np.float32)
            hom = np.hstack([corners, np.ones((8, 1), dtype=np.float32)])
            w = hom @ self.model_matrix.T
            return w[:, :3].min(axis=0), w[:, :3].max(axis=0)
        if pts.size:
            return pts.min(axis=0), pts.max(axis=0)
        return np.zeros(3, dtype=np.float32), np.zeros(3, dtype=np.float32)


@dataclass
class CollisionModelData:
    name: str
    size_in_bytes: int
    data: bytes = b""


@dataclass
class CamoTextureOverride:
    """一个 mfm stem 的涂装覆盖结果：已合成好的贴图（未压缩 DDS 字节）。

    INDEXED 网格用它替换 ``material_textures["artMap"]``（并置 artStrength=1）；
    PBS 网格用它替换 ``diffuseMap`` / ``texture_dds``。
    """

    dds: bytes
    path: str = ""
    width: int = 0
    height: int = 0


@dataclass
class ShipGeometry:
    game_key: str
    display_name: str
    model_folder: str
    hull_meshes: list[HullMesh] = field(default_factory=list)
    mounts: list[MountMesh] = field(default_factory=list)
    armor_meshes: list[ArmorMesh] = field(default_factory=list)
    collision_models: list[CollisionModelData] = field(default_factory=list)
    bounds_min: np.ndarray | None = None
    bounds_max: np.ndarray | None = None
    stats: dict = field(default_factory=dict)
    #: 舰体漫反射贴图（.dds 原始字节）与 VFS 路径（可能为 None，未找到贴图）
    texture_dds: bytes | None = None
    texture_path: str = ""
    #: 涂装覆盖表缓存 {涂装键: {mfm stem: CamoLayer}}（本几何的原始贴图不变 → 跨切换复用）
    camo_cache: dict = field(default_factory=dict)

    @property
    def bounds_center(self) -> np.ndarray:
        if self.bounds_min is None or self.bounds_max is None:
            return np.zeros(3, dtype=np.float32)
        return (self.bounds_min + self.bounds_max) * 0.5

    @property
    def bounds_size(self) -> np.ndarray:
        if self.bounds_min is None or self.bounds_max is None:
            return np.ones(3, dtype=np.float32)
        return np.maximum(self.bounds_max - self.bounds_min, 1e-6)


# ────────────────────────────────────────────────────────────────────────────
# 舰船发现
# ────────────────────────────────────────────────────────────────────────────

class GeometryService:
    """舰船几何服务（单例用法：GeometryService.instance）。"""

    _instance: "GeometryService | None" = None
    _lock = threading.Lock()

    def __init__(self):
        self._ships: list[ShipInfo] | None = None
        self._ships_error: str | None = None
        self._extractor = None  # 懒创建
        # assets.bin 骨架/材质服务（懒加载，跨船复用）
        self._assets_svc = None
        self._assets_tried = False
        # AC11: AssetsCacheService 单实例（替代 9 处每次 new → 新 sqlite 连接）
        self._assets_cache = None
        self._assets_cache_wows_type = None  # 创建时服务器，切服后重建（分库隔离）
        self._mfm_index_cache: dict | None = None  # mfm 名(去 .mfm) -> 完整路径
        self._mfm_diffuse_cache: dict = {}       # stem -> 贴图基础名（.mfm 识别结果）
        #: 几何目录索引 {文件夹名: [VfsEntry]}，一次构建跨船复用（避免重复全树扫描）
        self._geom_folder_index: dict | None = None
        #: 挂载模型加载缓存 {文件夹名: 结果 or None}，跨船复用（多船共享同一炮塔/副炮模型）
        self._mount_model_cache: dict = {}
        #: 舰载机型号查询缓存 {(ship_id, elite): [机型...]}（DB 数据，跨次复用）
        self._aircraft_cache: dict = {}
        #: 飞机机型 → 几何模型目录名（"": 未随包），跨船复用
        self._plane_folder_cache: dict = {}
        #: 机型弹药挂载元数据 {(server, plane_id, folder): [{label, folder, bones}]}
        self._armament_cache: dict = {}
        #: 舰船甲板配置 {(ship_id): (squadrons, deckPlaceCount)}
        self._deck_config_cache: dict = {}
        #: 舰体骨架挂点变换缓存 {model_stem: {hp: matrix}}
        self._stem_mount_cache: dict = {}
        #: 骨架骨骼世界矩阵缓存 {stem: {bone_name: (4,4)}}（蒙皮 bind pose 用，跨船复用）
        self._skeleton_bones_cache: dict = {}
        #: 分段渲染集缓存 {geometry_path: [{shape, material, mfm}]}
        self._visual_rs_cache: dict = {}
        #: visual blob 一次性索引 {geometry_path: [record_index]}（避免每分段全量扫描）
        self._visual_geom_index: dict | None = None
        self._assets_self_id_index = None
        #: 材质贴图缓存 {mfm_path: (texture_path, texture_bytes)}，跨船复用
        self._material_texture_cache: dict = {}
        #: 贴图字节缓存 {base路径: bytes}（同次加载内共享图集只解压一次；
        #: INDEXED 的 albedoArray/normalArray/MGArray 是 20MB+ 共享图集，
        #: 每 mfm 现场解压 30s/个 → 多个 mfm 复用同一图集时严重卡死）
        self._texture_bytes_cache: dict = {}
        #: 材质完整信息缓存 {mfm_path: dict}（技术族 + 贴图集 + INDEXED 分块参数）
        self._material_full_cache: dict = {}
        #: 涂装底色图层缓存 {(贴图路径, w, h): RGBA}（船体 albedo 4096² 解一次 0.3s，
        #: 换涂装时重复解码占大头 ⇒ 按路径缓存「已裁到 MAX_COMPOSITE_SIZE」的版本）
        self._camo_stock_cache: dict = {}
        #: 全局渲染集索引 {murmur3(shape.vertices): {shape, material, mfm, damage}}
        #: 整合模型的高模 shape 渲染集可能在别的分段记录里，需全局扫描一次
        self._global_rs_index: dict | None = None
        #: 字符串表 {hash: name} dict（加速渲染集扫描，避免逐次哈希查表）
        self._strings_dict_cache: dict | None = None
        #: shape 名哈希表（**只从 assets_data.db 读取**）{hash: name} + 已尝试标记
        self._shape_names_cache: dict | None = None
        self._shape_names_tried = False
        #: assets_data.db 材质贴图映射缓存 {mfm_path: diffuse_base}（数据库优先，一次加载）
        self._mfm_textures_db: dict | None = None
        #: 舰船实体 JSON 快照缓存 {game_key: dict}（DB-first：只读主库 entity_snapshots）
        self._ship_snapshot_cache: dict = {}
        #: 实时骨架读取（assets.bin，独立模型查看器用）：stem → 骨架文件路径索引
        self._live_skel_index: dict | None = None
        #: 实时骨架缓存 {stem: {bone_name: (4,4)}}（assets.bin bind pose 世界矩阵）
        self._live_skel_cache: dict = {}
        #: 实时材质缓存 {mfm_path: bundle}（独立模型查看器用，**不随 load_ship 清理**）
        self._live_material_cache: dict = {}
        #: 实时贴图字节缓存 {base路径: bytes}（跨模型复用共享图集，带总量上限）
        self._live_texture_cache: dict = {}
        self._live_texture_bytes_total = 0

    #: 实时贴图缓存总量上限（512 MB；超出按插入顺序淘汰，避免看多个模型把内存吃满）。
    #: INDEXED 图集（albedoArray 20MB + normalArray 41MB…）一套材质约 140MB，
    #: 上限太小会导致来回切换模型时反复解压（单次数十秒）。
    _LIVE_TEXTURE_CACHE_LIMIT = 512 * 1024 * 1024

    @classmethod
    def instance(cls) -> "GeometryService":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    # ── 提取器 ──────────────────────────────────────────

    def _get_extractor(self):
        if self._extractor is None:
            from data_extractor import GameExtractor
            self._extractor = GameExtractor(
                app_ctx.ctx.game_path,
                bin_folder=app_ctx.ctx.bin_folder,
            )
        return self._extractor

    def get_extractor(self):
        """公开访问共享的客户端提取器（独立工具复用，避免重复解析 IDX）。

        只读用途（枚举 VFS / 读取单个文件），不要在调用方持有或关闭它。
        """
        return self._get_extractor()

    def _release_extractor(self):
        if self._extractor is not None:
            try:
                self._extractor.close()
            except Exception:  # noqa: BLE001
                pass
            self._extractor = None

    # ── 舰船列表 ────────────────────────────────────────

    @staticmethod
    def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
        """协作式取消检查点：取消已请求则抛出 TaskCancelled（正常结束，非错误）。

        供 load_ship 及挂载加载等长循环在批次边界调用，使后台任务能在
        关闭 3D 查看器后尽快退出，而不是继续跑完整艘船。
        """
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelled

    def list_ships(self, refresh: bool = False) -> list[ShipInfo]:
        """发现可载入舰船（DB-first：只读主库 ship_models 表）。

        ship_models 在「加载数据」入库时写入；数据库无记录提示先加载数据，
        不再回退扫描 data/split JSON。
        """
        if self._ships is not None and not refresh:
            return self._ships

        ships: list[ShipInfo] = []
        try:
            from services.database_service import get_db
            db = get_db(app_ctx.ctx.wows_type)
            if db.exists:
                # 舰种/等级/船型分组：徽章（标识）渲染用，取自舰船基础信息表
                basics: dict[str, dict] = {}
                try:
                    vc = db.get_latest_version_code() or ""
                    for r in db._conn.execute(
                        "SELECT ship_id, shiptype, tier, group_status_key FROM ship_basic_info "
                        "WHERE version_code=?", (vc,)
                    ).fetchall():
                        basics[r["ship_id"]] = r
                except Exception:  # noqa: BLE001
                    basics = {}
                for row in db.load_ship_models():
                    basic = basics.get(row["ship_id"])
                    ships.append(ShipInfo(
                        game_key=row["ship_id"],
                        display_name=self._resolve_ship_name(row["ship_id"]),
                        model_folder=row["model_folder"],
                        model_path=row["model_path"],
                        nation=row["nation"],
                        ship_type=(basic["shiptype"] or "") if basic else "",
                        tier=int(basic["tier"] or 0) if basic else 0,
                        group=(basic["group_status_key"] or "") if basic else "",
                        has_geometry=bool(row["model_folder"]),
                    ))
        except Exception as exc:  # noqa: BLE001
            ships = []
            bus.log_message.emit(f"⚠️ 舰船列表加载异常: {exc}")
        if not ships:
            self._ships_error = "数据库无可载入舰船（请先「加载数据」）"
        self._ships = ships
        return ships

    @staticmethod
    def _resolve_ship_name(game_key: str) -> str:
        """GameParams 键前缀 → 本地化舰船名（DB name_mappings，category='ship'）。"""
        try:
            prefix = game_key.split("_", 1)[0]
            from services.database_service import get_db
            db = get_db(app_ctx.ctx.wows_type)
            if db.exists:
                names = db.get_all_name_mappings("ship")
                name = names.get(prefix) or names.get(game_key)
                if name:
                    return name
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 舰船名解析失败({game_key}): {exc}，回退到 game_key")
        return game_key

    # ── 舰船几何加载 ────────────────────────────────────

    def load_ship(self, ship: ShipInfo, progress_cb=None,
                  cancel_event: threading.Event | None = None,
                  model_replace: dict | None = None,
                  skin: dict | None = None,
                  partial_cb=None,
                  aircraft: bool = False) -> ShipGeometry:
        """加载一艘船的船体网格 + 挂载模型 + 装甲网格 + 碰撞模型。

        model_replace：皮肤变体（origin="model"）的「原始 .model 路径 → 替换路径」映射
        （Exterior.peculiarityModels），用于把船体/挂载模型替换成皮肤变体。
        skin：Exterior 皮肤的完整数据（hull_config/nodes_config/peculiarity_models），
        用于整体替换船体模型 + 各挂载模型 + miscFilter 过滤。
        partial_cb：**分阶段交付**回调（在后台线程调用）。船体（+装甲）解析完、挂载还没开始时
        先回传一份几何**快照**，调用方可据此提前出图，不必等挂载全部解析完。
        aircraft：同时载入该舰「完全体」舰载机模型（每种机队取最高型号），排在船体上方。
        """
        try:
            return self._load_ship_impl(ship, progress_cb=progress_cb,
                                        cancel_event=cancel_event,
                                        model_replace=model_replace, skin=skin,
                                        partial_cb=partial_cb, aircraft=aircraft)
        finally:
            self._clear_per_load_caches()

    @staticmethod
    def _snapshot_without_mounts(geom: ShipGeometry) -> ShipGeometry:
        """船体/装甲就绪时的浅拷贝快照（列表/字典复制、元素共享）。

        后台线程后续的挂载解析只改**原对象**，快照不会再变 ⇒ 调用方可安全使用。
        """
        import copy

        snap = copy.copy(geom)
        snap.hull_meshes = list(geom.hull_meshes)
        snap.armor_meshes = list(geom.armor_meshes)
        snap.mounts = []
        snap.texture_dds = dict(geom.texture_dds)
        snap.stats = dict(geom.stats)
        warns = snap.stats.get("warnings")
        if isinstance(warns, list):
            snap.stats["warnings"] = list(warns)
        return snap

    # ── 涂装覆盖（贴图层：只换贴图，不重建几何）──────────────

    def _read_texture_bytes(self, path: str, extractor) -> bytes:
        """按 VFS 路径读贴图字节（.dd0/.dd1/.dd2/.dds 分级；复用本次加载的字节缓存）。"""
        if not path:
            return b""
        base = path[:-4] if path.lower()[-4:] in (".dds", ".dd0", ".dd1", ".dd2") else path
        try:
            return self._load_texture_tier(base, extractor)[1]
        except Exception:  # noqa: BLE001
            return b""

    @staticmethod
    def _camo_key(camo, tiled: bool, ucs: bool, colors) -> str:
        """涂装覆盖表的缓存键（同名/同配色/同贴图集合 → 同一份结果）。"""
        import numpy as np
        name = camo.get("name") if isinstance(camo, dict) else getattr(camo, "name", "")
        textures = camo.get("textures") if isinstance(camo, dict) else getattr(camo, "textures", {})
        try:
            col = tuple(round(float(v), 4) for v in np.asarray(colors).reshape(-1)[:16]) if colors is not None else ()
        except Exception:  # noqa: BLE001
            col = ()
        tex_sig = tuple(sorted((textures or {}).items()))
        return f"{name}|{int(bool(tiled))}|{int(bool(ucs))}|{col}|{tex_sig}"

    @staticmethod
    def _dds_size(dds: bytes) -> tuple[int, int]:
        """从未压缩/压缩 DDS 头取 (height, width)（偏移 12/16，LE u32）。"""
        if not dds or len(dds) < 20 or dds[:4] != b"DDS ":
            return (0, 0)
        import struct
        h, w = struct.unpack_from("<II", dds, 12)
        return (int(h), int(w))

    def _camo_stock_rgba(self, dds: bytes, max_size: int):
        """涂装底色图层 RGBA（按贴图字节对象缓存；裁到 ``max_size`` 内再缓存）。

        ⚠️ 缓存键必须是**贴图字节本身**（含尺寸），不能用 ``mesh.texture_path``：
        INDEXED 网格的 ``texture_path`` 是共享 albedoArray（`CIT000_1k_ship_tiles_a.dds`），
        而真正作为底色的 artMap 每条船不同 ⇒ 按路径缓存会串用别的船的舰船艺术层。
        """
        from services.export_service import dds_to_rgba

        h, w = self._dds_size(dds)
        if h and w:
            h, w = min(h, max_size), min(w, max_size)
        key = (id(dds), len(dds), h, w)
        hit = self._camo_stock_cache.get(key)
        if hit is not None:
            return hit
        rgba = dds_to_rgba(dds)
        if rgba is None:
            return None
        if h and w and (rgba.shape[0] != h or rgba.shape[1] != w):
            from services.camo_composite import _resize
            rgba = _resize(rgba, h, w)
        self._camo_stock_cache[key] = rgba
        # 缓存按字节数限制（4096² 原图 64MB，这里只缓存 ≤1024² 的 4MB 版本）：
        # 换另一个涂装时船体 albedo 不必重新解码（70 个 mfm ≈ 1s 解码 + 1s 缩放）
        budget = 96 * 1024 * 1024
        while len(self._camo_stock_cache) > 1:
            total = sum(v.nbytes for v in self._camo_stock_cache.values())
            if total <= budget:
                break
            self._camo_stock_cache.pop(next(iter(self._camo_stock_cache)))
        return rgba

    def build_camo_overrides(self, geom: ShipGeometry, camo, extractor=None) -> dict:
        """把涂装展开为 ``{mfm stem: CamoTextureOverride}`` 覆盖表（贴图层涂装）。

        - 逐 mesh 取 ``mfm_stem`` → 部件分类 → ``resolve_part_texture``：玻璃 / 网格 /
          手绘涂装未列出的部件跳过（保持原样）；
        - **PBS / other**：底色 = 该 mesh 的 diffuseMap，合成结果作为新 diffuseMap；
        - **INDEXED**：底色 = 该 mesh 的 artMap（舰船艺术层），合成结果作为新 artMap，
          α = max(涂装覆盖度, 原 art α)，并把该 mesh 的 artStrength 置 1；
        - 结果按 ``geom.camo_cache`` 缓存：同一艘船来回切换不再重算（跨船复用贴图解码）。

        返回的 dict 交给 :meth:`apply_camo_overrides`（几何保持原始状态）。
        """
        import numpy as np

        from services.camo_composite import (MAX_COMPOSITE_SIZE, RECOLOR_MAX_SIZE, compose,
                                             to_rgba_dds)
        from services.camo_service import CamouflageEntry, UvTransform
        from services.camo_textures import decode_scheme, shared_decoder

        if camo is None:
            return {}
        get = (lambda n, d=None: camo.get(n, d)) if isinstance(camo, dict) else (
            lambda n, d=None: getattr(camo, n, d))
        textures = get("textures") or {}
        if not textures:
            return {}
        tiled = bool(get("tiled", False))
        ucs = bool(get("use_color_scheme", False))
        colors = get("colors", None)
        raw_uv = get("uv_transforms") or {}
        uv_map: dict[str, UvTransform] = {}
        for k, v in raw_uv.items():
            if isinstance(v, UvTransform):
                uv_map[k] = v
            elif isinstance(v, dict):
                uv_map[k] = UvTransform(tuple(v.get("scale") or (1.0, 1.0)),
                                        tuple(v.get("offset") or (0.0, 0.0)))
        if isinstance(camo, dict):
            entry = CamouflageEntry(
                name=str(get("name") or ""), tiled=tiled, use_color_scheme=ucs,
                textures=textures, color_scheme=get("color_scheme"),
                colors=colors, uv_transforms=uv_map)
        else:
            entry = camo

        key = self._camo_key(camo, tiled, ucs, colors)
        cache = getattr(geom, "camo_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            geom.camo_cache = cache
        if key in cache:
            return cache[key]

        extractor = extractor or self._get_extractor()
        meshes = list(geom.hull_meshes) + list(getattr(geom, "mounts", []) or [])
        by_stem: dict[str, list] = {}
        for m in meshes:
            stem = getattr(m, "mfm_stem", "")
            if stem:
                by_stem.setdefault(stem, []).append(m)
        if not by_stem:
            cache[key] = {}
            return cache[key]

        def _loader(path: str) -> bytes:
            return self._read_texture_bytes(path, extractor)

        decoded = decode_scheme(entry, by_stem.keys(), _loader, decoder=shared_decoder())
        overrides: dict[str, CamoTextureOverride] = {}
        # 同源贴图 + 同底色 + 同 UV 的部件产出完全相同的图 ⇒ 只算一次（船体几十个
        # mfm 往往共用一张涂装贴图，不共享会白算几十份 1024² 合成）
        intern: dict[tuple, CamoTextureOverride] = {}
        for stem, part in decoded.items():
            ms = by_stem.get(stem) or []
            if not ms:
                continue
            # 只提供法线的叠加层（has_color=False，如贴花/法线 overlay）不能当实体涂装层刷
            m0 = next((m for m in ms if getattr(m, "has_color", True)), None)
            if m0 is None:
                continue
            indexed = (getattr(m0, "tech_family", "pbs") or "pbs") == "indexed"
            stock_dds = None
            if indexed:
                art = (getattr(m0, "material_textures", None) or {}).get("artMap")
                if art and art[1] and not _is_magenta_placeholder(art[1]):
                    stock_dds = art[1]
            else:
                stock_dds = getattr(m0, "texture_dds", None)
            uv = uv_map.get(part.category) or uv_map.get("tile")
            uv_key = (uv.scale, uv.offset) if uv is not None else ((1.0, 1.0), (0.0, 0.0))
            # 只有「直通 / 重着色」分支才需要底色：不透明替换用不到 ⇒ 不必解 4096² 船体 albedo
            transparent = bool((part.layer.rgba[..., 3] < 250).any())
            # ⚠️ INDEXED 的底色是 artMap（整张舰体涂装层），不是「平坦船体 + 高频舷号」：
            # 走重着色分支会把整张 art 层按「细节」透出 ⇒ artStrength=1 时整船变成 art 的
            # 暗色剪影（实测：黑船 + 一块亮斑）。INDEXED 只允许直通/不透明替换。
            recolor = bool(tiled and ucs and not indexed)
            need_stock = stock_dds is not None and (transparent or recolor)
            # 重着色分支：船体/甲板室（舷号、甲板图案所在）保留 1024²，其余部件 512²
            # 足够（合成要跑模糊+混合，按 1024² 做整船会慢一倍以上）
            if need_stock and not transparent:
                cap = MAX_COMPOSITE_SIZE if part.category in ("tile", "deckhouse") \
                    else RECOLOR_MAX_SIZE
            else:
                cap = MAX_COMPOSITE_SIZE
            ikey = (part.layer.source, uv_key, indexed,
                    id(stock_dds) if need_stock else 0, cap)
            layer = intern.get(ikey)
            if layer is None:
                stock_rgba = None
                if need_stock:
                    try:
                        stock_rgba = self._camo_stock_rgba(stock_dds, cap)
                    except Exception:  # noqa: BLE001
                        stock_rgba = None
                rgb, coverage = compose(part.layer.rgba, stock_rgba, uv=uv,
                                        tiled=tiled, use_color_scheme=ucs and not indexed,
                                        max_size=cap)
                if indexed:
                    alpha = np.maximum(coverage, stock_rgba[..., 3]) \
                        if stock_rgba is not None and stock_rgba.shape[:2] == coverage.shape \
                        else coverage
                else:
                    alpha = np.full(coverage.shape, 255, np.uint8)
                layer = CamoTextureOverride(
                    dds=to_rgba_dds(rgb, alpha), path=part.layer.source,
                    width=int(rgb.shape[1]), height=int(rgb.shape[0]))
                intern[ikey] = layer
            overrides[stem] = layer
        cache[key] = overrides
        # 覆盖表按涂装缓存（1024² 未压缩 ≈ 4MB/张），只留最近几套
        while len(cache) > 3:
            cache.pop(next(iter(cache)))
        return overrides

    def apply_camo_overrides(self, geom: ShipGeometry, overrides: dict) -> ShipGeometry:
        """返回**带涂装覆盖的几何副本**；原始几何不变 ⇒ 切回「无涂装」丢掉副本即可。"""
        if not geom or not overrides:
            return geom
        import copy

        out = copy.copy(geom)
        out.hull_meshes = [self._mesh_with_override(m, overrides) for m in geom.hull_meshes]
        out.mounts = [self._mesh_with_override(m, overrides)
                      for m in (getattr(geom, "mounts", None) or [])]
        out.camo_cache = getattr(geom, "camo_cache", {}) or {}
        return out

    @staticmethod
    def _mesh_with_override(mesh, overrides: dict):
        """把一条覆盖写进网格副本（INDEXED → artMap；PBS → diffuseMap）。"""
        from dataclasses import replace

        import numpy as np

        ov: CamoTextureOverride | None = overrides.get(getattr(mesh, "mfm_stem", ""))
        if ov is None:
            return mesh
        mtexs = dict(getattr(mesh, "material_textures", None) or {})
        if (getattr(mesh, "tech_family", "pbs") or "pbs") == "indexed":
            mtexs["artMap"] = (ov.path, ov.dds)
            params = dict(getattr(mesh, "indexed_params", None) or {})
            arrays = dict(params.get("arrays") or {})
            existing = arrays.get("artStrengthMatIdArr")
            asa = (np.array(existing, dtype=np.float32, copy=True)
                   if existing is not None else np.zeros((196, 4), np.float32))
            if asa.ndim == 2 and asa.shape[1] >= 1:
                asa[:, 0] = 1.0
            arrays["artStrengthMatIdArr"] = asa
            params["arrays"] = arrays
            return replace(mesh, material_textures=mtexs, indexed_params=params,
                           has_color=True)
        replaced = False
        for k in ("diffuseMap", "g_diffuseMap", "g_albedoMap"):
            if k in mtexs:
                mtexs[k] = (ov.path, ov.dds)
                replaced = True
        if not replaced:
            mtexs["diffuseMap"] = (ov.path, ov.dds)
        return replace(mesh, texture_dds=ov.dds, texture_path=ov.path,
                       material_textures=mtexs, has_color=True)

    def apply_camo(self, geom: ShipGeometry, camo, extractor=None) -> int:
        """（兼容旧调用）把涂装覆盖**就地**写进 geom 的网格，返回覆盖的材质数。

        ⚠️ 就地覆盖会丢失原始贴图；新代码请用 :meth:`build_camo_overrides` +
        :meth:`apply_camo_overrides`（返回副本），切换涂装不必重新解析几何。
        """
        overrides = self.build_camo_overrides(geom, camo, extractor)
        if not overrides:
            return 0
        patched = self.apply_camo_overrides(geom, overrides)
        geom.hull_meshes = patched.hull_meshes
        geom.mounts = patched.mounts
        return len(overrides)

    def _load_ship_impl(self, ship: ShipInfo, progress_cb=None,
                        cancel_event: threading.Event | None = None,
                        model_replace: dict | None = None,
                        skin: dict | None = None,
                        partial_cb=None,
                        aircraft: bool = False) -> ShipGeometry:
        """加载一艘船的船体网格 + 挂载模型 + 装甲网格 + 碰撞模型（实现）。

        - 舰体：模型目录内全部 .geometry 分段（已处于舰船坐标系，直接合并）
        - 挂载：GameParams 各 HP_* 挂载模型 + assets.bin 骨架挂点变换定位，
          每个部件使用自己的独立贴图（以骨架信息为基准区分不同模型贴图）
        - 装甲：按归属分类标记（船体/主炮塔/副炮/防空/指挥仪/测距/雷达）

        progress_cb(pct: float, message: str) —— 0..100
        cancel_event: 协作式取消事件；在长循环边界检查，取消时抛 TaskCancelled。
        partial_cb: 见 :meth:`load_ship`（船体/装甲就绪时回传快照）
        aircraft: 见 :meth:`load_ship`（完全体舰载机排在船体上方）
        """
        if progress_cb:
            progress_cb(2, "定位几何文件...")
        self._raise_if_cancelled(cancel_event)
        extractor = self._get_extractor()

        # 读取该舰的装甲厚度字典（A_Hull.armor + 各挂载 HP_*.armor）
        armor_thickness = self._load_armor_thickness(ship)

        # 皮肤变体（origin="model"）：把船体 model 目录替换成皮肤变体目录
        #   优先 hullConfig 的 model；其次 peculiarityModels 的船体替换；最后原 model_folder
        use_mf = ship.model_folder
        skin_nodes: dict = {}
        if skin:
            if not model_replace:
                model_replace = skin.get("peculiarity_models") or None
            for hv in (skin.get("hull_config") or {}).values():
                if isinstance(hv, dict) and hv.get("model"):
                    use_mf_override = hv["model"].rsplit("/", 2)[-2] if "/" in hv["model"] else ""
                    if use_mf_override:
                        use_mf = use_mf_override
                    break
            for nodes in (skin.get("nodes_config") or {}).values():
                if isinstance(nodes, dict):
                    for hp, nv in nodes.items():
                        if isinstance(nv, dict):
                            skin_nodes[hp] = nv
        if use_mf == ship.model_folder and model_replace:
            for _k, _v in model_replace.items():
                _d = _k.rsplit("/", 2)[-2] if "/" in _k else ""
                if _d and _d == ship.model_folder:
                    use_mf = _v.rsplit("/", 2)[-2] if "/" in _v else use_mf
                    break

        # 舰体分段：模型目录内全部 .geometry（已处于舰船坐标系）
        entries = self._geometry_folder_index(extractor).get(use_mf) or []
        if not entries:
            # 回退：按 model_folder 全树匹配任意路径下的 geometry
            pattern = f"content/**/{use_mf}/{use_mf}*.geometry"
            try:
                entries = [
                    e for e in extractor.list_files([pattern])
                    if not e.is_directory
                ]
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"列出几何文件失败: {exc}") from exc

        if not entries:
            raise RuntimeError(f"未找到 {use_mf} 的 .geometry 文件")

        # 去重（相同路径+大小只加载一次）
        seen = set()
        uniq = []
        for e in sorted(entries, key=lambda x: x.path):
            key = (e.path, e.file_info.size)
            if key not in seen:
                seen.add(key)
                uniq.append(e)

        # 跳过「不带分段后缀」的主文件（如 JSB039_Yamato_1945.geometry）：
        # 多为 base/聚合文件，含烟囱等多余模型；真正高模在 *_Bow/_MidBack/... 分段。
        # 但**主文件可能含船体装甲**（CM_PA_*.armor，如 Yamato 12487 tris）→ 单独保留。
        main_entries = []
        seg_uniq = []
        for e in uniq:
            stem = e.path.rsplit('/', 1)[-1][:-len('.geometry')]
            if stem == use_mf:
                main_entries.append(e)
                continue
            seg_uniq.append(e)
        if seg_uniq:
            uniq = seg_uniq
        elif uniq:
            # 只有主文件（无分段模型）：明确报错提示，而非静默用主文件回退
            raise RuntimeError(
                f"未找到 {use_mf} 的分段模型文件"
                f"（仅存在主文件 {use_mf}.geometry）")

        # 该船全部渲染集索引（含整合模型：高模 shape 渲染集可能在别的分段记录）
        ship_rs = self._ship_render_sets(use_mf)

        geom = ShipGeometry(
            game_key=ship.game_key,
            display_name=ship.display_name,
            model_folder=use_mf,
        )

        # 蒙皮 bind pose 骨架 stem（舰船模型目录；_apply_skinning 用它查骨骼矩阵）
        self._current_skinning_stem = use_mf

        bmin = np.full(3, np.inf, dtype=np.float32)
        bmax = np.full(3, -np.inf, dtype=np.float32)
        total_parts = len(uniq)

        for idx, e in enumerate(uniq):
            self._raise_if_cancelled(cancel_event)
            if progress_cb:
                progress_cb(5 + 80 * idx / total_parts, f"解析 {e.path.rsplit('/', 1)[-1]}")
            try:
                data = extractor.pkg_reader.read_file(e.volume.filename, e.file_info)
            except Exception as exc:  # noqa: BLE001
                geom.stats.setdefault("warnings", []).append(f"{e.path}: 读取失败 {exc}")
                continue
            try:
                parsed = parse_geometry(data, file_path=e.path, cancel_event=cancel_event)
            except GeometryError as exc:
                geom.stats.setdefault("warnings", []).append(f"{e.path}: {exc}")
                continue
            finally:
                del data

            part_name = e.path.rsplit("/", 1)[-1].rsplit(".", 1)[0]

            # 合并该部件的全部 primitive → 按材质拆分的 HullMesh（不同模型不同贴图）
            if parsed.primitives:
                # ship_rs 含 LOD/crack 的 damage 标记，但部分船的 LOD/crack 渲染集
                # 不在数据库（如 ST 服 Yamato MidFront 无 LOD1/LOD3 visual 记录）——
                # 用 shape_names 表（populate 时写入 DB）按名兜底跳过 _lod/_crack_；
                # ★ 只从数据库读取，绝不现场读 assets.bin
                sdict = self._shape_names_sdict()
                groups = self._split_primitives_by_material(parsed.primitives, ship_rs, sdict,
                                                            geom_path=e.path, instancing=True)
                if groups:
                    for _mat_key, g in groups.items():
                        if not g.get('prims'):
                            continue
                        inst = list(g.get('instance_matrices') or [])
                        real = g.get('material')
                        # 每个形状一个网格（同材质也不合并）→ 名字带上形状名便于区分
                        shape = (g.get('shape_names') or [''])[0]
                        base = part_name if real is None else f"{part_name}#{real}"
                        if shape:
                            base = f"{base}#{shape}"
                        elif g.get('crack'):
                            # 无形状名的损伤分片：名字里保留 crack 标记（导出/调试可辨识）
                            base = f"{part_name}#__crack__#{real or 'crack'}"
                        # 同一形状的蒙皮分片可能用不同骨骼调色板 → 必须拆成多个网格，
                        # 否则合并后顶点组索引按别人的调色板翻译（权重绑错骨骼）。
                        subs = self._palette_subgroups(g['prims'])
                        for si, sub in enumerate(subs, 1):
                            nm = base if len(subs) == 1 else f"{base}#bones{si}"
                            hm = self._merge_hull(nm, sub,
                                                  shape_names=g.get('shape_names', []),
                                                  node_names=g.get('node_names', []),
                                                  instance_matrices=inst)
                            if real is not None:
                                hm.material = real
                                hm.mfm_path = g.get('mfm') or ''
                            hm.is_wire = bool(g.get('wire'))
                            hm.is_crack = bool(g.get('crack'))
                            if real is not None:
                                # 完整材质信息：技术族 + 贴图集 + INDEXED 分块参数（fx 区分渲染）
                                # ★ 只认 mfm 声明的贴图属性；未声明颜色贴图 → 无色（不按名补全）
                                bundle = self._resolve_material_full(g.get('mfm') or '', extractor)
                                self._apply_declared_color(hm, bundle, extractor)
                            geom.hull_meshes.append(hm)
                            if hm.positions.size:
                                if inst:
                                    # 实例化网格：包围盒按各个节点矩阵求并集
                                    for _m in inst:
                                        mn, mx = self._instanced_bounds(hm.positions, _m)
                                        bmin = np.minimum(bmin, mn)
                                        bmax = np.maximum(bmax, mx)
                                else:
                                    pmin = hm.positions.min(axis=0)
                                    pmax = hm.positions.max(axis=0)
                                    bmin = np.minimum(bmin, pmin)
                                    bmax = np.maximum(bmax, pmax)
                else:
                    subs = self._palette_subgroups(parsed.primitives)
                    for si, sub in enumerate(subs, 1):
                        hm = self._merge_hull(
                            part_name if len(subs) == 1 else f"{part_name}#bones{si}", sub)
                        geom.hull_meshes.append(hm)
                        if hm.positions.size:
                            pmin = hm.positions.min(axis=0)
                            pmax = hm.positions.max(axis=0)
                            bmin = np.minimum(bmin, pmin)
                            bmax = np.maximum(bmax, pmax)

            # 装甲网格（舰体装甲 → 归属"船体"，已在舰船坐标系）
            for am in parsed.armor_models:
                mesh = self._build_armor_mesh(am, armor_thickness, component=COMPONENT_HULL)
                if mesh is not None:
                    geom.armor_meshes.append(mesh)
                    if mesh.positions.size:
                        pmin = mesh.positions.min(axis=0)
                        pmax = mesh.positions.max(axis=0)
                        bmin = np.minimum(bmin, pmin)
                        bmax = np.maximum(bmax, pmax)

            # 碰撞模型
            for cm in parsed.collision_models:
                geom.collision_models.append(CollisionModelData(cm.name, cm.size_in_bytes, cm.data))

            geom.stats[f"parts"] = len(uniq)
            geom.stats[f"prim_{idx}"] = {
                "file": part_name,
                "vertices": sum(p.positions.shape[0] for p in parsed.primitives),
                "triangles": sum(0 if p.indices is None else p.indices.size // 3 for p in parsed.primitives),
                "armor_tris": sum(len(a.triangles) for a in parsed.armor_models),
            }

        if np.isfinite(bmin).all():
            geom.bounds_min = bmin
            geom.bounds_max = bmax

        # 提取船体漫反射贴图（尽力而为：单贴图应用到全部舰体分段）
        self._raise_if_cancelled(cancel_event)
        try:
            tex_path, tex_bytes = self._find_hull_diffuse(ship, extractor)
            if tex_bytes:
                geom.texture_dds = tex_bytes
                geom.texture_path = tex_path
        except Exception:  # noqa: BLE001
            pass

        # ── 主文件装甲（几何已跳过渲染，但船体装甲 CM_PA_*.armor 在此） ──
        for e in main_entries:
            try:
                data = extractor.pkg_reader.read_file(e.volume.filename, e.file_info)
            except Exception as exc:  # noqa: BLE001
                geom.stats.setdefault("warnings", []).append(f"{e.path}: 装甲读取失败 {exc}")
                continue
            try:
                parsed = parse_geometry(data, file_path=e.path, cancel_event=cancel_event)
            except GeometryError as exc:  # noqa: BLE001
                geom.stats.setdefault("warnings", []).append(f"{e.path}: 装甲解析失败 {exc}")
                continue
            finally:
                del data
            for am in parsed.armor_models:
                mesh = self._build_armor_mesh(am, armor_thickness, component=COMPONENT_HULL)
                if mesh is not None:
                    geom.armor_meshes.append(mesh)
                    if mesh.positions.size:
                        pmin = mesh.positions.min(axis=0)
                        pmax = mesh.positions.max(axis=0)
                        bmin = np.minimum(bmin, pmin)
                        bmax = np.maximum(bmax, pmax)

        # ── 分阶段交付：船体 + 装甲已就绪，挂载还没开始 ──
        # 大船（中途岛那类）挂载阶段还要十几秒；先把「船体/装甲」交给调用方提前显示。
        if partial_cb is not None:
            try:
                partial_cb(self._snapshot_without_mounts(geom))
            except Exception:  # noqa: BLE001 - 提前交付失败不影响完整加载
                pass

        # ── 挂载模型（骨架定位 + 每个部件独立贴图） ──
        self._raise_if_cancelled(cancel_event)
        self._load_mounts(geom, ship, extractor, armor_thickness, progress_cb,
                          cancel_event=cancel_event, model_replace=model_replace,
                          skin_nodes=skin_nodes)

        # ── 舰载机（完全体：每种机队取最高型号）按甲板停机位摆放 ──
        if aircraft:
            self._raise_if_cancelled(cancel_event)
            planes = self._pick_aircraft(ship.game_key, None, True)
            if planes:
                if progress_cb:
                    progress_cb(98, "加载舰载机...")
                points = self.aircraft_mount_points(ship)
                # 按游戏口径排停机位（机队顺序 + deckPlaceCount + 每队连续占用）
                slots = self.aircraft_deck_slots(ship, planes, max_slots=len(points))
                if slots:
                    # 没被排上甲板的机型不必解析（贴图很耗时）
                    on_deck = {p.get("plane_id") for p in slots}
                    planes = [p for p in planes if p.get("plane_id") in on_deck]
                self._add_aircraft(geom, planes, extractor, mount_points=points,
                                   slot_order=slots, over_ship=True,
                                   progress_base=98.0, progress_span=1.9,
                                   cancel_event=cancel_event)
            else:
                geom.stats["aircraft"] = 0

        if progress_cb:
            progress_cb(100, "加载完成")
        return geom

    # ── 挂载模型 ────────────────────────────────────────

    def _emit_instanced_mount(self, geom: ShipGeometry, src: dict, folder: str,
                              comp: str, group_items: list,
                              bmin: np.ndarray, bmax: np.ndarray):
        """为一个 (folder, comp) 组创建**实例化**挂载网格（一份几何 + 各节点矩阵）。

        同一模型目录被多个挂载节点引用（如 MP_... / MP_..._INDEX2、多座同型炮塔）时，
        不再为每个节点复制一份几何（N×顶点内存爆炸）；而是只创建每个材质分片一份网格，
        把各节点的渲染空间矩阵存入 instance_matrices，渲染时逐节点各画一次。
        group_items: [(label, mtx, armor_mtx), ...]。
        """
        for hm in src["meshes"]:
            mats = [(_armor_mtx if hm.skinned_applied else _mtx)
                    for (_label, _mtx, _armor_mtx) in group_items]
            mm = MountMesh(
                name=folder, component=comp,
                positions=hm.positions, normals=hm.normals,
                uvs=hm.uvs, indices=hm.indices,
                uv2=hm.uv2, tangents=hm.tangents, binormals=hm.binormals,
                t4=hm.t4,
                extra=hm.extra,
                model_matrix=None,
                instance_matrices=[np.ascontiguousarray(m, dtype=np.float32)
                                   for m in mats],
                texture_dds=hm.texture_dds, texture_path=hm.texture_path,
                model_folder=folder, vertex_count=hm.vertex_count,
                mfm_path=hm.mfm_path,
                is_wire=hm.is_wire, is_crack=hm.is_crack,
                tech_family=hm.tech_family,
                material_textures=hm.material_textures or {},
                indexed_params=hm.indexed_params,
                has_color=hm.has_color,
                bone_indices=hm.bone_indices, bone_weights=hm.bone_weights,
                skin_bones=hm.skin_bones, skin_bind=hm.skin_bind,
                shape_names=hm.shape_names, node_names=hm.node_names,
                shape_spans=hm.shape_spans,
                format_name=hm.format_name,
                instance_labels=[str(_label) for (_label, _mtx, _amtx) in group_items],
            )
            geom.mounts.append(mm)
            if mm.positions.size:
                for _m in mm.instance_matrices:
                    mn, mx = self._instanced_bounds(mm.positions, _m)
                    bmin = np.minimum(bmin, mn)
                    bmax = np.maximum(bmax, mx)
        return bmin, bmax

    def _dedupe_mount_instances(self, geom: ShipGeometry) -> None:
        """把 `geom.mounts` 中共享同一几何的 MountMesh 合并为**实例化**网格。

        所有节点类型（HP 挂载 / MP 甲板设备 / 挂载模型骨架上的 MP 子设备）统一收敛：
        同一模型目录被多个节点引用时，不再逐节点复制顶点，而是每个
        (model_folder, 几何, component) 只保留一份网格，把各节点的渲染矩阵存入
        instance_matrices。渲染时逐节点各画一次 → 大幅降低 GPU 内存。

        依据：`_load_mount_model` 按 folder 缓存，同一模型的 `positions` 是同一个
        ndarray 对象，故用 `id(positions)` 判同几何。
        """
        groups: dict = {}
        order: list = []
        for mm in geom.mounts:
            key = (getattr(mm, 'model_folder', ''), id(mm.positions),
                   getattr(mm, 'component', ''), getattr(mm, 'tech_family', 'pbs'),
                   getattr(mm, 'part_group', ''))
            if key not in groups:
                groups[key] = [mm, [], []]
                order.append(key)
            g = groups[key]
            labels = list(getattr(mm, 'instance_labels', None) or [])
            if mm.instance_matrices:
                g[1].extend(list(mm.instance_matrices))
                for _k in range(len(mm.instance_matrices)):
                    g[2].append(labels[_k] if _k < len(labels) else str(mm.name))
            elif mm.model_matrix is not None:
                g[1].append(np.ascontiguousarray(mm.model_matrix, dtype=np.float32))
                g[2].append(labels[0] if labels else str(mm.name))
            else:
                g[1].append(np.eye(4, dtype=np.float32))
                g[2].append(labels[0] if labels else str(mm.name))
        new_mounts: list = []
        for key in order:
            rep, mats, labels = groups[key]
            n = len(mats)
            if n == 1:
                # 单节点：无需实例化，保留原样（不额外复制）
                if rep.instance_matrices and not rep.model_matrix:
                    rep.instance_matrices = mats
                rep.instance_labels = labels
                new_mounts.append(rep)
                continue
            name = f"{getattr(rep, 'name', rep.model_folder)}+({n})"
            inst = MountMesh(
                name=name, component=rep.component,
                positions=rep.positions, normals=rep.normals,
                uvs=rep.uvs, indices=rep.indices,
                uv2=rep.uv2, tangents=rep.tangents, binormals=rep.binormals,
                t4=rep.t4,
                extra=rep.extra,
                model_matrix=None,
                texture_dds=rep.texture_dds, texture_path=rep.texture_path,
                model_folder=rep.model_folder, vertex_count=rep.vertex_count,
                mfm_path=rep.mfm_path,
                is_wire=rep.is_wire, is_crack=rep.is_crack,
                tech_family=rep.tech_family,
                material_textures=rep.material_textures or {},
                indexed_params=rep.indexed_params,
                has_color=rep.has_color,
                bone_indices=rep.bone_indices, bone_weights=rep.bone_weights,
                skin_bones=rep.skin_bones, skin_bind=rep.skin_bind,
                shape_names=rep.shape_names, node_names=rep.node_names,
                shape_spans=rep.shape_spans,
                format_name=rep.format_name,
                instance_matrices=mats,
                instance_labels=labels,
                part_group=getattr(rep, 'part_group', ''),
            )
            new_mounts.append(inst)
        geom.mounts = new_mounts

    def _load_mounts(self, geom: ShipGeometry, ship: ShipInfo, extractor,
                     armor_thickness: dict, progress_cb=None,
                     cancel_event: threading.Event | None = None,
                     model_replace: dict | None = None,
                     skin_nodes: dict | None = None):
        """加载 GameParams 各 HP_* 挂载模型并按骨架挂点定位。

        同一模型目录（如 JGM178 炮塔）只解析一次几何，按每个挂点实例化；
        每个挂载使用该模型自己的贴图（`{stem}_a.dd0` 命名约定）。
        """
        refs = self._load_mount_refs(
            ship, warnings=geom.stats.setdefault("warnings", []), skin_nodes=skin_nodes)
        transforms = self._load_mount_transforms(ship)
        if not refs and not transforms:
            geom.stats["mounts"] = 0
            return
        if not transforms:
            geom.stats["mounts"] = 0
            geom.stats.setdefault("warnings", []).append(
                "未找到 assets.bin 挂点骨架，挂载模型未定位（舰体仍正常显示）")
            return

        bmin = geom.bounds_min
        bmax = geom.bounds_max
        if bmin is None or bmax is None:
            bmin = np.full(3, np.inf, dtype=np.float32)
            bmax = np.full(3, -np.inf, dtype=np.float32)

        model_cache: dict = {}   # model_folder -> 加载结果 or None
        hp_groups: dict = {}     # (folder, comp) -> [(label, mtx, armor_mtx), ...]
        placed = 0
        sub_placed = 0   # 挂载模型骨架上的 MP 子设备（炮塔测距仪/炮上防空炮等）
        _negz = np.diag([1.0, 1.0, -1.0, 1.0])   # 几何(左手系)→渲染(右手系) 共轭
        n_refs = len(refs)
        for idx, (hp, comp, model_path, misc_filter, custom_battle) in enumerate(refs):
            self._raise_if_cancelled(cancel_event)
            if model_replace:
                model_path = model_replace.get(model_path, model_path)
            # 挂载加载阶段同样报进度（66%→99%），避免进度条停在分段解析末尾
            if progress_cb:
                progress_cb(66 + 33 * idx / max(1, n_refs), f"加载挂载 {hp}")
            folder = self._folder_from_model_path(model_path)
            if not folder:
                continue
            m_raw = transforms.get(hp)
            if m_raw is None:
                # 引用小零件（如 HP_JGM_2_HP_JGA_1 主炮塔上防空炮）：
                # 父挂点(舰船) × 父模型骨架内子挂点(bind pose 世界)
                m_raw = self._child_mount_transform(hp, refs, transforms)
            if m_raw is None:
                # 兜底：继承父挂点矩阵（HP_JGM_2），随炮塔定位
                m_raw = self._derived_mount_transform(hp, transforms)
            if m_raw is None:
                continue
            # 基于原始骨骼组匹配：几何空间 = HP 挂点 × 模型 Root_BlendBone(静息朝向)，
            # 再 negz 共轭转渲染空间（等价于顶点几何 Z 取反）
            rb = self._mount_root_blend(folder)
            mtx = np.ascontiguousarray(_negz @ (m_raw @ rb) @ _negz, dtype=np.float32)
            # ★ 装甲几何在制作时已与挂点对齐（wows-toolkit ship.rs：armor 用
            # 原始 hp_transform，不做 Root_BlendBone 旋转修正）；若套用 mtx 会
            # 多转一次 rb → 主炮塔装甲方向反转。装甲单独用原始挂点矩阵。
            armor_mtx = np.ascontiguousarray(_negz @ m_raw @ _negz, dtype=np.float32)
            if folder not in model_cache:
                model_cache[folder] = self._load_mount_model(
                    folder, extractor, armor_thickness, comp, cancel_event=cancel_event)
            src = model_cache[folder]
            if src is None:
                continue

            # ★ 不逐节点复制几何：把该节点的 (label, mtx, armor_mtx) 累积到分组，
            #   循环后按 (folder, comp) 一次性实例化（一份几何 + 各节点矩阵）。
            hp_groups.setdefault((folder, comp), []).append((hp, mtx, armor_mtx))

            # 该模型的装甲（本地坐标 + 原始挂点矩阵定位 + 归属分类）
            for am in src["armor_meshes"]:
                mesh = ArmorMesh(
                    name=am.name, positions=am.positions, normals=am.normals,
                    colors=am.colors, indices=am.indices, triangles=am.triangles,
                    component=comp, model_matrix=armor_mtx,
                )
                geom.armor_meshes.append(mesh)
                if mesh.positions.size:
                    mn, mx = mesh.bounds_in_world()
                    bmin = np.minimum(bmin, mn)
                    bmax = np.maximum(bmax, mx)
            placed += 1

            # 该挂载模型骨架上的 MP 子设备（炮塔测距仪/炮管防空炮/弹药箱等，
            # 全库约 1% MP 父节点非 Scene Root）。骨架空间→船 = m_raw。
            # miscFilter 白名单：**恒生效**（空列表 = 空白名单 = 不显示任何
            # MP 子设备），对齐游戏 MiscsController；customMiscs.battle 预设
            # 按 miscName 兜底显示。同一模型在不同炮位显示不同挂件（PGSB106）。
            mp_allow = frozenset(misc_filter)
            battle_customs = frozenset(custom_battle)
            sub_n, bmin, bmax = self._place_skeleton_mps(
                geom, folder, m_raw, model_cache, extractor, armor_thickness,
                comp, bmin, bmax, 0, frozenset(), cancel_event=cancel_event,
                mp_allow=mp_allow, battle_customs=battle_customs)
            sub_placed += sub_n

        # ★ 一次性实例化 HP 挂载（同模型多节点 → 一份几何 + 各节点矩阵）
        for (folder, comp), items in hp_groups.items():
            src = model_cache.get(folder)
            if src is None:
                continue
            bmin, bmax = self._emit_instanced_mount(geom, src, folder, comp,
                                                    items, bmin, bmax)

        # ── MP 甲板设备挂载（缆桩/小艇/探照灯/救生筏等 misc 模型）──
        # MP 节点不在 GameParams，由 populate 纳入 skeleton_mounts（v5）；
        # 模型目录由命名约定推导：MP_{baseID}_... → misc/{baseID}/{baseID}.geometry
        mp_placed = 0
        mp_items = [(n, m) for n, m in transforms.items() if n.startswith("MP_")]
        mp_groups: dict = {}   # folder -> [(label, mtx, armor_mtx), ...]
        n_mp = len(mp_items)
        for idx, (mp_name, m_raw) in enumerate(mp_items):
            self._raise_if_cancelled(cancel_event)
            if progress_cb:
                progress_cb(66 + 33 * (n_refs + idx) / max(1, n_refs + n_mp),
                            f"加载甲板设备 {mp_name}")
            folder = self._mp_model_folder(mp_name)
            if not folder:
                continue
            rb = self._mount_root_blend(folder)
            mtx = np.ascontiguousarray(_negz @ (m_raw @ rb) @ _negz, dtype=np.float32)
            # 装甲用原始挂点矩阵（同 HP 挂载：不做 Root_BlendBone 修正）
            armor_mtx = np.ascontiguousarray(_negz @ m_raw @ _negz, dtype=np.float32)
            if folder not in model_cache:
                model_cache[folder] = self._load_mount_model(
                    folder, extractor, armor_thickness, COMPONENT_DECK,
                    cancel_event=cancel_event)
            src = model_cache[folder]
            if src is None:
                continue
            # ★ 不逐节点复制几何：累积到分组，循环后一次性实例化
            mp_groups.setdefault(folder, []).append((mp_name, mtx, armor_mtx))
            for am in src["armor_meshes"]:
                mesh = ArmorMesh(
                    name=am.name, positions=am.positions, normals=am.normals,
                    colors=am.colors, indices=am.indices, triangles=am.triangles,
                    component=COMPONENT_DECK, model_matrix=armor_mtx,
                )
                geom.armor_meshes.append(mesh)
                if mesh.positions.size:
                    mn, mx = mesh.bounds_in_world()
                    bmin = np.minimum(bmin, mn)
                    bmax = np.maximum(bmax, mx)
            mp_placed += 1
            # 甲板设备模型自身骨架上的 MP 子设备（递归，防环）
            sub_n, bmin, bmax = self._place_skeleton_mps(
                geom, folder, m_raw, model_cache, extractor, armor_thickness,
                COMPONENT_DECK, bmin, bmax, 0, frozenset(), cancel_event=cancel_event)
            sub_placed += sub_n

        # ★ 一次性实例化 MP 甲板设备（同模型多节点 → 一份几何 + 各节点矩阵）
        for folder, items in mp_groups.items():
            src = model_cache.get(folder)
            if src is None:
                continue
            bmin, bmax = self._emit_instanced_mount(geom, src, folder, COMPONENT_DECK,
                                                    items, bmin, bmax)

        # ★ 统一收敛：把所有节点类型（含挂载模型骨架上的 MP 子设备）中共享同一
        #   几何的 MountMesh 合并为实例化网格（一份几何 + 各节点矩阵），省 GPU 内存。
        self._dedupe_mount_instances(geom)

        if np.isfinite(bmin).all():
            geom.bounds_min = bmin
            geom.bounds_max = bmax
        geom.stats["mounts"] = placed
        geom.stats["deck_equipment"] = mp_placed
        geom.stats["sub_equipment"] = sub_placed
        geom.stats["unique_mount_models"] = len(model_cache)

    # ── 舰载机（航空母舰 / 搭载水上飞机的舰船）──────────────

    def aircraft_for_ship(self, ship_id: str, elite: bool = True) -> list[dict]:
        """该舰的舰载机机型列表（DB 驱动，不解析几何）。

        elite=True（完全体）：同一种机队只取**最高型号**（module_variant 最大）；
        elite=False：返回全部型号。每项：
        {plane_id, plane_type, type_label, config_group, module_variant, display_name}
        """
        if not ship_id:
            return []
        key = (app_ctx.ctx.wows_type, ship_id, bool(elite))
        cached = self._aircraft_cache.get(key)
        if cached is not None:
            return cached
        out: list[dict] = []
        try:
            from services.database_service import get_db
            db = get_db(app_ctx.ctx.wows_type)
            if db.exists:
                vc = db.get_latest_version_code() or ""
                rows = db._conn.execute(
                    "SELECT a.config_group, a.module_variant, a.plane_type, a.plane_name, "
                    "p.arrange_size, p.attacker_size "
                    "FROM ship_module_aircraft a "
                    "LEFT JOIN plane_basic_info p "
                    "  ON p.version_code = a.version_code AND p.plane_id = a.plane_name "
                    "WHERE a.version_code=? AND a.ship_id=? "
                    "AND COALESCE(a.plane_name,'') <> ''",
                    (vc, ship_id)).fetchall()
                names = {str(r[0]).upper(): r[1] for r in db._conn.execute(
                    "SELECT key_name, lang_zh FROM name_mappings "
                    "WHERE category='plane'") if r[1]}
                picked: dict[str, dict] = {}
                for r in rows:
                    pid = str(r["plane_name"])
                    if not elite:
                        picked[f"{pid}|{r['config_group']}"] = dict(r)
                        continue
                    # 完全体：每种机队保留型号号最大的一条（stock → top）
                    slot = r["plane_type"] or ""
                    prev = picked.get(slot)
                    if prev is None or _variant_rank(r["module_variant"]) > _variant_rank(
                            prev["module_variant"]):
                        picked[slot] = dict(r)
                for r in picked.values():
                    pid = str(r["plane_name"])
                    out.append({
                        "plane_id": pid,
                        "plane_type": r["plane_type"] or "",
                        "type_label": AIRCRAFT_TYPE_LABEL.get(r["plane_type"] or "", ""),
                        "config_group": r["config_group"] or "",
                        "module_variant": r["module_variant"] or "",
                        "display_name": names.get(pid.upper(), "") or pid,
                        "arrange_size": r["arrange_size"],
                        "attacker_size": r["attacker_size"],
                    })
        except Exception as exc:  # noqa: BLE001 - 数据缺失不应让查看器崩
            bus.log_message.emit(f"⚠️ 舰载机数据读取失败（{ship_id}）: {exc}")
        self._aircraft_cache[key] = out
        return out

    def plane_model_folder(self, plane_id: str, extractor=None) -> str:
        """飞机机型 ID → 几何模型目录名（空串 = 客户端未随包该机型模型）。

        路径来源：entity_snapshots.data_json.model（GameParams 原始 model 路径），
        目录不存在时回退 `<目录>_proto`（游戏内实际使用的共享模型），再按机型编号前缀兜底。
        """
        if not plane_id:
            return ""
        plane_key = plane_id.upper()
        cache_key = (app_ctx.ctx.wows_type, plane_key)
        if cache_key in self._plane_folder_cache:
            return self._plane_folder_cache[cache_key]
        folder = self._plane_folder_from_db(plane_key)
        try:
            index = self._geometry_folder_index(extractor or self._get_extractor())
        except Exception:  # noqa: BLE001 - 索引不可用时仍返回空串
            index = {}
        if folder and folder not in index:
            folder = f"{folder}_proto" if f"{folder}_proto" in index else ""
        if not folder:
            folder = self._fuzzy_plane_folder(plane_key, index)
        self._plane_folder_cache[cache_key] = folder
        return folder

    def _plane_folder_from_db(self, plane_key: str) -> str:
        """entity_snapshots 里该机型声明的 .model 路径 → 模型目录名。"""
        path = ""
        try:
            from services.database_service import get_db
            db = get_db(app_ctx.ctx.wows_type)
            if db.exists:
                vc = db.get_latest_version_code() or ""
                row = db._conn.execute(
                    "SELECT json_extract(data_json,'$.model') FROM entity_snapshots "
                    "WHERE entity_type='plane' AND UPPER(entity_id)=? AND version_code=? "
                    "LIMIT 1", (plane_key, vc)).fetchone()
                if row is None:
                    row = db._conn.execute(
                        "SELECT json_extract(data_json,'$.model') FROM entity_snapshots "
                        "WHERE entity_type='plane' AND UPPER(entity_id)=? LIMIT 1",
                        (plane_key,)).fetchone()
                path = (row[0] if row else "") or ""
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 飞机模型路径查询失败（{plane_key}）: {exc}")
        return self._folder_from_model_path(path) if path else ""

    @staticmethod
    def _fuzzy_plane_folder(plane_key: str, index: dict) -> str:
        """兜底：按机型编号（去掉开头的 P，如 AAB705）前缀匹配几何目录名。"""
        base = plane_key[1:] if plane_key.startswith("P") else plane_key
        base = base.split("_", 1)[0]
        if not base:
            return ""
        cands = sorted(f for f in index if f.upper().startswith(base))
        return cands[0] if cands else ""

    def aircraft_mount_points(self, ship: ShipInfo) -> list[tuple[str, np.ndarray]]:
        """舰体骨架上的舰载机**停机位**（`HP_Deck_NN`，按编号排序）。

        航空母舰 / 混合型战舰的飞行甲板上按编号摆了一串停放点（兰利 8 个、
        中途岛更多），游戏里就是按这些点停飞机的。返回 game 空间矩阵
        （与 `_load_mounts` 的 HP 挂点同口径，不含 Root_BlendBone）。
        没有停机位的船返回空列表（调用方回退到整排布局）。
        """
        try:
            transforms = self._load_mount_transforms(ship)
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 舰载机停机位读取失败（{ship.game_key}）: {exc}")
            return []
        points: list[tuple[int, str, np.ndarray]] = []
        for name, mat in transforms.items():
            m = _DECK_MOUNT_RE.match(name)
            if m and mat is not None:
                points.append((int(m.group(1)), name, mat))
        points.sort(key=lambda x: x[0])
        return [(name, mat) for _idx, name, mat in points]

    def _ship_deck_config(self, ship: ShipInfo) -> tuple[list[str], int]:
        """舰船快照里的甲板配置：``(flightControl.squadrons, airArmament.deckPlaceCount)``。

        `squadrons` 是机队顺序（如 ``['Fighter', 'Bomber', 'Dive']``），
        `deckPlaceCount` 是飞行甲板上最多摆几架（兰利 8 / 突击者 10 / 中途岛 12）。
        缺数据返回 ``([], 0)``（调用方回退整排布局）。
        """
        cached = self._deck_config_cache.get(ship.game_key)
        if cached is not None:
            return cached
        squadrons: list[str] = []
        deck_count = 0
        try:
            data = self._ship_snapshot(ship) or {}
            for key, value in data.items():
                if not isinstance(value, dict):
                    continue
                if not squadrons and "FlightControl" in key:
                    sq = value.get("squadrons")
                    if isinstance(sq, (list, tuple)):
                        squadrons = [str(x) for x in sq if x]
                if "AirArmament" in key:
                    try:
                        deck_count = max(deck_count,
                                         int(value.get("deckPlaceCount") or 0))
                    except (TypeError, ValueError):
                        pass
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 甲板配置读取失败（{ship.game_key}）: {exc}")
        self._deck_config_cache[ship.game_key] = (squadrons, deck_count)
        return squadrons, deck_count

    def aircraft_deck_slots(self, ship: ShipInfo,
                            planes: list[dict] | None = None,
                            max_slots: int = 0) -> list[dict]:
        """按**游戏内口径**排出甲板停机位上的机型顺序（长度 = 实际摆几架）。

        复刻客户端 `AirPlanes.AirplaneUtils.arrangeSquadronsOnDeck` +
        `DeckLaunchpad.Deck.__init__`：

        1. 机队顺序取 `flightControl.squadrons`（辅助机等子类型为 NONE 的排最前）；
        2. 每支机队的「目标架数」= `arrangeSize`（为 -1 时用 `attackerSize`）；
        3. 按 **轮次** 逐架分配，直到用满 `deckPlaceCount`（越靠前的机队在
           最后一轮先拿到余数）；
        4. 停机位是**按机队连续占用**的：第 1 队占 `HP_Deck_00..0N`，第 2 队接着排，
           所以甲板上是「一队一段」，不是几种机型交替。
        """
        if planes is None:
            planes = self._pick_aircraft(ship.game_key, None, True)
        if not planes:
            return []
        squadrons, deck_count = self._ship_deck_config(ship)
        limit = deck_count or 0
        if max_slots:
            limit = min(limit, max_slots) if limit else max_slots

        # 机队 → 机型条目（同一机队名可能映射不到，用 plane_type 直接匹配兜底）
        by_type: dict[str, dict] = {}
        for p in planes:
            by_type.setdefault(p.get("plane_type") or "", p)
        ordered: list[tuple[dict, int]] = []
        used: set[str] = set()
        for name in squadrons:
            ptype = _SQUADRON_TO_PLANE_TYPE.get(name, name)
            plane = by_type.get(ptype)
            if plane is None or plane["plane_id"] in used:
                continue
            used.add(plane["plane_id"])
            ordered.append((plane, _deck_weight(plane)))
        # 快照没列到的机型（如跳跃轰炸机/水雷机）接在后面，仍按目标架数分配
        for p in planes:
            if p["plane_id"] not in used:
                ordered.append((p, _deck_weight(p)))
        if not ordered:
            return []

        # 子类型为 NONE 的机队排在前面（稳定排序，其余保持机队顺序）
        ordered.sort(key=lambda it: 0 if (it[0].get("plane_type") or "") in
                     _DECK_FIRST_PLANE_TYPES else 1)

        # 轮次分配：level 1..max(weight)，每轮按机队顺序各放一架
        counts = [0] * len(ordered)
        total = 0
        top = max(w for _p, w in ordered)
        for level in range(1, top + 1):
            for i, (_plane, weight) in enumerate(ordered):
                if weight < level:
                    continue
                counts[i] += 1
                total += 1
                if limit and total >= limit:
                    return [p for (p, _w), n in zip(ordered, counts) for _ in range(n)]
        return [p for (p, _w), n in zip(ordered, counts) for _ in range(n)]

    def plane_armament(self, plane_id: str, plane_folder: str,
                       extractor=None) -> list[dict]:
        """该机型的**弹药挂载**元数据（几何另行加载）。

        弹药 ID 取 `plane_basic_info.bomb_name`（火箭弹 / 炸弹 / 鱼雷都存这个字段），
        模型目录取该弹药 `entity_snapshots.data_json.model` 的父目录，挂点取机型
        骨架里对应种类的 `HP_Air_rocket_*` / `HP_Air_bomb_*` / `HP_Air_torpedo_*`。

        返回 ``[{label, ammo_id, species, folder, bones: [(bone_name, (4,4))]}]``。
        """
        if not plane_id or not plane_folder:
            return []
        cache_key = (app_ctx.ctx.wows_type, plane_id.upper(), plane_folder)
        cached = self._armament_cache.get(cache_key)
        if cached is not None:
            return cached
        out: list[dict] = []
        try:
            from services.database_service import get_db
            db = get_db(app_ctx.ctx.wows_type)
            if db.exists:
                vc = db.get_latest_version_code() or ""
                row = db._conn.execute(
                    "SELECT bomb_name FROM plane_basic_info "
                    "WHERE version_code=? AND UPPER(plane_id)=? LIMIT 1",
                    (vc, plane_id.upper())).fetchone()
                ammo_id = (row[0] if row else "") or ""
                if ammo_id:
                    spec = db._conn.execute(
                        "SELECT species FROM projectile_basic_info "
                        "WHERE version_code=? AND UPPER(projectile_id)=? LIMIT 1",
                        (vc, ammo_id.upper())).fetchone()
                    species = (spec[0] if spec else "") or ""
                    prefix = _AIR_AMMO_BONE_PREFIX.get(species, "")
                    mrow = db._conn.execute(
                        "SELECT json_extract(data_json,'$.model') FROM entity_snapshots "
                        "WHERE UPPER(entity_id)=? LIMIT 1",
                        (ammo_id.upper(),)).fetchone()
                    folder = self._folder_from_model_path(
                        (mrow[0] if mrow else "") or "")
                    if folder:
                        try:
                            index = self._geometry_folder_index(
                                extractor or self._get_extractor())
                        except Exception:  # noqa: BLE001
                            index = {}
                        if folder not in index:
                            folder = (f"{folder}_proto"
                                      if f"{folder}_proto" in index else "")
                    bones: list[tuple[str, np.ndarray]] = []
                    if folder and prefix:
                        bones = [(n, m) for n, m in sorted(
                            self._skeleton_bones_all(plane_folder).items(),
                            key=lambda kv: _natural_key(kv[0]))
                            if n.startswith(prefix) and m is not None]
                    if folder and bones:
                        out.append({
                            "label": self._ammo_label(db, ammo_id),
                            "ammo_id": ammo_id,
                            "species": species,
                            "folder": folder,
                            "bones": bones,
                        })
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 舰载机弹药解析失败（{plane_id}）: {exc}")
        self._armament_cache[cache_key] = out
        return out

    @staticmethod
    def _ammo_label(db, ammo_id: str) -> str:
        """弹药显示名：`name_mappings`（category='ammo'）优先，回退弹药 ID。"""
        try:
            row = db._conn.execute(
                "SELECT lang_zh FROM name_mappings "
                "WHERE category='ammo' AND UPPER(key_name)=? LIMIT 1",
                (ammo_id.upper(),)).fetchone()
            name = (row[0] if row else "") or ""
        except Exception:  # noqa: BLE001
            name = ""
        return name.strip() or ammo_id

    def load_aircraft(self, ship_id: str, plane_ids: list[str] | None = None,
                      elite: bool = True, display_name: str = "",
                      progress_cb=None,
                      cancel_event: threading.Event | None = None) -> ShipGeometry:
        """只载入舰载机模型（一条横排，便于逐型比对）。

        plane_ids 非空时只载入这些机型（忽略 elite 过滤，允许指定 stock 型号）。
        """
        try:
            extractor = self._get_extractor()
            planes = self._pick_aircraft(ship_id, plane_ids, elite)
            if not planes:
                raise RuntimeError(
                    "该舰没有可显示的舰载机模型（客户端未随包该机型几何）")
            label = display_name or f"{ship_id} 舰载机"
            geom = ShipGeometry(game_key=ship_id, display_name=label,
                                model_folder="Aircraft")
            placed = self._add_aircraft(geom, planes, extractor, over_ship=False,
                                        progress_cb=progress_cb,
                                        cancel_event=cancel_event)
            if not placed:
                raise RuntimeError("舰载机几何解析失败（详见日志）")
            return geom
        finally:
            self._clear_per_load_caches()

    def _pick_aircraft(self, ship_id: str, plane_ids: list[str] | None,
                       elite: bool) -> list[dict]:
        """按机型 ID 过滤；plane_ids 为空时按 elite 口径取「完全体」全部机型。"""
        rows = self.aircraft_for_ship(ship_id, elite=elite and not plane_ids)
        wanted = {str(p).upper() for p in (plane_ids or []) if p}
        if not wanted:
            return rows
        return [r for r in rows if r["plane_id"].upper() in wanted]

    def _add_aircraft(self, geom: ShipGeometry, planes: list[dict], extractor,
                      mount_points: list[tuple[str, np.ndarray]] | None = None,
                      slot_order: list[dict] | None = None,
                      over_ship: bool = False, armament: bool = True,
                      progress_cb=None, progress_base: float = 0.0,
                      progress_span: float = 90.0,
                      cancel_event: threading.Event | None = None) -> int:
        """把舰载机（含弹药）摆进几何，返回成功摆放的**机型数**。

        slot_order 非空且与 mount_points 配套 → 按游戏口径逐点摆放（第 i 个停机位
        放 slot_order[i]；不足的点位留空，与游戏一致）。
        否则 mount_points 非空 → 机型循环填满点位；都不满足 → 整排布局
        （`over_ship=True` 排在船体上方，否则自成一行）。
        armament=True 时把弹药（火箭弹 / 炸弹 / 鱼雷）挂到机型骨架的
        `HP_Air_*` 节点上（每个节点各一份实例）。
        """
        if not planes:
            return 0
        if geom.bounds_min is not None and geom.bounds_max is not None:
            bmin = np.asarray(geom.bounds_min, dtype=np.float32)
            bmax = np.asarray(geom.bounds_max, dtype=np.float32)
        else:
            bmin = np.full(3, np.inf, dtype=np.float32)
            bmax = np.full(3, -np.inf, dtype=np.float32)
        # ── 第一遍：解析几何（贴图/材质占了绝大部分耗时）并量出本地包围盒 ──
        loaded: list[dict] = []
        total = len(planes)
        for i, plane in enumerate(planes):
            self._raise_if_cancelled(cancel_event)
            label = plane.get("display_name") or plane.get("plane_id") or ""
            if progress_cb:
                progress_cb(progress_base + progress_span * i / max(1, total),
                            f"加载舰载机 {label}")
            plane_id = plane.get("plane_id") or ""
            folder = self.plane_model_folder(plane_id, extractor)
            if not folder:
                geom.stats.setdefault("warnings", []).append(
                    f"舰载机 {label}: 客户端未随包该机型几何，已跳过")
                continue
            src = self._load_mount_model(folder, extractor, {}, COMPONENT_AIRCRAFT,
                                         cancel_event=cancel_event)
            if not src or not src["meshes"]:
                continue
            mn = np.full(3, np.inf, dtype=np.float32)
            mx = np.full(3, -np.inf, dtype=np.float32)
            for hm in src["meshes"]:
                if not hm.positions.size:
                    continue
                mn = np.minimum(mn, hm.positions.min(axis=0))
                mx = np.maximum(mx, hm.positions.max(axis=0))
            if not np.isfinite(mn).all():
                continue
            arms: list[dict] = []
            if armament:
                for meta in self.plane_armament(plane_id, folder, extractor):
                    asrc = self._load_mount_model(
                        meta["folder"], extractor, {}, COMPONENT_AIRCRAFT,
                        cancel_event=cancel_event)
                    if not asrc or not asrc["meshes"]:
                        geom.stats.setdefault("warnings", []).append(
                            f"舰载机 {label}: 弹药 {meta['label']} 模型缺失，已跳过")
                        continue
                    arms.append({**meta, "src": asrc,
                                 "rb": self._mount_root_blend(meta["folder"])})
            loaded.append({"plane_id": plane_id, "label": label, "folder": folder,
                           "src": src, "type_label": plane.get("type_label") or "",
                           "mn": mn, "mx": mx, "arms": arms})
        if not loaded:
            geom.stats["aircraft"] = 0
            geom.stats["aircraft_names"] = []
            return 0
        # 同一机型名出现在多个机队（如 BTD 既当轰炸机又当鱼雷机）时用机种区分
        counts: dict[str, int] = {}
        for it in loaded:
            counts[it["label"]] = counts.get(it["label"], 0) + 1
        for it in loaded:
            if counts.get(it["label"], 0) > 1 and it["type_label"]:
                it["label"] = f"{it['label']}（{it['type_label']}）"

        negz = np.diag([1.0, 1.0, -1.0, 1.0]).astype(np.float32)
        plane_groups: dict[str, list] = {}   # 模型目录 → [(label, mtx, armor_mtx)]
        #: (弹药模型目录, 机型名, 弹药名) → [(label, mtx, armor_mtx)]
        #: 按「机型 + 弹药」分开，才能把弹药挂到各自机型的分组下
        ammo_groups: dict[tuple, list] = {}
        srcs: dict[str, dict] = {it["folder"]: it["src"] for it in loaded}
        for it in loaded:
            for arm in it["arms"]:
                srcs[arm["folder"]] = arm["src"]

        def _place(item: dict, base: np.ndarray, pre: np.ndarray | None = None) -> None:
            """按 game 空间挂载矩阵 base（+ 可选渲染空间基准 pre）放置一架及其弹药。

            ⚠️ 飞机**不套** Root_BlendBone：机型几何与自身骨架同向（`HP_Air_enginelight_*`
            就在机头 +Z、螺旋桨也落在模型 +Z），再套挂载用的 rb 修正会把机头拧到机尾
            （BTD/SBU 的 rb 是 Z 镜像）。弹药模型没有 Root_BlendBone（恒等），照旧处理。
            """
            mtx = negz @ base @ negz
            if pre is not None:
                mtx = pre @ mtx
            plane_groups.setdefault(item["folder"], []).append(
                (item["label"], mtx, mtx))
            for arm in item["arms"]:
                for _bone, bone_mat in arm["bones"]:
                    am = negz @ (base @ bone_mat @ arm["rb"]) @ negz
                    if pre is not None:
                        am = pre @ am
                    ammo_groups.setdefault(
                        (arm["folder"], item["label"], arm["label"]), []).append(
                        (arm["label"], am, am))

        if slot_order and mount_points:
            # 游戏口径：第 i 个停机位放第 i 架（同一机型连续占位）
            for idx, (_hp, m_deck) in enumerate(mount_points[:len(slot_order)]):
                self._raise_if_cancelled(cancel_event)
                plane = slot_order[idx]
                item = next((it for it in loaded
                             if it["plane_id"] == plane.get("plane_id")), None)
                if item is not None:
                    _place(item, m_deck)
            instances = len(mount_points[:len(slot_order)])
        elif mount_points and len(mount_points) >= len(loaded):
            # 机型循环填满点位（没有 flightControl / deckPlaceCount 数据时）
            for idx, (_hp, m_deck) in enumerate(mount_points):
                self._raise_if_cancelled(cancel_event)
                _place(loaded[idx % len(loaded)], m_deck)
            instances = len(mount_points)
        else:
            # 回退：整排布局（船上方 / 自成一行，按机身长度对中）
            sizes = [(max(float(it["mx"][0] - it["mn"][0]), 0.5),
                      max(float(it["mx"][2] - it["mn"][2]), 0.5)) for it in loaded]
            gap = 0.25
            span = sum(length * 1.15 for _w, length in sizes) + gap * (len(loaded) - 1)
            z_cursor = -span * 0.5
            if over_ship:
                # 排在桅顶之上：默认镜头是侧视，贴着船壳/甲板会被船体挡住
                y_pos = float(bmax[1]) + 0.35
                x_mid = float(bmin[0] + bmax[0]) * 0.5
            else:
                y_pos = 0.0
                x_mid = 0.0
            for it, (_w, length) in zip(loaded, sizes):
                mat = np.eye(4, dtype=np.float32)
                mat[0, 3] = x_mid - (float(it["mn"][0]) + float(it["mx"][0])) * 0.5
                mat[1, 3] = y_pos - float(it["mn"][1])
                mat[2, 3] = z_cursor - float(it["mn"][2])
                z_cursor += length * 1.15 + gap
                _place(it, np.eye(4, dtype=np.float32), pre=mat)
            instances = len(loaded)

        names: list[str] = []
        for folder, items in plane_groups.items():
            before = len(geom.mounts)
            bmin, bmax = self._emit_instanced_mount(
                geom, srcs[folder], folder, COMPONENT_AIRCRAFT, items, bmin, bmax)
            group = f"{COMPONENT_AIRCRAFT}/{items[0][0]}"
            for mm in geom.mounts[before:]:
                mm.name = items[0][0]
                mm.part_group = group
            if items[0][0] and items[0][0] not in names:
                names.append(items[0][0])
        for (folder, plane_label, ammo_label), items in ammo_groups.items():
            before = len(geom.mounts)
            bmin, bmax = self._emit_instanced_mount(
                geom, srcs[folder], folder, COMPONENT_AIRCRAFT, items, bmin, bmax)
            group = f"{COMPONENT_AIRCRAFT}/{plane_label}/{ammo_label}"
            for mm in geom.mounts[before:]:
                mm.name = ammo_label
                mm.part_group = group
        if np.isfinite(bmin).all():
            geom.bounds_min, geom.bounds_max = bmin, bmax
        self._dedupe_mount_instances(geom)
        geom.stats["aircraft"] = len(plane_groups)
        geom.stats["aircraft_instances"] = instances
        geom.stats["aircraft_ammo"] = len({
            key[0] for key in ammo_groups})
        geom.stats["aircraft_names"] = names
        return len(plane_groups)

    @staticmethod
    def _folder_from_model_path(model_path: str) -> str:
        """`.model` 路径 → 模型目录名（末段）。"""
        parts = [p for p in str(model_path).replace("\\", "/").split("/") if p]
        return parts[-2] if len(parts) >= 2 else ""

    @staticmethod
    def _derived_mount_transform(hp: str, transforms: dict) -> np.ndarray | None:
        """无独立骨架挂点的 HP（如 `HP_JGM_2_HP_JGA_1` 主炮塔上防空炮）
        按最长前缀回退父挂点矩阵（`HP_JGM_2`）；找不到返回 None。"""
        parts = hp.split("_")
        for i in range(len(parts) - 1, 1, -1):
            cand = "_".join(parts[:i])
            if cand in transforms:
                return transforms[cand]
        return None

    def _skeleton_bone_world(self, folder: str, bone_name: str) -> np.ndarray | None:
        """读挂载模型骨架某 bone 的世界矩阵（bind pose，**只从 assets_data.db 读取**）。

        按 folder 缓存整棵骨架的世界矩阵表。"""
        key = f"skelworld:{folder}"
        if key not in self._mount_model_cache:
            world: dict = {}
            try:
                c = self._get_assets_cache()
                world = c.get_skeleton_bones(app_ctx.ctx.bin_folder or "", folder)
            except Exception:  # noqa: BLE001
                world = {}
            self._mount_model_cache[key] = world
        return self._mount_model_cache[key].get(bone_name)

    def _child_mount_transform(self, hp: str, refs: list, transforms: dict) -> np.ndarray | None:
        """引用小零件（如 `HP_JGM_2_HP_JGA_1` 主炮塔上防空炮）的精确挂点：

        = 父挂点矩阵(舰船骨架 HP_JGM_2) × 父模型骨架内子挂点(HP_JGA_1) 的 bind pose 世界矩阵。
        无法解析（找不到父模型/子挂点）返回 None（调用方回退 _derived_mount_transform）。
        """
        if "_HP_" not in hp:
            return None
        parent, child = hp.split("_HP_", 1)
        child = "HP_" + child
        pm = transforms.get(parent)
        if pm is None:
            return None
        parent_folder = None
        for _hp, _comp, _mp, *_ in refs:
            if _hp == parent:
                parent_folder = self._folder_from_model_path(_mp)
                break
        if not parent_folder:
            return None
        child_w = self._skeleton_bone_world(parent_folder, child)
        if child_w is None:
            return None
        return pm @ child_w

    def _ship_snapshot(self, ship: ShipInfo) -> dict:
        """舰船实体 JSON（DB-first：只读主库 entity_snapshots，绝不读 data/split）。

        快照在「加载数据」入库时写入；按 game_key 缓存（同船多次查询复用）。
        数据库无记录返回 {}（装甲厚度/挂载引用为空，舰体仍正常显示）。
        """
        cached = self._ship_snapshot_cache.get(ship.game_key)
        if cached is not None:
            return cached
        data: dict = {}
        try:
            from services.database_service import get_db
            db = get_db(app_ctx.ctx.wows_type)
            if db.exists:
                data = db.load_ship_snapshot(ship.game_key) or {}
        except Exception:  # noqa: BLE001
            data = {}
        self._ship_snapshot_cache[ship.game_key] = data
        return data

    def _load_mount_refs(self, ship: ShipInfo,
                         warnings: list | None = None,
                         skin_nodes: dict | None = None) -> list[tuple[str, str, str, list, list]]:
        """从舰船实体快照收集所有 HP_ 挂载引用：
        [(hp_name, component, model_path, misc_filter, custom_battle)]。

        遍历全部组件分组（不依赖固定键列表），按 base 组件名归类；
        未知组件若含 HP_ + model 挂载引用，记录到 warnings（可见诊断而非静默丢失）。

        misc_filter：该挂点的 `miscFilter` 白名单（MP 节点**全名**；**空列表 =
        空白名单 = 不显示任何**骨架 MP 子设备，对齐游戏 MiscsController）。
        custom_battle：`customMiscs.battle` 预设的 misc 名集合（按 miscName 兜底显示）。
        """
        out: list[tuple[str, str, str, list, list]] = []
        data = self._ship_snapshot(ship)
        if not data:
            return out
        for key, category, group in iter_component_groups(data):
            has_mount = False
            for hp, v in group.items():
                if not hp.startswith("HP_"):
                    continue
                if not isinstance(v, dict):
                    continue
                model = v.get("model")
                if not model:
                    continue
                has_mount = True
                mf = v.get("miscFilter") or []
                if not isinstance(mf, list):
                    mf = []
                cm = v.get("customMiscs") or {}
                if not isinstance(cm, dict):
                    cm = {}
                cb = cm.get("battle") or []
                if not isinstance(cb, list):
                    cb = []
                # 皮肤 nodesConfig 覆盖：替换挂载 model / miscFilter / customMiscs
                if skin_nodes and hp in skin_nodes:
                    ov = skin_nodes[hp]
                    if ov.get("model"):
                        model = ov["model"]
                    if ov.get("miscFilter"):
                        mf = ov["miscFilter"]
                        if not isinstance(mf, list):
                            mf = []
                    if ov.get("customMiscs"):
                        cm = ov["customMiscs"]
                        if not isinstance(cm, dict):
                            cm = {}
                        cb = cm.get("battle") or []
                        if not isinstance(cb, list):
                            cb = []
                out.append((hp, category, str(model),
                            [str(x) for x in mf if isinstance(x, str)],
                            [str(x) for x in cb if isinstance(x, str)]))
            if has_mount and not is_known_component_key(key):
                if warnings is not None:
                    warnings.append(
                        f"组件 {key} 含挂载引用但未被识别，已按「其他」归属加载")
        return out

    # ── assets.bin 骨架挂点 ─────────────────────────────

    def load_assets_bytes(self) -> bytes | None:
        """现场从当前客户端 .pkg 读取 assets.bin 原始字节（3D 查看器骨架挂点权威来源）。

        只使用**当前加载客户端**的 assets.bin，绝不用别的客户端/来源不明的缓存：
        **全内存流转** —— 不读任何既有解包产物（如 data/assets.bin），也不把产物写盘
        供下次复用。失败返回 None（调用方按「无 assets 数据」降级）。
        """
        if not app_ctx.ctx.game_path:
            return None
        try:
            ext = self._get_extractor()
            candidates = [
                e for e in ext.list_files(["content/assets.bin"]) if not e.is_directory
            ]
            if not candidates:
                return None
            entry = candidates[0]
            return ext.pkg_reader.read_file(entry.volume.filename, entry.file_info) or None
        except Exception:  # noqa: BLE001
            return None

    def _get_assets_service(self):
        if self._assets_svc is not None:
            return self._assets_svc
        if self._assets_tried:
            return None
        self._assets_tried = True
        try:
            from uncode_assets.service import AssetsBinService
            data = self.load_assets_bytes()
            if data:
                self._assets_svc = AssetsBinService(
                    assets_bytes=data, wows_type=app_ctx.ctx.wows_type)
        except Exception:  # noqa: BLE001
            self._assets_svc = None
        return self._assets_svc

    def _get_assets_cache(self):
        """AC11: AssetsCacheService 单实例惰性缓存（替代 9 处每次 new 新 sqlite 连接）。

        按服务器分库：切服（Lesta↔WG）后缓存失效重建，避免读到上一服务器的 assets_data.db。
        """
        from app.application import app as app_ctx
        cur = app_ctx.ctx.wows_type
        if self._assets_cache is None or self._assets_cache_wows_type != cur:
            from services.assets_cache_service import AssetsCacheService
            self._assets_cache = AssetsCacheService(wows_type=cur)
            self._assets_cache_wows_type = cur
        return self._assets_cache

    @staticmethod
    def _matrix_to_render(m: list) -> np.ndarray:
        """骨架挂点矩阵（列主序 16 float）→ 行主序 4x4（原始矩阵，不做坐标变换）。

        方向/位置匹配改由 **基于骨骼** 完成（_load_mounts 组合模型 Root_BlendBone
        并用 negz 共轭转渲染空间），这里仅转换矩阵布局。
        """
        from utils.asset_utils import mat_col_to_row_np
        return mat_col_to_row_np(m)

    def _mount_root_blend(self, folder: str) -> np.ndarray:
        """挂载模型骨架的 `Root_BlendBone` 矩阵（静息朝向修正，仅用于**视觉**网格）。

        从 assets_data.db 该模型的 SkeletonPrototype 读取；找不到回退恒等。按 folder 缓存。
        实测值因模型而异（大和主炮塔 JGM178 = diag(1,1,-1,1) Z 镜像，自逆）。
        ⚠️ 装甲几何不使用此修正（装甲已与挂点对齐，见 armor_mtx）。
        """
        key = f"rblend:{folder}"
        cached = self._mount_model_cache.get(key)
        if cached is not None:
            return cached
        # 回退**恒等**：找不到 Root_BlendBone 的模型（多数防空/火控，骨架只有
        # 2-4 bone）几何已含自身朝向，不施加任何补偿（用户要求删除 R180 回退，
        # 否则这些模型整体翻转）
        rb = np.eye(4, dtype=np.float32)
        try:
            c = self._get_assets_cache()
            bones = c.get_skeleton_bones(app_ctx.ctx.bin_folder or "", folder)
            if bones and "Root_BlendBone" in bones:
                rb = bones["Root_BlendBone"]
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ Root_BlendBone 读取失败({folder}): {exc}，已回退恒等矩阵")
        self._mount_model_cache[key] = rb
        return rb

    def _skeleton_bones_all(self, folder: str) -> dict:
        """某模型骨架的**全部骨骼世界矩阵**表（bind pose，只读 assets_data.db）。

        与 `_skeleton_bone_world` 共用 `skelworld:{folder}` 缓存；返回
        {bone_name: (4,4)}（含 MP_/HP_ 挂点节点，供子设备递归放置用）。
        """
        key = f"skelworld:{folder}"
        cached = self._mount_model_cache.get(key)
        if cached is not None:
            return cached
        world: dict = {}
        try:
            world = self._get_assets_cache().get_skeleton_bones(
                app_ctx.ctx.bin_folder or "", folder)
        except Exception:  # noqa: BLE001
            world = {}
        self._mount_model_cache[key] = world
        return world

    def _live_skel_path_index(self) -> dict:
        """实时索引：模型目录 stem → 该目录下**全部** SkeletonPrototype 路径。

        同一模型目录可能有多个骨架文件（舰体主骨架 + 各分段/天线骨架），
        必须全部合并才能得到完整骨骼表。
        """
        if self._live_skel_index is not None:
            return self._live_skel_index
        idx: dict = {}
        try:
            svc = self._get_assets_service()
            if svc is not None:
                for f in svc.vfs.all_files():
                    try:
                        pt = f.prototype_type
                        if pt is None or pt.name != "SkeletonPrototype":
                            continue
                    except Exception:  # noqa: BLE001
                        continue
                    parts = [p for p in f.path.replace("/@", "/").split("/") if p]
                    stem = parts[-2] if len(parts) >= 2 else ""
                    if stem:
                        idx.setdefault(stem, []).append(f.path)
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 实时骨架索引构建失败: {exc}")
        self._live_skel_index = idx
        return idx

    def live_skeleton(self, stem: str) -> dict:
        """**实时从客户端 assets.bin** 读取某模型骨架（bind pose 世界矩阵）。

        返回 {bone_name: (4,4) 行主序}；不读写 assets_data.db。
        合并该模型目录下**全部** SkeletonPrototype（主骨架 + 分段骨架），
        矩阵列主序 → 行主序后按 parent_ids 累积到世界空间。
        无游戏目录 / assets.bin 无该骨架时返回空 dict。
        """
        cached = self._live_skel_cache.get(stem)
        if cached is not None:
            return cached
        out: dict = {}
        try:
            svc = self._get_assets_service()
            paths = self._live_skel_path_index().get(stem) or []
            for path in paths:
                try:
                    sk = svc.decode_skeleton_path(path)
                except Exception:  # noqa: BLE001
                    continue
                names = sk.get("name_ids") or []
                mats = sk.get("matrices") or []
                parents = sk.get("parent_ids") or []
                n = len(names)
                if not n or n != len(mats):
                    continue
                local = [np.array(mats[i], dtype=np.float32).reshape(4, 4).T
                         for i in range(n)]
                world: list = [None] * n
                for i in range(n):
                    p = parents[i] if i < len(parents) else 65535
                    if p >= n or p == i or p == 65535:
                        world[i] = local[i]
                    else:
                        world[i] = (world[p] if world[p] is not None
                                    else np.eye(4, dtype=np.float32)) @ local[i]
                for i, nm in enumerate(names):
                    if i < len(world) and world[i] is not None:
                        out.setdefault(str(nm), world[i])
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 实时骨架读取失败({stem}): {exc}")
        self._live_skel_cache[stem] = out
        return out

    def _mp_model_folder(self, mp_name: str) -> str:
        """MP_ 节点 → 模型目录：WG 用完整 miscName（如 AM003_Fairlead_1），Lesta 用 baseID（AM003）。

        WG 的甲板设备模型目录按 misc 全名命名（wows-toolkit misc_name_from_node：
        去 MP_ 前缀 + 去实例后缀），Lesta 按 baseID（首个字母+数字 token）命名；
        用错则 `misc/{folder}/{folder}.geometry` 找不到 → 甲板设备不显示。
        """
        if app_ctx.ctx.wows_type == "Wargaming":
            return self._misc_name_from_node(mp_name)
        return mp_base_id(mp_name)

    @staticmethod
    def _misc_name_from_node(node_name: str) -> str:
        """MP_ 节点名 → misc 模型名（去 MP_ 前缀 + 尾部实例索引）。

        对齐 wows-toolkit `misc_name_from_node`：去 MP_ 前缀，剥尾部
        `.NNN`（带点三位数）或 `_INDEX_N`（传统索引）后缀。
        例：MP_BM800_Ventilators_mushroom_INDEX_16 → BM800_Ventilators_mushroom
        """
        if not node_name.startswith("MP_"):
            return node_name
        rest = node_name[3:]
        if "." in rest:
            pos = rest.rfind(".")
            tail = rest[pos + 1:]
            if len(tail) == 3 and tail.isdigit():
                return rest[:pos]
        idx = rest.rfind("_INDEX_")
        if idx >= 0:
            return rest[:idx]
        return rest


    def _place_skeleton_mps(self, geom, folder: str, skel_to_ship_game: np.ndarray,
                            model_cache: dict, extractor, armor_thickness: dict,
                            component: str, bmin: np.ndarray, bmax: np.ndarray,
                            depth: int, visited: frozenset,
                            cancel_event: threading.Event | None = None,
                            mp_allow: frozenset | None = None,
                            battle_customs: frozenset | None = None) \
            -> tuple[int, np.ndarray, np.ndarray]:
        """递归放置挂载模型骨架上的 MP 子设备（炮塔测距仪/炮管防空炮/弹药箱等）。

        全库约 1% 的 MP 节点父节点不是 Scene Root，而是挂在炮塔/火控等挂载模型
        自己的骨架里（`Rotate_Y`/`Roll_Back1` 等骨骼下）。这些子设备此前被遗漏。

        参数：
          folder: 当前挂载模型目录（读其骨架的 MP_ 节点）
          skel_to_ship_game: 当前模型**骨架空间 → 舰船游戏空间**矩阵（未 negz 共轭）。
              挂载模型骨架→船 = 其 HP 挂点矩阵 m_raw（几何→骨架 = Root_BlendBone 已约去）。
          component: 归属分类（继承父挂载，如主炮塔；甲板设备为 COMPONENT_DECK）
          visited: 递归路径上已出现的模型目录（防环）
          mp_allow: 当前层 MP 节点白名单（来自挂点 miscFilter；None=不过滤
              （甲板设备/递归子设备），空集合=空白名单=不显示任何节点）。
          battle_customs: customMiscs.battle 预设的 misc 名集合（按 miscName 兜底）。

        变换链（与舰体级 MP 同一规律：几何→自身骨架 = Root_BlendBone）：
          子设备骨架→船 = skel_to_ship_game @ W_sub（MP 节点世界矩阵）
          子设备几何→船（视觉）= 上式 @ rb_sub，再 negz 共轭转渲染空间。
          子设备装甲 = 上式（不乘 rb_sub）再 negz 共轭（装甲已与挂点对齐）。
        返回 (放置数, bmin, bmax)。
        """
        if depth > 3 or folder in visited:
            return 0, bmin, bmax
        bones = self._skeleton_bones_all(folder)
        mp_nodes = {k: v for k, v in bones.items() if k.startswith("MP_")}
        if not mp_nodes:
            return 0, bmin, bmax
        _negz = np.diag([1.0, 1.0, -1.0, 1.0])
        placed = 0
        visited_next = visited | {folder}
        for mp_name, W in mp_nodes.items():
            self._raise_if_cancelled(cancel_event)
            # miscFilter 白名单过滤：仅放置白名单内节点（空白名单 = 不放置任何），
            # 或 miscName 命中 customMiscs.battle 预设的兜底显示
            if mp_allow is not None and mp_name not in mp_allow \
                    and self._misc_name_from_node(mp_name) not in (battle_customs or ()):
                continue
            sub_folder = self._mp_model_folder(mp_name)
            if not sub_folder or sub_folder in visited_next:
                continue
            sub_skel_to_ship = skel_to_ship_game @ W
            rb_sub = self._mount_root_blend(sub_folder)
            mtx = np.ascontiguousarray(
                _negz @ (sub_skel_to_ship @ rb_sub) @ _negz, dtype=np.float32)
            # 装甲用原始变换（不做 Root_BlendBone 修正，同 HP 挂载）
            armor_mtx = np.ascontiguousarray(
                _negz @ sub_skel_to_ship @ _negz, dtype=np.float32)
            if sub_folder not in model_cache:
                model_cache[sub_folder] = self._load_mount_model(
                    sub_folder, extractor, armor_thickness, component,
                    cancel_event=cancel_event)
            src = model_cache[sub_folder]
            if src is None:
                continue
            for hm in src["meshes"]:
                mm = MountMesh(
                    name=mp_name, component=component,
                    positions=hm.positions, normals=hm.normals,
                    uvs=hm.uvs, indices=hm.indices,
                    uv2=hm.uv2, tangents=hm.tangents, binormals=hm.binormals,
                    t4=hm.t4,
                    extra=hm.extra,
                    model_matrix=(armor_mtx if hm.skinned_applied else mtx),
                    texture_dds=hm.texture_dds, texture_path=hm.texture_path,
                    model_folder=sub_folder, vertex_count=hm.vertex_count,
                    mfm_path=hm.mfm_path,
                    is_wire=hm.is_wire,
                    is_crack=hm.is_crack,
                    has_color=hm.has_color,
                    bone_indices=hm.bone_indices, bone_weights=hm.bone_weights,
                    skin_bones=hm.skin_bones, skin_bind=hm.skin_bind,
                    shape_names=hm.shape_names, node_names=hm.node_names,
                    shape_spans=hm.shape_spans,
                    format_name=hm.format_name,
                    instance_labels=[mp_name],
                )
                geom.mounts.append(mm)
                if mm.positions.size:
                    mn, mx = mm.bounds_in_world()
                    bmin = np.minimum(bmin, mn)
                    bmax = np.maximum(bmax, mx)
            for am in src["armor_meshes"]:
                mesh = ArmorMesh(
                    name=am.name, positions=am.positions, normals=am.normals,
                    colors=am.colors, indices=am.indices, triangles=am.triangles,
                    component=component, model_matrix=armor_mtx,
                )
                geom.armor_meshes.append(mesh)
                if mesh.positions.size:
                    mn, mx = mesh.bounds_in_world()
                    bmin = np.minimum(bmin, mn)
                    bmax = np.maximum(bmax, mx)
            placed += 1
            # 子设备自身骨架可能还有 MP（递归，防环）
            sub_n, bmin, bmax = self._place_skeleton_mps(
                geom, sub_folder, sub_skel_to_ship, model_cache, extractor,
                armor_thickness, component, bmin, bmax, depth + 1, visited_next,
                cancel_event=cancel_event)
            placed += sub_n
        return placed, bmin, bmax

    def _load_mount_transforms(self, ship: ShipInfo) -> dict:
        """收集舰体骨架 HP_ 挂点矩阵（**只从 assets_data.db 读取**）。

        返回 {hp_name: (4,4) 行主序渲染空间矩阵}；数据库无数据返回 {}（不读 assets.bin）。
        按 model stem 缓存（姊妹舰/共享船体复用）。
        """
        stem = ship.model_folder
        cached = self._stem_mount_cache.get(stem)
        if cached is not None:
            return cached
        out: dict[str, np.ndarray] = {}
        try:
            c = self._get_assets_cache()
            out = c.get_skeleton_mounts(app_ctx.ctx.bin_folder or "", stem)
        except Exception:  # noqa: BLE001
            out = {}
        self._stem_mount_cache[stem] = out
        return out

    # ── 挂载模型几何/贴图加载 ───────────────────────────

    @staticmethod
    def _murmur3_32(data: bytes, seed: int = 0) -> int:
        """MurmurHash3_x86_32：Korabli 字符串哈希（渲染集 shape 名 ↔ geometry mapping_id）。"""
        from utils.asset_utils import murmur3_32
        return murmur3_32(data, seed)

    def _section_render_sets(self, section_geom_path: str) -> list[dict]:
        """从 assets.bin 提取某分段几何的渲染集（shape → material → mfm）。

        返回 [{shape: 'BowShape.vertices', material: 'TL2_SHIPMAT_PBS_Hull',
               mfm: '...Hull.mfm'}]；按 material 分组后的主渲染集（排除 crack/patch 损伤变体）。

        注意：Korabli ST assets.bin 的 r2p→visual 记录偏移 5510（读错记录），
        这里改为**扫描** visual blob 找 +0x20/+0x60 引用该几何的记录，再解析其
        record-relative OOL 渲染集（起始 +0x40、步长 0x50）。
        """
        cache_key = section_geom_path
        cached = self._visual_rs_cache.get(cache_key)
        if cached is not None:
            return cached
        svc = self._get_assets_service()
        result: list[dict] = []
        if svc is not None:
            try:
                result = self._parse_visual_render_sets(svc, section_geom_path)
            except Exception:  # noqa: BLE001
                result = []
        self._visual_rs_cache[cache_key] = result
        return result

    def _parse_visual_render_sets(self, svc, section_geom_path: str) -> list[dict]:
        from uncode_assets.parser import BLOB_HEADER_SIZE
        db = svc.db
        entry = db.databases[2]   # VisualPrototype blob
        data = entry.data
        if self._assets_self_id_index is None:
            self._assets_self_id_index = db.build_self_id_index()
        idx = self._assets_self_id_index

        def path_of(h):
            if h in (0, 0xFFFFFFFFFFFFFFFF):
                return ''
            i = idx.get(h)
            return db.reconstruct_path(i, idx) if i is not None else ''

        target = section_geom_path.rstrip('/')
        # 1) 一次性索引：geometry 路径 → 引用它的 visual 记录（+0x20 geometry）
        #    ⚠️ 2026-08-19 修正：VisualPrototype item_size=0x40（非 0x80）。
        #    每条记录唯一 geometry（+0x20）+ primitives（+0x28），无 +0x60 第二引用。
        if self._visual_geom_index is None:
            geom_idx: dict = {}
            for ri in range(entry.record_count):
                off = BLOB_HEADER_SIZE + ri * entry.item_size
                if off + 0x40 > len(data):
                    break
                rec = data[off:off + 0x40]
                h = struct.unpack_from('<Q', rec, 0x20)[0]
                if h in idx:
                    gp = db.reconstruct_path(idx[h], idx)
                    geom_idx.setdefault(gp, []).append(ri)
            self._visual_geom_index = geom_idx
        recs = self._visual_geom_index.get(target) or []
        if not recs:
            return []

        # 2) 解析 OOL 渲染集（rel 起、0x50 步长、count 项）：
        #    渲染集结构（0x50 步长）：+0x00 shape.vertices / +0x04 indices /
        #    +0x08 材质名 / +0x20 .mfm 路径 selfId.
        out: dict[str, dict] = {}
        for ri in recs:
            rec_off = BLOB_HEADER_SIZE + ri * entry.item_size
            rec = data[rec_off:rec_off + 0x40]
            cnt = struct.unpack_from('<Q', rec, 0x30)[0]
            rel = struct.unpack_from('<Q', rec, 0x38)[0]
            if not rel or cnt <= 0 or cnt > 500:
                continue
            base = rec_off + rel
            if base + cnt * 0x50 > len(data):
                continue
            for k in range(cnt):
                o = base + k * 0x50
                shape_h = struct.unpack_from('<I', data, o)[0]
                shape = db.strings.get_string_by_id(shape_h) or ''
                if not shape.endswith('.vertices'):
                    continue
                iid = struct.unpack_from('<I', data, o + 4)[0]
                mat_h = struct.unpack_from('<I', data, o + 8)[0]
                mfm_h = struct.unpack_from('<Q', data, o + 0x20)[0]
                sind = db.strings.get_string_by_id(iid) or ''
                mat = db.strings.get_string_by_id(mat_h) or ''
                smfm = path_of(mfm_h)
                # 蒙皮标志 + 调色板节点名（与入库存库逻辑一致）：
                #   +0x0C u8 skinned / +0x0D u8 nodes_count /
                #   +0x28 u64 node_name_ids relptr（item-relative）→ u32 名ID 数组
                skinned = bool(data[o + 0x0C])
                ncnt = data[o + 0x0D]
                nodes: list[str] = []
                if ncnt:
                    nrel = struct.unpack_from('<Q', data, o + 0x28)[0]
                    if nrel:
                        nabs = o + nrel
                        if nabs + ncnt * 4 <= len(data):
                            for j in range(ncnt):
                                nid = struct.unpack_from('<I', data, nabs + j * 4)[0]
                                nm = db.strings.get_string_by_id(nid) or ''
                                if nm:
                                    nodes.append(nm)
                # 仅跳过 crack 损伤与低模 LOD；patch/wire/hide 保留渲染
                damage = ('_crack_' in shape or '_lod' in shape or 'Crack' in mat)
                if shape not in out:
                    out[shape] = {'shape': shape, 'indices': sind,
                                  'material': mat, 'mfm': smfm, 'damage': damage,
                                  'skinned': skinned, 'nodes': nodes}
        return list(out.values())

    def _geometry_folder_index(self, extractor) -> dict:
        """懒构建：{模型目录名: [VfsEntry .geometry]}，一次构建跨船复用。

        `list_files` 对每个模式全树 fnmatch（数万条目×多次）极慢，这里改用
        一次性目录索引做 O(1) 查找。排除 LOD 子目录与 `_lodN` 后缀文件。
        """
        if self._geom_folder_index is not None:
            return self._geom_folder_index
        idx: dict = {}
        try:
            for path, entry in extractor.file_tree.items():
                if entry.is_directory or not path.endswith(".geometry"):
                    continue
                # 排除 LOD 子目录与损伤/残骸变体几何（主模型目录常含 *_dead/_broken.geometry，
                # 不过滤会被当独立网格重复渲染 → 同一挂点出现多个炮塔）
                fname = path.rsplit("/", 1)[-1]
                if "/lods/" in path or "_lod" in fname:
                    continue
                if any(x in fname for x in ("_dead", "_broken", "_destroyed", "_burn")):
                    continue
                parts = path.split("/")
                if len(parts) < 2:
                    continue
                folder = parts[-2]
                idx.setdefault(folder, []).append(entry)
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 几何目录索引构建失败: {exc}")
        self._geom_folder_index = idx
        return idx

    def _load_mount_model(self, folder: str, extractor, armor_thickness: dict,
                          component: str,
                          cancel_event: threading.Event | None = None) -> dict | None:
        """加载一个挂载模型目录的几何+贴图+装甲（本地坐标）。失败返回 None。

        使用目录索引 O(1) 查找；结果按 folder 缓存（跨船复用，多船共享炮塔等）。
        返回 {meshes: [HullMesh...], texture_dds, texture_path, armor_meshes}
        - **按材质拆分成多个 mesh**（每材质分片独立贴图）：挂载模型常含多个
          材质（如雷达 Turret=PBS + Net=GRID、指挥仪玻璃、天线网），合并成单
          网格单贴图会让其他分片 UV 错位 → 贴图错误。
        """
        cached = self._mount_model_cache.get(folder)
        if cached is not None:
            return cached
        entries = self._geometry_folder_index(extractor).get(folder) or []
        if not entries:
            bus.log_message.emit(f"⚠️ 挂载模型 {folder}: 未找到几何文件，该挂载不显示")
            self._mount_model_cache[folder] = None
            return None
        # 蒙皮 bind pose 骨架 stem（舰船模型目录；_apply_skinning 用它查骨骼矩阵）
        self._current_skinning_stem = folder

        all_armor = []
        meshes: list = []
        # 挂载模型也按船体逻辑：渲染集（visual→mfm→贴图）+ LOD/低模/wire 兜底跳过
        mount_rs = self._ship_render_sets(folder)
        # mount_rs 含 damage 标记，但部分 LOD/crack 渲染集不在数据库时用
        # shape_names 表（DB）按名兜底跳过；★ 只从数据库读取，绝不现场读 assets.bin
        sdict = self._shape_names_sdict()
        main_tex = ("", b"")
        first_geom_path = entries[0].path
        for e in entries:
            self._raise_if_cancelled(cancel_event)
            try:
                data = extractor.pkg_reader.read_file(e.volume.filename, e.file_info)
            except Exception as exc:  # noqa: BLE001
                bus.log_message.emit(f"⚠️ 挂载模型读取失败 {e.path}: {exc}")
                continue
            try:
                parsed = parse_geometry(data, file_path=e.path, cancel_event=cancel_event)
            except GeometryError as exc:  # noqa: BLE001
                bus.log_message.emit(f"⚠️ 挂载模型解析失败 {e.path}: {exc}")
                continue
            finally:
                del data
            all_armor.extend(parsed.armor_models)
            if parsed.primitives:
                groups = self._split_primitives_by_material(parsed.primitives, mount_rs, sdict,
                                                            geom_path=e.path)
                for _mat_key, g in groups.items():
                    # 保留所有分组（含 None 组：shape 无渲染集材质时用默认/文件名约定贴图，
                    # 如指挥仪 ControlTowerShape —— 否则指挥仪/雷达等会整组丢失不显示）
                    if not g.get('prims'):
                        continue
                    mat = g.get('material')
                    mfm = g.get('mfm') or ''
                    # 同一形状的蒙皮分片可能用不同骨骼调色板 → 拆成多个网格，
                    # 保证每个网格的顶点组索引只对应自己那份调色板。
                    subs = self._palette_subgroups(g['prims'])
                    shape = (g.get('shape_names') or [''])[0]
                    for si, sub in enumerate(subs, 1):
                        base = f"{folder}|{mat or 'default'}"
                        if shape:
                            base = f"{base}#{shape}"
                        hm = self._merge_hull(base if len(subs) == 1 else f"{base}#bones{si}",
                                              sub,
                                              shape_names=g.get('shape_names', []),
                                              node_names=g.get('node_names', []),
                                              instance_matrices=g.get('instance_matrices') or [])
                        hm.material = mat
                        hm.mfm_path = mfm
                        hm.is_wire = bool(g.get('wire'))
                        hm.is_crack = bool(g.get('crack'))
                        hm.skinned_applied = bool(g.get('skinned_applied'))
                        if mfm:
                            # ★ 只认 mfm 声明的贴图属性（indexed→albedoArray，否则 diffuseMap）；
                            #   未声明颜色贴图 → has_color=False（无色，不按名补全 diffuse）。
                            #   INDEXED 数组不变，继续按老样子参与渲染。
                            _bundle = self._resolve_material_full(mfm, extractor)
                            self._apply_declared_color(hm, _bundle, extractor)
                        else:
                            # 无 mfm 的默认组：取模型自身 mfm 声明的 diffuseMap（只认声明）
                            tex_path, tex_bytes = self._find_model_diffuse(
                                first_geom_path, folder, extractor)
                            hm.texture_path, hm.texture_dds = tex_path, tex_bytes
                            hm.has_color = bool(tex_bytes)
                        meshes.append(hm)
                        if not main_tex[1] and hm.texture_dds:
                            main_tex = (hm.texture_path, hm.texture_dds)

        if not meshes and not all_armor:
            bus.log_message.emit(f"⚠️ 挂载模型 {folder}: 解析后无网格/装甲，该挂载不显示")
            self._mount_model_cache[folder] = None
            return None

        armor_meshes = []
        for am in all_armor:
            mesh = self._build_armor_mesh(am, armor_thickness, component=component)
            if mesh is not None:
                armor_meshes.append(mesh)
        result = {
            "meshes": meshes,
            "texture_dds": main_tex[1], "texture_path": main_tex[0],
            "armor_meshes": armor_meshes,
        }
        self._mount_model_cache[folder] = result
        return result

    def _mfm_index(self) -> dict:
        """懒构建 材质名(去 .mfm) → 完整路径 索引（一次，跨船复用）。"""
        if self._mfm_index_cache is not None:
            return self._mfm_index_cache
        svc = self._get_assets_service()
        idx: dict = {}
        if svc is not None:
            try:
                for f in svc.vfs.all_files():
                    if f.prototype_type is not None \
                            and f.prototype_type.name == "MaterialPrototype" \
                            and f.path.endswith(".mfm"):
                        idx[f.path.rsplit("/", 1)[-1][:-4]] = f.path
            except Exception:  # noqa: BLE001
                idx = {}
        self._mfm_index_cache = idx
        return idx

    def _mfm_diffuse_base(self, stem: str, prefer: tuple[str, ...] = ()) -> str:
        """基于 .mfm 识别贴图（**只从 assets_data.db 读取**）：diffuseMap 原始路径。

        数据由「加载数据」时预提取入库（assets_cache_service.populate）。
        按 stem 前缀匹配材质（排除 _wire/_dead/_blaze 变体），优先 prefer 精确名；
        找不到返回 ""（调用方回退到文件名约定）。
        """
        cached = self._mfm_diffuse_cache.get(stem)
        if cached is not None:
            return cached
        result = ""
        try:
            if self._mfm_textures_db is None:
                c = self._get_assets_cache()
                self._mfm_textures_db = c.get_mfm_textures(
                    app_ctx.ctx.bin_folder or "") or {}
            if self._mfm_textures_db:
                cands = []
                for mfm_path, tex_path in self._mfm_textures_db.items():
                    if not tex_path:
                        continue
                    name = mfm_path.rsplit("/", 1)[-1][:-4]
                    # ★ 只认精确 mfm 名：不再 `startswith(stem + "_")` 前缀补全，
                    #   避免把一个变体(如 _decal_tech/_wire/_alpha)声明的 diffuse 串到主材质。
                    if name == stem or name in prefer:
                        if any(x in name for x in ("_wire", "_dead", "_blaze", "_alpha")):
                            continue
                        # 库存原始路径（含扩展名），渲染分级仍用基础名
                        base = tex_path[:-4] if tex_path.endswith(".dds") else tex_path
                        cands.append((name, base))
                if cands:
                    def _key(item):
                        name, _b = item
                        for i, pref in enumerate(prefer):
                            if name == pref:
                                return (i, 0)
                        return (len(prefer), 1)
                    cands.sort(key=_key)
                    result = cands[0][1]
        except Exception as exc:  # noqa: BLE001
            result = ""
            bus.log_message.emit(f"⚠️ mfm 贴图识别失败({stem}): {exc}")
        self._mfm_diffuse_cache[stem] = result
        return result

    @staticmethod
    def _vfs_entry(extractor, path: str):
        """O(1) 文件树查找（file_tree 是按路径索引的 dict，避免 list_files 全树扫描）。"""
        try:
            return extractor.file_tree.get(path)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _read_vfs(extractor, path: str) -> bytes:
        """按路径读取文件字节；不存在/失败返回 b""。"""
        e = GeometryService._vfs_entry(extractor, path)
        if e is None or e.is_directory or e.file_info is None:
            return b""
        try:
            return extractor.pkg_reader.read_file(e.volume.filename, e.file_info)
        except Exception:  # noqa: BLE001
            return b""

    def _load_texture_tier(self, base: str, extractor) -> tuple[str, bytes]:
        """按 .dd0/.dd1/.dd2/.dds 分级读取贴图（.dd0 最高清），返回 (vfs_path, bytes)。

        ⚠️ 按 base 路径缓存解压字节：共享图集（CIT000_1k_ship_tiles_*.dds 等 20MB+）
        被大量 INDEXED 材质复用，若不缓存则每个 mfm 都重新 Kraken 解压（~30s/个）
        导致加载卡死。缓存只跨同一次 load_ship（_clear_per_load_caches 清理）。
        """
        if base in self._texture_bytes_cache:
            return base + ".dds", self._texture_bytes_cache[base]
        for tier in (".dd0", ".dd1", ".dd2", ".dds"):
            cand = base + tier
            data = GeometryService._read_vfs(extractor, cand)
            if data and data[:4] == b"DDS ":
                # 校验可解析出 mip/层（bc7prep 的 .dd0 若未正确解码会得到空 mip，
                # 上传后是空纹理 → 采样 (0,0,0,1) 黑不透明 → 全黑），回退下一层级
                try:
                    from models.dds_reader import parse_dds
                    d = parse_dds(data)
                    if not (d.mips or d.layers):
                        continue
                except Exception:
                    continue
                # 只缓存非空解压结果（共享图集多为 .dds；.dd0 大文件也缓存）
                if len(data) > 256 * 1024:
                    self._texture_bytes_cache[base] = data
                return cand, data
        return "", b""

    def _find_model_diffuse(self, geometry_path: str, folder: str, extractor) -> tuple[str, bytes]:
        """挂载模型贴图：**只认 .mfm 声明**的 diffuseMap（不再按文件名约定补全）。"""
        # 1) .mfm 识别：{folder}.mfm / {folder}_skinned.mfm → diffuseMap → _a 基础名
        base = self._mfm_diffuse_base(folder, prefer=(folder, f"{folder}_skinned"))
        if base:
            path, data = self._load_texture_tier(base, extractor)
            if data:
                return path, data
        # ★ 不再按文件名约定补全（_a.dd0/_Hull_camo 等）：只认 mfm 声明的 diffuseMap，
        #   缺失就当不存在。下面走渲染集 mfm 兜底（同型号变体共享材质）仍是只认声明。
        # 3) 渲染集 mfm 兜底：同型号变体共享材质（如 JGA181→JGA010、JGA020 无自有时）
        try:
            seen_mfm: set = set()
            mfms: list = []
            for r in self._ship_render_sets(folder).values():
                m = r.get("mfm") or ""
                if not m or m in seen_mfm:
                    continue
                seen_mfm.add(m)
                mfms.append(m)
            # 优先与当前 folder 型号 token 匹配的 mfm：TurretShape 等通用 shape 名的
            # 渲染集只存在于**同型号主炮/主模型**记录里（如 AGS542_5in54_Mark42 副炮
            # 无独立 TurretShape 渲染集，共享 AGM127_5in54_Mark42 主炮的贴图；
            # 若按记录顺序取第一个 mfm 会串到别的型号 → 副炮贴图错误）
            tok = self._model_family_token(folder)
            if tok:
                mfms.sort(key=lambda m: 0 if tok in m else 1)
            for m in mfms:
                p2, d2 = self._resolve_material_texture(m, extractor)
                if d2:
                    return p2, d2
        except Exception:  # noqa: BLE001
            pass
        return "", b""

    @staticmethod
    def _model_family_token(folder: str) -> str:
        """提取型号 token（如 '5in54_Mark42'），用于同型号跨目录贴图共享匹配。

        型号段形如 `数字+字母+数字+_名称`（跳过目录名开头的编号段如 AGS542_）。
        """
        import re
        m = re.search(r"\d+[a-z]+\d+_\w+", folder)
        return m.group(0) if m else ""

    def _find_hull_diffuse(self, ship: ShipInfo, extractor) -> tuple[str, bytes]:
        """舰体贴图：**只认 .mfm 声明**的 diffuseMap（Hull.mfm 权威，不再按文件名约定补全）。

        颜色贴图以 `_a` 后缀为准，优先 `.dd0`（4096×4096 高清 DDS）。
        """
        # 1) .mfm 识别：{stem}_Hull.mfm / {stem}.mfm → diffuseMap（只认声明）
        stem = ship.model_folder
        base = self._mfm_diffuse_base(stem, prefer=(f"{stem}_Hull", stem))
        if base:
            path, data = self._load_texture_tier(base, extractor)
            if data:
                return path, data
        # ★ 不再按文件名约定补全（_Hull_a.dd0/_Hull_camo 等）：只认 mfm 声明的 diffuseMap。
        return "", b""

    @staticmethod
    def _palette_subgroups(prims) -> list[list]:
        """按蒙皮调色板把 primitive 再分组（保序）。

        一个网格只能带**一份** `skin_bones/skin_bind`，而同一材质下常混有调色板
        不同的 shape（如 `TurretShape` 4 骨骼 + `insideShape` 1 骨骼、`Dasha` 的
        手臂/腿各一套骨骼）。合并后顶点组索引会按错误的调色板翻译 → 权重落到
        别的骨骼上。故合并前按调色板名序列拆开，保证每个网格的调色板一致。
        """
        out: dict = {}
        for p in prims:
            key = tuple(getattr(p, "skin_bones", None) or ())
            out.setdefault(key, []).append(p)
        return list(out.values())

    def _split_primitives_by_material(self, primitives, global_rs: dict,
                                      sdict: dict | None = None,
                                      geom_path: str | None = None,
                                      instancing: bool = False) -> dict:
        """按渲染集把 primitives 分组：{分组键: {material, mfm, prims, crack, wire}}。

        - 用 murmur3(shape.vertices) == primitive.mapping_id 连接渲染集与几何
        - **一个形状 = 一个分组 = 一个网格**（同材质的不同 shape 也**不合并**，
          这样部件树里能逐形状单独开关、也能单独导出）
        - **damage/crack 渲染集**（crack/patch 等损伤网格）保留到 crack 组
          （查看器默认不显示，GLB 导出保留用；带 crack mfm）
        - LOD 低模仍跳过（不同 LOD 级，非 crack）
        - 匹配到材质的按材质分组；未匹配的归 None（用舰体默认贴图）
        - sdict 兜底：无渲染集匹配的 primitive 用字符串表反查 shape 名，
          LOD 低模跳过；`_crack_`/Crack 名归 crack 组
        """
        mat_by_mid: dict = {}
        damage_mids: set = set()
        norm_to_rs: dict = {}   # 归一化 shape stem → 渲染集（模糊兜底：处理视觉/几何笔误）
        rs_by_mid: dict = {}    # 任意一个 entry（按 mid 兜底）
        rs_by_gp_mid: dict = {} # (geom_path, mid) → 分段精确（刚性绑定用）
        for key, rs in global_rs.items():
            mid = key[1] if isinstance(key, tuple) else key
            mat_by_mid[mid] = (rs.get('material') or '', rs.get('mfm') or '')
            rs_by_mid.setdefault(mid, rs)
            if isinstance(key, tuple):
                rs_by_gp_mid[key] = rs
            if rs.get('damage'):
                damage_mids.add(mid)
                continue
            nk = GeometryService._norm_shape_stem(rs.get('shape') or '')
            if nk and nk not in norm_to_rs:
                norm_to_rs[nk] = rs

        def _rs_for(mid: int):
            """优先当前几何分段的渲染集条目（保留各自骨骼节点），否则任一兜底。"""
            if geom_path:
                rs = rs_by_gp_mid.get((geom_path, mid))
                if rs is not None:
                    return rs
            return rs_by_mid.get(mid)

        def _annotate(p) -> None:
            """写入该 primitive 的 .visual 形状名与绑定节点名（GLB 导出命名用）。

            只在这里做一次：后续所有分支（蒙皮/实例化/克隆）都直接读这两个字段。
            """
            if getattr(p, "shape_name", ""):
                return
            if sdict is not None:
                p.shape_name = GeometryService._norm_shape_stem(
                    sdict.get(p.mapping_id) or "")
            rs = _rs_for(p.mapping_id) or {}
            nodes = rs.get('nodes') or []
            if nodes:
                p.node_name = str(nodes[0])

        groups: dict = {}

        def _new_group(mat: str, mfm: str, damage: bool = False) -> dict:
            return {'material': mat, 'mfm': mfm, 'prims': [],
                    'shape_names': [], 'node_names': [], 'damage': damage,
                    'crack': bool(damage),
                    'wire': mat in ('__wire__', 'WIRE')}

        def _gkey(kind: str, mat: str, mid: int) -> tuple:
            """分组键：**每个形状（mapping_id）单独一组**，同材质也不合并。

            ★ 同一材质的多个 shape 曾经被合并成一个网格（少几次 draw call），但那样
            部件树里一行会装好几个形状、无法单独开关某一块；这里按
            (材质, 形状) 分组，一个形状 = 一个网格。
            """
            return (kind, mat, int(mid))

        def _crack_group(mat: str, mfm: str, mid: int) -> dict:
            """damage/crack 网格组（按 (材质, 形状) 分键）。"""
            return groups.setdefault(_gkey('__crack__', mat, mid),
                                     _new_group(mat, mfm, damage=True))

        def _add_names(g: dict, p, rs=None) -> None:
            """收集该 primitive 的形状名（sdict 反查）与**全部**骨骼节点名到分组，供调试标签用。"""
            if sdict is not None:
                _sn = sdict.get(p.mapping_id) or ''
                if _sn and _sn not in g['shape_names']:
                    g['shape_names'].append(_sn)
            nodes = (rs or {}).get('nodes') or []
            for _nn in nodes:
                if _nn and _nn not in g['node_names']:
                    g['node_names'].append(_nn)

        for p in primitives:
            _annotate(p)
            if p.mapping_id in damage_mids:
                # 损伤网格：DB 把 LOD 与真 crack 都标 damage=1，按 shape 名区分——
                # `_lod` 低模跳过（非 crack）；保留真 crack（`_crack_`/Crack 名或
                # crack 材质变体，如 BowShape 的 crack 渲染集）到 __crack__ 组
                _rs = _rs_for(p.mapping_id) or {}
                _sname = (_rs.get('shape') or '')
                if '_lod' in _sname.lower():
                    continue
                mat, mfm = mat_by_mid.get(p.mapping_id, ('', ''))
                _crack_group(mat, mfm, p.mapping_id)['prims'].append(p)
                continue
            entry = mat_by_mid.get(p.mapping_id)
            if entry is None:
                # 无渲染集匹配：字符串表反查 shape 名，LOD 低模跳过；crack 名保留
                if sdict is not None:
                    _name = sdict.get(p.mapping_id) or ''
                    if '_lod' in _name:
                        continue
                    if '_crack_' in _name or 'Crack' in _name:
                        _crack_group('', '', p.mapping_id)['prims'].append(p)
                        continue
                    # 模糊兜底：归一化 shape 名匹配渲染集（游戏数据笔误，
                    # 如 JGA180 视觉写 TurretShapeff.vertices、几何是 TurretShape.vertices）
                    if _name:
                        fuz = norm_to_rs.get(GeometryService._norm_shape_stem(_name))
                        if fuz is not None:
                            mat = fuz.get('material') or ''
                            mfm = fuz.get('mfm') or ''
                            g = groups.setdefault(_gkey('', mat, p.mapping_id),
                                                  _new_group(mat, mfm))
                            applied = self._apply_skinning(p, fuz)
                            if applied:
                                g['prims'].append(p)
                                g['skinned_applied'] = True
                                _add_names(g, p, fuz)
                            elif instancing:
                                bake, instmats = self._rigid_instance_matrices(p, fuz)
                                if instmats:
                                    ig = groups.setdefault(
                                        _gkey('__inst__', mat, p.mapping_id),
                                        _new_group(mat, mfm))
                                    ig['prims'].append(p)
                                    ig['instance_matrices'] = instmats
                                    ig['skinned_applied'] = True
                                    _add_names(ig, p, fuz)
                                elif bake is not None:
                                    self._bake_rigid(p, bake)
                                    g['prims'].append(p)
                                    g['skinned_applied'] = True
                                    _add_names(g, p, fuz)
                                else:
                                    g['prims'].append(p)
                                    _add_names(g, p, fuz)
                            else:
                                clones = self._apply_rigid_multi(p, fuz)
                                if clones:
                                    g['prims'].extend(clones)
                                    g['skinned_applied'] = True
                                else:
                                    g['prims'].append(p)
                                _add_names(g, p, fuz)
                            continue
                groups.setdefault(_gkey('', None, p.mapping_id),
                                  _new_group(None, ''))['prims'].append(p)
            else:
                mat, mfm = entry
                rs = _rs_for(p.mapping_id)
                applied = self._apply_skinning(p, rs)
                g = groups.setdefault(_gkey('', mat, p.mapping_id), _new_group(mat, mfm))
                if applied:
                    g['prims'].append(p)
                    g['skinned_applied'] = True
                else:
                    if instancing:
                        # 只存各节点坐标：网格一份原始几何，渲染时逐节点各画一次
                        bake, instmats = self._rigid_instance_matrices(p, rs)
                        if instmats:
                            ig = groups.setdefault(
                                _gkey('__inst__', mat, p.mapping_id), _new_group(mat, mfm))
                            ig['prims'].append(p)
                            ig['instance_matrices'] = instmats
                            ig['skinned_applied'] = True
                            _add_names(ig, p, rs)
                        elif bake is not None:
                            self._bake_rigid(p, bake)
                            g['prims'].append(p)
                            g['skinned_applied'] = True
                            _add_names(g, p, rs)
                        else:
                            g['prims'].append(p)
                            _add_names(g, p, rs)
                    else:
                        # 非蒙皮：按绑定节点实例化（同一 shape 可绑多节点 → 左右舷多实例）
                        clones = self._apply_rigid_multi(p, rs)
                        if clones:
                            g['prims'].extend(clones)
                            g['skinned_applied'] = True
                        else:
                            g['prims'].append(p)
                        _add_names(g, p, rs)
        return groups

    @staticmethod
    def _norm_shape_stem(name: str) -> str:
        """归一化 shape 名（仅去 .vertices 后缀；**不再剥尾部重复字母**）。

        ⚠️ 旧实现会把 TurretShapeff → TurretShape（剥 ff），导致 JGA180 的 TurretShape
        网格在渲染集里模糊匹配到 JGA181 的 TurretShapeff 行，错用 JGA010 贴图。
        实证 PT 26.9：TurretShapeff 是 JGA181.geometry 的真实网格名（mapping_id
        0xb6f4c31d），TurretShape 是 JGA180 的真实网格名（0x03432c0c）——二者是
        不同网格，必须严格区分，不得归并。模糊兜底保留（去后缀后同名才匹配），
        仅处理真正的大小写/后缀笔误。
        """
        return name[:-len('.vertices')] if name.endswith('.vertices') else name

    def _strings_dict(self, db) -> dict:
        """字符串表 → {hash: name} Python dict（一次构建，O(1) 查询）。

        assets.bin 的 StringsSection 是哈希表（offsetsMap），get_string_by_id 每次
        线性探测较慢；构建全局渲染集索引时调用数百万次，改为先转成 Python dict。
        """
        if self._strings_dict_cache is not None:
            return self._strings_dict_cache
        from utils.asset_utils import build_strings_dict
        self._strings_dict_cache = build_strings_dict(db)
        return self._strings_dict_cache

    def _shape_names_sdict(self) -> dict:
        """渲染 shape 名哈希表 {hash32: name}（**只从 assets_data.db 读取**）。

        populate 时把 assets.bin 字符串表里 *.vertices 的名字哈希写入 shape_names 表；
        显示时 _split_primitives_by_material 用它按名跳过缺失渲染集的 LOD/crack 低模。
        数据库缺失/异常返回空 dict（= 不兜底），**绝不现场读 assets.bin**。
        """
        if self._shape_names_tried:
            return self._shape_names_cache or {}
        self._shape_names_tried = True
        out: dict = {}
        try:
            c = self._get_assets_cache()
            out = c.get_shape_names(app_ctx.ctx.bin_folder or "") or {}
        except Exception as exc:  # noqa: BLE001
            out = {}
            bus.log_message.emit(f"⚠️ shape_names 数据读取失败: {exc}")
        self._shape_names_cache = out
        return out

    def _ensure_visual_geom_index(self):
        """构建 {geometry 路径: [引用它的 visual 记录索引]} 全局索引（一次，跨船复用）。"""
        if self._visual_geom_index is not None:
            return
        self._visual_geom_index = {}
        svc = self._get_assets_service()
        if svc is None:
            return
        try:
            import struct as _s
            from uncode_assets.parser import BLOB_HEADER_SIZE
            from uncode_assets.types import type_from_magic
            db = svc.db
            idx = db.build_self_id_index()
            vis = next((b for b in db.databases if (lambda t: t and t.name == 'VisualPrototype')(
                type_from_magic(b.prototype_magic))), None)
            if vis is None:
                return
            data = vis.data
            isize = vis.item_size
            geom_idx: dict = {}
            for ri in range(vis.record_count):
                off = BLOB_HEADER_SIZE + ri * isize
                if off + 0x40 > len(data):
                    break
                rec = data[off:off + 0x40]
                h = _s.unpack_from('<Q', rec, 0x20)[0]
                if h in idx:
                    gp = db.reconstruct_path(idx[h], idx)
                    geom_idx.setdefault(gp, []).append(ri)
            self._visual_geom_index = geom_idx
        except Exception:  # noqa: BLE001
            self._visual_geom_index = {}

    def _ship_render_sets(self, model_folder: str) -> dict:
        """该船全部记录的渲染集索引（**只从 assets_data.db 读取**）。

        {murmur3(shape.vertices): {shape, material, mfm, damage, skinned, nodes}}。
        数据由「加载数据」时预提取入库（render_sets 表，含整合模型共享记录）；
        数据库缺失时返回空（不再从任何 assets.bin 现场扫描）。
        """
        key = f"ship_rs:{model_folder}"
        cached = self._visual_rs_cache.get(key)
        if cached is not None:
            return cached
        idx: dict = {}
        try:
            c = self._get_assets_cache()
            ext = self._get_extractor()
            entries = self._geometry_folder_index(ext).get(model_folder) or []
            if entries:
                paths = [e.path for e in entries]
                rows = c.get_render_sets(app_ctx.ctx.bin_folder or "", paths)
                for r in rows:
                    mid = self._murmur3_32(r["shape"].encode())
                    mat, mfm, damage = r["material"], r["mfm"], r["damage"]
                    entry = {'shape': r["shape"], 'material': mat, 'mfm': mfm,
                             'damage': damage, 'skinned': r.get('skinned', False),
                             'nodes': r.get('nodes') or []}
                    # ★ 按 (geom_path, mid) 索引：同一 shape 名可能出现在多个几何分段
                    #   且各自绑定不同骨骼节点（如 BIA454_Bollard_bigShape 在 MidBack 绑
                    #   _6、MidFront 绑 _0），必须保留各分段的节点，否则只渲染一个。
                    gp = r.get('geom_path') or ''
                    key = (gp, mid)
                    if key in idx:
                        # 跨模型同名 shape：优先当前模型自己的 mfm
                        if mfm and model_folder in mfm:
                            idx[key] = entry
                        continue
                    idx[key] = entry
        except Exception as exc:  # noqa: BLE001
            idx = {}
            bus.log_message.emit(f"⚠️ 渲染集数据读取失败({model_folder}): {exc}，已回退默认贴图")
        self._visual_rs_cache[key] = idx
        return idx

    def _apply_declared_color(self, hm, bundle: dict, extractor):
        """按 .mfm **声明的贴图属性**设置 mesh 颜色贴图（只认声明，不按名补全）。

        - indexed：用 albedoArray（分块图集）
        - 标准：用 diffuseMap
        - 都没声明：has_color=False、texture_dds=None（无色 → 按透明/不参与颜色计算处理）

        bundle 为空（mfm 不在库/解析失败）同样按无色处理，绝不按文件名补全。
        """
        texs = (bundle or {}).get('textures') or {}
        hm.tech_family = (bundle or {}).get('tech_family', 'pbs')
        hm.material_textures = texs
        hm.indexed_params = (bundle or {}).get('indexed_params')
        if hm.tech_family == 'indexed' and 'albedoArray' in texs:
            hm.texture_path, hm.texture_dds = texs['albedoArray']
        elif 'diffuseMap' in texs:
            hm.texture_path, hm.texture_dds = texs['diffuseMap']
        # meshdecal 的 albedo（SHIP_MESHDECAL_ALBEDO_*）用 g_albedoMap：
        # 仍是该材质的颜色贴图（alpha 遮罩），应参与渲染，不能当无色 overlay。
        elif 'g_albedoMap' in texs:
            hm.texture_path, hm.texture_dds = texs['g_albedoMap']
        else:
            # ★ 只认 mfm 声明：没声明颜色贴图就当不存在，不再按名/前缀猜 diffuse
            hm.texture_path, hm.texture_dds = "", None
        hm.has_color = bool(hm.texture_dds)

    def _resolve_material_texture(self, mfm_path: str, extractor) -> tuple[str, bytes]:
        """材质 .mfm 声明的 diffuseMap 贴图（只认 mfm 里声明的属性；未声明 → 不存在）。

        绝不再按 mfm 文件名/前缀自动补全（旧版 _mfm_diffuse_base 前缀匹配会把
        无颜色贴花/变体的 diffuse 串到别的材质，indexed 也受影响）。找不到返回 ("", b"")。
        """
        if not mfm_path or not mfm_path.endswith('.mfm'):
            return "", b""
        cached = self._material_texture_cache.get(mfm_path)
        if cached is not None:
            return cached
        result = ("", b"")
        try:
            bundle = self._resolve_material_full(mfm_path, extractor)
            result = (bundle.get('textures') or {}).get('diffuseMap', ("", b""))
        except Exception:  # noqa: BLE001
            result = ("", b"")
        self._material_texture_cache[mfm_path] = result
        return result

    # ── 材质技术族 + INDEXED 分块渲染 ───────────────────

    @staticmethod
    def _material_family(shader_id: str) -> str:
        """shader_id（0xHHHHLLLL）高 16 位 → 技术族。

        INDEXED 分块(0x0009, ship_material_indexed.fx) / 标准 ship PBS(0x0005,
        PBS_ship_camo*.fx) / 其他。
        """
        from utils.asset_utils import material_family
        return material_family(shader_id)

    def _resolve_material_full(self, mfm_path: str, extractor) -> dict:
        """完整解析材质渲染信息：技术族 + fx + 贴图集 + INDEXED 参数。

        - shader_id / material_hash / fx_path / textures / indexed：来自
          assets_data.db 的 material_full 表（「加载数据」时预提取入库；fx_path
          由 uncode_assets.mfm_fx 从 material_hash 解析）
        - tech_family：由 fx_path 判定；fx_path 缺失时才退回 shader_id 高 16 位族
        - textures: {贴图键: (vfs_path, bytes)}（diffuseMap/albedoArray/materialIdMap/artMap/...）
        - indexed_params: {arrays: {名: (N,4)f32}, grid:(rows,cols), offset:(x,y)}
        """
        if not mfm_path or not mfm_path.endswith(".mfm"):
            return {}
        cached = self._material_full_cache.get(mfm_path)
        if cached is not None:
            return cached
        result: dict = {}
        try:
            c = self._get_assets_cache()
            info = c.get_material_full(app_ctx.ctx.bin_folder or "", mfm_path)
            if info:
                sid = info.get("shader_id") or "0x0"
                mh = info.get("material_hash") or ""
                # fx 路径入库时由 uncode_assets.mfm_fx 解析（material_hash = fx 资源
                # selfId），随客户端更新；不依赖任何固定映射表。
                fx_path = info.get("fx_path") or ""
                family = fx_tech_family(fx_path, sid)
                # 贴图属性 → 实时从客户端 pkg 解包字节（.dds/.dd0 分级）
                textures: dict = {}
                for name, vp in (info.get("textures") or {}).items():
                    if not vp:
                        continue
                    base = vp[:-4] if vp.endswith(".dds") else vp
                    tp, td = self._load_texture_tier(base, extractor)
                    if td:
                        textures[name] = (tp, td)
                result = {"tech_family": family, "shader_id": sid,
                          "material_hash": mh, "fx_path": fx_path,
                          "textures": textures}
                # INDEXED 分块参数（material_full.indexed 已含 vec4 数组）
                indexed = info.get("indexed") or {}
                if indexed:
                    try:
                        arrs = {k: np.array(v, dtype=np.float32) for k, v in indexed.items()}
                        # 洋红占位 artMap = 缺失/无 camo：把艺术涂装 BaseStrength 置 0，
                        # 否则占位洋红会被满强度混入 → 雷达/炮塔粉红（CIA000_instances_atlas 实测）。
                        art_tx = textures.get("artMap")
                        if art_tx and _is_magenta_placeholder(art_tx[1]):
                            a_arr = arrs.get("artStrengthMatIdArr")
                            if a_arr is not None and a_arr.ndim == 2 and a_arr.shape[1] >= 1:
                                a_arr[:, 0] = 0.0
                        params: dict = {"arrays": arrs}
                        off = arrs.get("offsetScaleMatIdArr")
                        if off is not None and len(off):
                            params["offset"] = (float(off[0, 0]), float(off[0, 1]))
                            params["grid"] = (int(round(off[0, 2])), int(round(off[0, 3])))
                        result["indexed_params"] = params
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as exc:  # noqa: BLE001
            result = {}
            bus.log_message.emit(f"⚠️ 材质数据读取失败({mfm_path}): {exc}")
        self._material_full_cache[mfm_path] = result
        return result

    # ── 实时材质（assets.bin，独立模型文件查看器）──────────

    def _load_texture_tier_live(self, base: str, extractor) -> tuple[str, bytes]:
        """按 .dd0/.dd1/.dd2/.dds 分级读取贴图，**跨模型复用**缓存。

        与 `_load_texture_tier` 的区别：后者只在单次 load_ship 内有效
        （`_clear_per_load_caches` 会清空）；独立模型查看器连续切换模型时，
        共享图集（CIT000_1k_ship_tiles_* 等 20MB+）需要跨次复用，否则每次
        重新解压（数十秒）。总量超过 `_LIVE_TEXTURE_CACHE_LIMIT` 时按插入
        顺序淘汰最早的贴图。
        """
        if base in self._live_texture_cache:
            return base + ".dds", self._live_texture_cache[base]
        path, data = self._load_texture_tier(base, extractor)
        if data:
            self._live_texture_cache[base] = data
            self._live_texture_bytes_total += len(data)
            while (self._live_texture_bytes_total > self._LIVE_TEXTURE_CACHE_LIMIT
                   and len(self._live_texture_cache) > 1):
                old_key = next(iter(self._live_texture_cache))
                old = self._live_texture_cache.pop(old_key)
                self._live_texture_bytes_total -= len(old)
        return path, data

    def resolve_material_live(self, mfm_path: str, extractor=None) -> dict:
        """实时从客户端 assets.bin 解析 .mfm 材质（**不读 assets_data.db**）。

        独立模型文件查看器用：按需解码 MaterialPrototype → 贴图属性路径 →
        从 pkg 读贴图字节（.dd0/.dd1/.dd2/.dds 分级）。结果按 mfm 路径缓存。

        返回 ``{tech_family, shader_id, material_hash, fx_path,
                textures: {属性名: (vfs_path, bytes)},
                indexed_params: {arrays, grid, offset},
                emissive_power}``；无法解析返回 ``{}``。
        """
        if not mfm_path or not mfm_path.endswith(".mfm"):
            return {}
        cached = self._live_material_cache.get(mfm_path)
        if cached is not None:
            return cached
        result: dict = {}
        try:
            svc = self._get_assets_service()
            if svc is None:
                self._live_material_cache[mfm_path] = result
                return result
            decoded = svc.decode_material_by_path(mfm_path)
            sid = decoded.get("shader_id") or "0x0"
            mh = decoded.get("material_hash") or ""
            from uncode_assets.mfm_fx import resolve_fx_path
            fx_path = resolve_fx_path(getattr(svc, "db", None), mh)
            family = (fx_tech_family(fx_path, sid)
                      if mh else self._material_family(sid))
            ext = extractor if extractor is not None else self._get_extractor()
            textures: dict = {}
            vec4s: dict = {}
            emissive = None
            for prop in decoded.get("properties") or []:
                name = prop.get("name") or ""
                if prop.get("type") == "texture":
                    vp = prop.get("value_path") or ""
                    # 反查失败会返回 "0x...." 占位 → 跳过（绝不按名补全）
                    if not vp or vp.startswith("0x"):
                        continue
                    base = vp[:-4] if vp.endswith(".dds") else vp
                    tp, td = self._load_texture_tier_live(base, ext)
                    if td:
                        textures[name] = (tp, td)
                elif name == "emissivePower":
                    val = prop.get("value")
                    if isinstance(val, (int, float)):
                        emissive = float(val)
                arr = prop.get("array")
                if arr and prop.get("type") == "vec4":
                    vec4s[name] = np.asarray(arr, dtype=np.float32)
            params: dict | None = None
            if vec4s:
                params = {"arrays": vec4s}
                off = vec4s.get("offsetScaleMatIdArr")
                if off is not None and off.ndim == 2 and off.shape[1] >= 4:
                    params["offset"] = (float(off[0, 0]), float(off[0, 1]))
                    params["grid"] = (int(round(off[0, 2])), int(round(off[0, 3])))
                # 洋红占位 artMap = 缺失/无 camo：BaseStrength 置 0（与入库路径一致）
                art_tx = textures.get("artMap")
                if art_tx and _is_magenta_placeholder(art_tx[1]):
                    a_arr = vec4s.get("artStrengthMatIdArr")
                    if a_arr is not None and a_arr.ndim == 2 and a_arr.shape[1] >= 1:
                        a_arr = a_arr.copy()
                        a_arr[:, 0] = 0.0
                        vec4s["artStrengthMatIdArr"] = a_arr
            result = {"tech_family": family, "shader_id": sid,
                      "material_hash": mh, "fx_path": fx_path,
                      "textures": textures}
            if params is not None:
                result["indexed_params"] = params
            if emissive is not None:
                result["emissive_power"] = emissive
        except Exception as exc:  # noqa: BLE001
            result = {}
            bus.log_message.emit(f"⚠️ 实时材质解析失败({mfm_path}): {exc}")
        self._live_material_cache[mfm_path] = result
        return result

    def apply_live_material(self, hm, mfm_path: str, extractor=None) -> bool:
        """把实时解析的材质装配到一个 HullMesh（独立模型查看器用）。

        返回该网格是否有颜色贴图（False = 只有法线/参数，按叠加层处理）。
        """
        bundle = self.resolve_material_live(mfm_path, extractor)
        if not bundle:
            return False
        ext = extractor if extractor is not None else self._get_extractor()
        self._apply_declared_color(hm, bundle, ext)
        if bundle.get("emissive_power") is not None:
            hm.emissive_power = float(bundle["emissive_power"])
        return bool(hm.has_color)

    def release_live_material_caches(self) -> None:
        """释放实时骨架/材质/贴图缓存（独立模型查看器关闭时调用）。"""
        self._live_material_cache.clear()
        self._live_texture_cache.clear()
        self._live_texture_bytes_total = 0
        self._live_skel_cache.clear()

    def _skeleton_bones(self, stem: str) -> dict:
        """某模型骨架全部骨骼世界矩阵 {bone_name: (4,4)}（DB 读取，跨船缓存）。"""
        cached = self._skeleton_bones_cache.get(stem)
        if cached is not None:
            return cached
        out: dict = {}
        try:
            c = self._get_assets_cache()
            out = c.get_skeleton_bones(app_ctx.ctx.bin_folder or "", stem) or {}
        except Exception:  # noqa: BLE001
            out = {}
        self._skeleton_bones_cache[stem] = out
        return out

    def _apply_skinning(self, prim, rs: dict | None) -> bool:
        """对蒙皮图元施加 bind pose 混合（原地修改 positions/normals）。

        返回是否**实际变换了顶点**（True → Root_BlendBone 已烘焙进几何，
        挂载矩阵不得再乘 rb，否则双重镜像导致朝向翻转）。

        背景（PASA111 实证）：Korabli 的蒙皮网格（如 Bow_Antenna / Bow_Antenna_wire，
        材质 *_skinned）顶点存于 **BlendBone 局部帧**，渲染集调色板节点（*_BlendBone /
        Root_BlendBone）的 bind pose 世界矩阵多为 **原点 Z 镜像 diag(1,1,-1)**（det=-1）。
        游戏引擎按权重混合这些矩阵把顶点摆到舰船空间；我们此前直接渲染原始坐标，
        导致 Z 镜像骨骼的网格整体前后（艏艉）翻转 —— 即用户报告的 180° 朝向错误。

        修正：按渲染集调色板 + 顶点骨骼索引/权重做标准线性混合蒙皮：
            p' = Σ_j w_j · (R_j · p + t_j)
        顶点组索引 = 调色板 slot × 3（Korabli 实测）；iiiww 的 8B 布局为
        ``u8 idx[3] + 2B pad + u8 w[2] + 1B pad``：i0↔w0、i1↔w1，
        第三个顶点组权重 = 1-w0-w1（解析层已转换为 4 列）。

        - 调色板缺失 / 骨架缺失 / 全部骨骼为恒等 → 不修改（保持原样，安全回退）。
        - 法线用旋转部分（忽略平移）混合后归一化。
        - 反射骨骼（det=-1）会翻转三角形绕序，但渲染器不启用背面剔除，无碍。
        """
        if prim is None or not prim.is_skinned:
            return False
        if prim.bone_indices is None or prim.bone_weights is None:
            return False
        if rs is None or not rs.get('skinned'):
            return False
        palette = rs.get('nodes') or []
        if not palette:
            return False
        # 骨架 stem：渲染集 shape 名 → 模型目录（如 Bow_AntennaShape → ASA031_...）
        # 用当前舰船 model_folder 的骨架（调色板节点名在舰船骨架里）
        stem = getattr(self, '_current_skinning_stem', None)
        if not stem:
            return False
        bones = self._skeleton_bones(stem)
        if not bones:
            return False
        # 收集调色板骨骼世界矩阵（缺失的跳过）
        mats: list[np.ndarray | None] = []
        any_non_identity = False
        for nm in palette:
            m = bones.get(nm)
            mats.append(m)
            if m is not None and not np.allclose(m, np.eye(4), atol=1e-4):
                any_non_identity = True
        if not any_non_identity:
            # 骨骼全为恒等：无需变换顶点，但仍保留 skin 数据（供 GLB 导出 skin）
            prim.skin_bones = list(palette)
            prim.skin_bind = mats
            return False

        idx = prim.bone_indices  # (N,4) uint8
        wts = prim.bone_weights  # (N,4) float32
        pos = prim.positions
        nrm = prim.normals
        n = pos.shape[0]
        # 顶点索引 → 调色板 slot（Korabli：slot × 3）
        slots = (idx.astype(np.int32) // 3)
        # 越界 slot 置 -1（权重归零，不参与混合）
        valid = slots < len(mats)
        slots = np.where(valid, slots, -1)

        new_pos = np.zeros_like(pos, dtype=np.float64)
        new_nrm = np.zeros_like(nrm, dtype=np.float64)
        for j in range(4):
            s = slots[:, j]
            w = wts[:, j]
            for slot in np.unique(s):
                if slot < 0 or slot >= len(mats):
                    continue
                m = mats[slot]
                if m is None:
                    continue
                mask = s == slot
                if not mask.any():
                    continue
                R = m[:3, :3].astype(np.float64)
                t = m[:3, 3].astype(np.float64)
                wm = w[mask, None]
                new_pos[mask] += wm * ((pos[mask].astype(np.float64) @ R.T) + t)
                new_nrm[mask] += wm * (nrm[mask].astype(np.float64) @ R.T)
        prim.positions = new_pos.astype(np.float32)
        ln = np.linalg.norm(new_nrm, axis=1, keepdims=True)
        ln[ln == 0] = 1.0
        prim.normals = (new_nrm / ln).astype(np.float32)
        # 保留蒙皮调色板与 bind 世界矩阵（GLB 导出 skin 用；bones 保持原样）
        prim.skin_bones = list(palette)
        prim.skin_bind = mats
        return True

    def _apply_rigid_binding(self, prim, rs: dict | None) -> bool:
        """对**非蒙皮但刚性绑定到骨架节点**的子模型施加父节点世界矩阵（原地烘焙顶点）。

        背景：船体几何文件里的一些甲板/上层建筑小件（如 BIA454_Bollard_bigShape、
        BIA703_HelmetsShape）在文件里位于**原点**，渲染集条目 skinned=0 但 nodes 非空
        （如 ['BIA454_Bollard_big_7']），即刚性父级绑定到某个骨骼节点。需乘该骨骼的
        世界矩阵（_skeleton_bones 返回）把顶点摆到舰船空间，否则渲染/导出都停在世界中心。

        返回是否实际变换了顶点（True → 已烘焙，后续按普通几何处理）。
        """
        if prim is None or rs is None:
            return False
        if rs.get('skinned'):
            return False  # 蒙皮走 _apply_skinning
        nodes = rs.get('nodes') or []
        if not nodes:
            return False  # 无父节点（主船体/独立几何）→ 保持原点
        stem = getattr(self, '_current_skinning_stem', None)
        if not stem:
            return False
        bones = self._skeleton_bones(stem)
        if not bones:
            return False
        m = bones.get(nodes[0])
        if m is None:
            return False
        if np.allclose(m, np.eye(4), atol=1e-4):
            return False  # 恒等无需变换
        R = m[:3, :3].astype(np.float64)
        t = m[:3, 3].astype(np.float64)
        pos = prim.positions
        nrm = prim.normals
        prim.positions = ((pos.astype(np.float64) @ R.T) + t).astype(np.float32)
        new_nrm = nrm.astype(np.float64) @ R.T
        ln = np.linalg.norm(new_nrm, axis=1, keepdims=True)
        ln[ln == 0] = 1.0
        prim.normals = (new_nrm / ln).astype(np.float32)
        return True

    def _bake_rigid(self, prim, m) -> None:
        """把刚性父节点矩阵 m（4x4 行主序）烘焙进 primitive 的顶点（原地）。"""
        R = m[:3, :3].astype(np.float64)
        t = m[:3, 3].astype(np.float64)
        prim.positions = ((prim.positions.astype(np.float64) @ R.T) + t).astype(np.float32)
        new_nrm = prim.normals.astype(np.float64) @ R.T
        ln = np.linalg.norm(new_nrm, axis=1, keepdims=True)
        ln[ln == 0] = 1.0
        prim.normals = (new_nrm / ln).astype(np.float32)

    @staticmethod
    def _clone_prim(p):
        """复制一个 MeshPrimitive（顶点/法线/uv/索引各拷贝一份，供多节点分别烘焙）。"""
        from models.geometry_parser import MeshPrimitive
        return MeshPrimitive(
            name=p.name,
            positions=p.positions.copy(),
            normals=p.normals.copy(),
            uvs=None if p.uvs is None else p.uvs.copy(),
            indices=None if p.indices is None else p.indices.copy(),
            uv2=None if getattr(p, "uv2", None) is None else p.uv2.copy(),
            tangents=(None if getattr(p, "tangents", None) is None
                      else p.tangents.copy()),
            binormals=(None if getattr(p, "binormals", None) is None
                       else p.binormals.copy()),
            t4=None if getattr(p, "t4", None) is None else p.t4.copy(),
            extra=None if getattr(p, "extra", None) is None else p.extra.copy(),
            mapping_id=p.mapping_id,
            is_skinned=p.is_skinned,
            bone_indices=None if p.bone_indices is None else p.bone_indices.copy(),
            bone_weights=None if p.bone_weights is None else p.bone_weights.copy(),
            skin_bones=list(p.skin_bones),
            skin_bind=list(p.skin_bind),
            shape_name=getattr(p, "shape_name", ""),
            node_name=getattr(p, "node_name", ""),
        )

    def _apply_rigid_multi(self, prim, rs: dict | None) -> list:
        """对**非蒙皮但刚性绑定**的子模型：按每个绑定节点烘焙一份顶点，返回列表。

        同一 shape 可绑定多个骨骼节点（左右舷实例化，如 BIA400_Motor_Cutter_25ftShape
        在 `_0`/`_1` 两节点各一份）。每节点烘焙一份 → `_merge_hull` 合并为一网格，
        从而在两个位置各渲染一个实例。
        - 单节点：原地烘焙（保留既有行为），返回 [prim]。
        - 多节点：每节点克隆一份并烘焙，返回克隆列表（不改原 prim）。
        - 无法定位（无骨骼/全恒等/蒙皮）：返回 []（调用方追加原始 prim）。
        """
        if prim is None or rs is None:
            return []
        if rs.get('skinned'):
            return []
        nodes = rs.get('nodes') or []
        if not nodes:
            return []
        stem = getattr(self, '_current_skinning_stem', None)
        if not stem:
            return []
        bones = self._skeleton_bones(stem)
        if not bones:
            return []
        mats: list[tuple[str, object]] = []
        for nd in nodes:
            m = bones.get(nd)
            if m is None:
                continue
            if np.allclose(m, np.eye(4), atol=1e-4):
                continue
            mats.append((nd, m))
        if not mats:
            return []
        if len(mats) == 1:
            self._bake_rigid(prim, mats[0][1])
            return [prim]
        out = []
        for _nd, m in mats:
            clone = self._clone_prim(prim)
            self._bake_rigid(clone, m)
            out.append(clone)
        return out

    def _rigid_instance_matrices(self, prim, rs: dict | None):
        """刚性绑定：返回 (bake_matrix, instance_matrices)。

        只存各骨架节点坐标，不复制顶点——网格只含一份原始几何，渲染时按每个节点
        矩阵各画一次（左右舷/多处实例）。比逐节点烘焙复制顶点更省内存。

        返回：
          (None, None)                  —— 不可刚性绑定（蒙皮/无节点/无骨骼/全恒等），
                                            调用方保留原始几何（原样放入网格）。
          (M_game, [])                  —— 恰一个有效节点：调用方用 M_game 原地烘焙
                                            （既有单节点行为）。
          (None, [M_render_i, ...])     —— 多节点：调用方保留原始几何，并把 M_render_i
                                            写入网格 instance_matrices；渲染时逐实例绘制。
        M_render = MirrorZ @ M_game @ MirrorZ（游戏空间 → 渲染空间模型矩阵）。
        """
        if prim is None or rs is None or rs.get('skinned'):
            return None, None
        nodes = rs.get('nodes') or []
        if not nodes:
            return None, None
        stem = getattr(self, '_current_skinning_stem', None)
        if not stem:
            return None, None
        bones = self._skeleton_bones(stem)
        if not bones:
            return None, None
        negz = np.diag([1.0, 1.0, -1.0, 1.0]).astype(np.float32)
        game_mats: list[np.ndarray] = []
        for nd in nodes:
            m = bones.get(nd)
            if m is None:
                continue
            if np.allclose(m, np.eye(4), atol=1e-4):
                continue
            game_mats.append(np.asarray(m, dtype=np.float32))
        if not game_mats:
            return None, None
        if len(game_mats) == 1:
            return game_mats[0], []
        inst = [(negz @ m @ negz).astype(np.float32) for m in game_mats]
        return None, inst

    @staticmethod
    def _instanced_bounds(positions, matrix) -> tuple[np.ndarray, np.ndarray]:
        """局部顶点包围盒经实例矩阵变换后的世界包围盒（8 角点法）。"""
        mn = positions.min(axis=0)
        mx = positions.max(axis=0)
        corners = np.array([
            [mn[0], mn[1], mn[2]], [mn[0], mn[1], mx[2]],
            [mn[0], mx[1], mn[2]], [mn[0], mx[1], mx[2]],
            [mx[0], mn[1], mn[2]], [mx[0], mn[1], mx[2]],
            [mx[0], mx[1], mn[2]], [mx[0], mx[1], mx[2]],
        ], dtype=np.float32)
        hom = np.hstack([corners, np.ones((8, 1), dtype=np.float32)])
        w = (hom @ matrix.T)[:, :3]
        return w.min(axis=0), w.max(axis=0)

    @staticmethod
    def _merge_hull(part_name: str, primitives, shape_names: list | None = None,
                    node_names: list | None = None,
                    instance_matrices: list | None = None) -> HullMesh:
        """把同一部件的所有 primitive 合并成单个网格。

        ⚠️ 调用方必须先用 `_palette_subgroups` 按蒙皮调色板分好组：本函数只保留
        第一份非空调色板，混着不同调色板的顶点会被翻译成错误骨骼的权重。
        """
        v_total = sum(p.positions.shape[0] for p in primitives)
        i_total = sum(0 if p.indices is None else p.indices.size for p in primitives)
        has_uv = any(p.uvs is not None for p in primitives)
        has_uv2 = any(getattr(p, "uv2", None) is not None for p in primitives)
        has_tb = any(getattr(p, "tangents", None) is not None for p in primitives)
        has_t4 = any(getattr(p, "t4", None) is not None for p in primitives)
        has_extra = any(getattr(p, "extra", None) is not None for p in primitives)
        has_bone = any(p.bone_indices is not None for p in primitives)

        positions = np.empty((v_total, 3), dtype=np.float32)
        normals = np.empty((v_total, 3), dtype=np.float32)
        uvs = np.empty((v_total, 2), dtype=np.float32) if has_uv else None
        uv2 = np.empty((v_total, 2), dtype=np.float32) if has_uv2 else None
        tangents = np.empty((v_total, 3), dtype=np.float32) if has_tb else None
        binormals = np.empty((v_total, 3), dtype=np.float32) if has_tb else None
        t4 = np.empty((v_total, 4), dtype=np.uint8) if has_t4 else None
        extra = np.empty((v_total, 4), dtype=np.uint8) if has_extra else None
        indices = np.empty(i_total, dtype=np.uint32)
        bone_indices = np.empty((v_total, 4), dtype=np.uint8) if has_bone else None
        bone_weights = np.empty((v_total, 4), dtype=np.float32) if has_bone else None
        skin_bones: list = []
        skin_bind: list = []

        def _copy_attr(dst, src_val, fill=0.0):
            if dst is not None:
                if src_val is not None:
                    dst[voff:voff + n] = src_val
                else:
                    dst[voff:voff + n] = fill

        voff = 0
        ioff = 0
        shape_spans: list = []
        for p in primitives:
            n = p.positions.shape[0]
            i_start = ioff
            i_count = 0 if p.indices is None else int(p.indices.size)
            if n:
                shape_spans.append((
                    getattr(p, "shape_name", "") or "",
                    getattr(p, "node_name", "") or "",
                    voff, n, i_start, i_count))
            positions[voff:voff + n] = p.positions
            normals[voff:voff + n] = p.normals
            _copy_attr(uvs, p.uvs)
            _copy_attr(uv2, getattr(p, "uv2", None))
            _copy_attr(tangents, getattr(p, "tangents", None))
            _copy_attr(binormals, getattr(p, "binormals", None))
            _copy_attr(t4, getattr(p, "t4", None), fill=0)
            _copy_attr(extra, getattr(p, "extra", None), fill=0)
            if bone_indices is not None:
                if p.bone_indices is not None:
                    bone_indices[voff:voff + n] = p.bone_indices
                    bone_weights[voff:voff + n] = p.bone_weights
                else:
                    bone_indices[voff:voff + n] = 0
                    bone_weights[voff:voff + n] = 0.0
            if not skin_bones and p.skin_bones:
                skin_bones = list(p.skin_bones)
                skin_bind = list(p.skin_bind)
            if p.indices is not None and p.indices.size:
                indices[ioff:ioff + p.indices.size] = p.indices.astype(np.uint32) + voff
                ioff += p.indices.size
            voff += n

        return HullMesh(
            name=part_name,
            positions=positions,
            normals=normals,
            uvs=uvs,
            uv2=uv2,
            tangents=tangents,
            binormals=binormals,
            t4=t4,
            extra=extra,
            indices=indices[:ioff] if ioff < i_total else indices,
            vertex_count=voff,
            bone_indices=bone_indices,
            bone_weights=bone_weights,
            skin_bones=skin_bones,
            skin_bind=skin_bind,
            shape_names=list(dict.fromkeys(shape_names or [])),
            node_names=list(dict.fromkeys(node_names or [])),
            instance_matrices=list(instance_matrices or []),
            shape_spans=shape_spans,
            format_name=" / ".join(sorted({p.format_name for p in primitives
                                           if getattr(p, "format_name", "")})),
        )

    @staticmethod
    def _build_armor_mesh(am: ArmorModel, armor_thickness: dict,
                          component: str = COMPONENT_HULL,
                          model_matrix: np.ndarray | None = None) -> ArmorMesh | None:
        """装甲模型 → 带厚度颜色/材质信息的 ArmorMesh（每三角形 3 顶点同色）。

        component 标记该装甲的归属分类（船体/主炮塔/副炮/...）；挂载装甲
        传入 model_matrix（挂点变换）用于定位到舰船空间。

        ★ 厚度 ≤0（0mm）的三角形**直接剔除**（游戏内装甲查看器不显示无厚度
        数据的碰撞面；保留会与有效装甲叠色干扰判读）。全部被剔除时返回 None。
        """
        tris = am.triangles
        if not tris:
            return None
        infos: list[ArmorTriangleInfo] = []
        layers_cache: dict[int, list[float]] = {}
        keep: list[int] = []   # 保留的三角形下标（thickness > 0）

        for t, tri in enumerate(tris):
            mat_id = tri.material_id
            layer = tri.layer_index
            thickness = GeometryService._match_thickness(armor_thickness, mat_id, layer)
            if thickness <= 0.0:
                continue   # 0mm：无厚度数据，彻底驱逐
            keep.append(t)
            color = thickness_to_color(thickness)
            mat_name = collision_material_name(mat_id)
            from models.collision_materials import zone_from_material_name
            zone = zone_from_material_name(mat_name)
            layers = layers_cache.get(mat_id)
            if layers is None:
                layers = GeometryService._material_layers(armor_thickness, mat_id)
                layers_cache[mat_id] = layers
            hidden = zone == "Hull" and mat_name in HIDDEN_GENERIC_MATERIALS
            infos.append(ArmorTriangleInfo(
                material_id=mat_id,
                material_name=mat_name,
                layer_index=layer,
                thickness_mm=thickness,
                color=color,
                zone=zone,
                layers=layers,
                hidden=hidden,
                plate_key=(zone, mat_name, round(thickness * 10)),
            ))

        if not keep:
            return None
        n = len(keep)
        positions = np.empty((n * 3, 3), dtype=np.float32)
        normals = np.empty((n * 3, 3), dtype=np.float32)
        colors = np.empty((n * 3, 4), dtype=np.float32)
        indices = np.arange(n * 3, dtype=np.uint32)
        for i, t in enumerate(keep):
            tri = tris[t]
            base = i * 3
            positions[base:base + 3] = tri.vertices
            normals[base:base + 3] = tri.normals
            colors[base:base + 3] = infos[i].color

        return ArmorMesh(
            name=am.name,
            positions=positions,
            normals=normals,
            colors=colors,
            indices=indices,
            triangles=infos,
            component=component,
            model_matrix=model_matrix,
        )

    @staticmethod
    def _match_thickness(armor: dict, material_id: int, layer_index: int) -> float:
        """按 (layer_index, material_id) 查厚度；未命中时取该材质任意非零层。"""
        v = armor.get((layer_index, material_id))
        if v is not None:
            return float(v)
        # 回退：该材质任一层（取最小非零，避免极端值）
        best = 0.0
        for (mi, mat), thk in armor.items():
            if mat == material_id and thk and (best == 0.0 or thk < best):
                best = thk
        return float(best)

    @staticmethod
    def _material_layers(armor: dict, material_id: int) -> list[float]:
        """该材质跨 model_index 的所有非零层厚度（升序）。

        Dual 多层材质同一 material_id 可有多个 model_index 层；tooltip
        需要展示全部堆叠厚度（wows-toolkit lookup_all_layers 语义）。
        """
        vals = sorted({float(thk) for (mi, mat), thk in armor.items()
                       if mat == material_id and thk})
        return vals

    # ── 装甲厚度字典 ────────────────────────────────────

    def _load_armor_thickness(self, ship: ShipInfo) -> dict:
        """读取 A_Hull.armor + 炮塔/副炮 armor，构建 {(model_index, material_id): mm}。

        DB-first：数据源为主库 entity_snapshots 舰船快照（加载数据时入库），
        不读 data/split JSON。
        """
        out: dict[tuple[int, int], float] = {}
        data = self._ship_snapshot(ship)
        if not data:
            return out

        def _collect(d):
            if not isinstance(d, dict):
                return
            armor = d.get("armor")
            if isinstance(armor, dict):
                for k, v in armor.items():
                    try:
                        raw = int(k)
                    except (TypeError, ValueError):
                        continue
                    mi = raw >> 16
                    mat = raw & 0xFFFF
                    try:
                        thk = float(v)
                    except (TypeError, ValueError):
                        continue
                    out[(mi, mat)] = thk

        hull = data.get("A_Hull") or {}
        _collect(hull)
        # 炮塔 / 副炮 / 防空等各挂载 HP_*.armor（含 A_Artillery / AB1_Artillery 等主炮变体）
        for key, _category, group in iter_component_groups(data):
            if key == "A_Hull":
                continue
            for sub in group.values():
                if isinstance(sub, dict):
                    _collect(sub)
        return out

    # ── 生命周期 ────────────────────────────────────────

    def clear(self):
        self._ships = None
        self._ship_snapshot_cache.clear()
        self._aircraft_cache.clear()
        self._plane_folder_cache.clear()
        self._armament_cache.clear()
        self._deck_config_cache.clear()
        self._release_extractor()

    def _clear_per_load_caches(self) -> None:
        """释放单次加载产生的全部重内存缓存（本服务**不跨船复用**缓存）。

        挂载模型几何/贴图、材质贴图字节/信息、整船快照、骨架/挂点变换、
        渲染集、mfm 识别结果均为单次加载的中间产物；返回的 ShipGeometry
        已按引用共享这些数组（geom 持有引用），清空缓存不影响已加载场景。
        全局参考数据（目录索引 / 材质名表 / mfm 映射 / shape 名表 / 渲染集
        全局索引）保留，它们不是按船复用的加载结果。
        """
        self._mount_model_cache.clear()
        self._material_texture_cache.clear()
        self._texture_bytes_cache.clear()
        self._material_full_cache.clear()
        self._ship_snapshot_cache.clear()
        self._skeleton_bones_cache.clear()
        self._stem_mount_cache.clear()
        self._visual_rs_cache.clear()
        self._mfm_diffuse_cache.clear()
        self._camo_stock_cache.clear()

    def release_load_caches(self) -> None:
        """释放本次加载产生的重内存缓存（3D 查看器关闭时的兜底清理）。

        正常情况下每次 load_ship 结束已在 finally 里清空缓存（无跨船复用）；
        此处为关闭窗口时的安全网：再清一次并立即 gc.collect() 回收。
        """
        import gc
        self._clear_per_load_caches()
        gc.collect()
