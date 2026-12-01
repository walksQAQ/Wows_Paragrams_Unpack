"""camouflages.xml 解析 + 舰船可切换涂装列表（对齐 wows-toolkit camouflage.rs）。

数据源：包根 `camouflages.xml`（<data> 含 <camouflages.xml>/<colorschemes.xml>/<shipgroups.xml>）。

- CamouflageEntry：一条 camo 定义（名称、按部件分类贴图、colorScheme、每部件 UV 变换、船组/目标舰）。
- CamoSchemeInfo：某艘船的一个可切换涂装（id/显示名/uv 变换/来源），含「无/无涂装」=id 0。
- list_camos(ship)：按 ship 索引（model_folder / game_key）匹配 shipGroups/targetShip，返回该船可切换列表。

列表来源（与上游 `ship.rs` 的三种 discover 一致）：

========================  =====================================================
``ship_specific``          该船 permoflages → Exterior → camouflages.xml（限定/专属）
``universal``              Exterior.species == MSkin 且 data.isTileflage == true（通用 tile）
``expendable``             Exterior.species == Camouflage 且 data.hidden == false（消耗型）
``model``                  带 hullConfig/nodesConfig/peculiarityModels 的皮肤（整体换模型）
========================  =====================================================
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace

# ── 涂装来源（CamoSchemeInfo.origin） ─────────────────────
ORIGIN_NONE = "none"
ORIGIN_SHIP = "ship_specific"
ORIGIN_UNIVERSAL = "universal"
ORIGIN_EXPENDABLE = "expendable"
ORIGIN_MODEL = "model"
#: 「贴图层」来源：只需换材质贴图，不必重新解析几何
ORIGIN_TEXTURE_SOURCES = frozenset({ORIGIN_SHIP, ORIGIN_UNIVERSAL, ORIGIN_EXPENDABLE})


def _dir_name(model_path: str) -> str:
    """从 .model 路径取目录名（末段）。"""
    if not model_path:
        return ""
    if "/" in model_path:
        return model_path.rsplit("/", 2)[-2]
    return model_path



# ── 数据结构 ─────────────────────────────────────────────


@dataclass
class ColorScheme:
    name: str
    colors: list[list[float]] = field(default_factory=lambda: [[0.0] * 4 for _ in range(4)])


@dataclass
class UvTransform:
    scale: tuple[float, float] = (1.0, 1.0)
    offset: tuple[float, float] = (0.0, 0.0)


@dataclass
class CamouflageEntry:
    name: str
    realm: str = ""
    tiled: bool = False
    use_color_scheme: bool = False
    textures: dict[str, str] = field(default_factory=dict)        # 部件分类 -> 贴图路径
    color_scheme: str | None = None
    color_schemes: list[str] = field(default_factory=list)   # 全部颜色方案名（一个 camo 可有多个配色）
    colors: list | None = None      # 当前选中配色 4×[r,g,b,a]（0-255），供 CPU 上色
    uv_transforms: dict[str, UvTransform] = field(default_factory=dict)
    ship_groups: list[str] = field(default_factory=list)
    target_ships: list[str] = field(default_factory=list)
    display_name: str = ""          # 本地化显示名（如 IDS_* 提取）


@dataclass
class CamoSchemeInfo:
    id: int
    display_name: str
    raw_name: str
    origin: str                      # ship_specific / universal / expendable / model / none
    use_color_scheme: bool = False
    uv_transforms: dict[str, UvTransform] = field(default_factory=dict)
    icon_path: str = ""              # data 相对路径（camo_thumbs/...）
    model_replace: dict = field(default_factory=dict)   # 皮肤变体：原始 .model 路径 → 替换路径
    model_folder: str = ""           # 替换后的船体几何目录（如 FSB101_Aquitaine_White）
    skin: dict = field(default_factory=dict)            # 皮肤完整数据：hull_config/nodes_config/peculiarity_models
    entry: CamouflageEntry | None = None
    # ── 归属/展示元数据（独立涂装工具用；普通切换列表不依赖）──
    species: str = ""                # Exterior species（skin/mskin/permoflage/camouflage）
    ext_index: str = ""              # Exterior 索引（如 PGES341）
    nation: str = ""
    hidden: bool = False
    hull_model: str = ""             # 皮肤自带船体 .model 路径（origin="model"）
    #: 客户端是否随包该几何目录；None = 未判断（普通列表不填）
    geometry_present: bool | None = None

    @property
    def is_texture_camo(self) -> bool:
        """贴图层涂装：切换只需换贴图覆盖，不必重新解析几何。"""
        return self.origin in ORIGIN_TEXTURE_SOURCES and self.entry is not None

    @property
    def needs_model_reload(self) -> bool:
        """需要重载模型的涂装（独立建模皮肤）。"""
        return self.origin == ORIGIN_MODEL


# ── 部件分类（对齐 wows-toolkit classify_part_category） ─────


def classify_part_category(mfm_stem: str) -> str:
    """把 mfm 名分类为 camo 部件（tile=船体 / deckhouse / bulge / float / gun / torpedo / director / plane / misc / glass / wire / net）。"""
    lower = mfm_stem.lower()
    if lower.endswith("_hull"):
        return "tile"
    if lower.endswith("_deckhouse"):
        return "deckhouse"
    if "_bulge" in lower:
        return "bulge"
    if "glass" in lower:
        return "glass"
    if lower.endswith("_wire"):
        return "wire"
    if "_alpha" in lower or "razlom" in lower:
        return "net"
    # 水上飞机浮筒（XAF002_float / WM111_Float）
    if "_float" in lower:
        return "float"
    code = mfm_stem.encode("latin-1", "ignore")
    if len(mfm_stem) >= 3 and mfm_stem[0].isascii() and mfm_stem[0].isupper():
        fam = mfm_stem[1].upper()
        if fam == "G":
            return "torpedo" if mfm_stem[1:3].upper() == "GT" else "gun"
        if fam in ("D", "F"):
            return "director"
        if fam == "A":
            return "plane"
        if fam == "R":
            return "misc"
    if "_hull" in lower:
        return "tile"
    return "tile"


def resolve_part_texture(textures: dict[str, str], category: str, tiled: bool) -> str | None:
    """部件分类 → 该 camo 的贴图路径（对齐 wows-toolkit `resolve_part_texture`）。

    - 玻璃 / 网格：永远不覆盖（保持原样，涂装不画玻璃）；
    - 该分类有显式贴图：用它（船体同时认 ``hull`` 与 ``tile`` 两个键）；
    - 无显式 + 非 tile 涂装（整船手绘）：None → 保持原样（手绘只覆盖它列出的部件）；
    - 无显式 + tile 涂装（重复图案）：回落 ``tile``，再回落 ``hull``。
    """
    if category in ("glass", "net"):
        return None
    if category == "tile":
        explicit = textures.get("hull") or textures.get("tile")
    else:
        explicit = textures.get(category)
    if explicit:
        return explicit
    if not tiled:
        return None
    return textures.get("tile") or textures.get("hull")


# ── 解析 ──────────────────────────────────────────────────


def _child_text(node: ET.Element, tag: str) -> str | None:
    c = node.find(tag)
    return (c.text or "").strip() if c is not None else None


def _parse_uv(node: ET.Element) -> UvTransform:
    def _v(tag):
        t = node.find(tag)
        if t is None or not t.text:
            return None
        parts = t.text.split()
        try:
            return [float(x) for x in parts]
        except ValueError:
            return None
    sx = _v("scale")
    ox = _v("offset")
    scale = (sx[0], sx[1]) if sx and len(sx) >= 2 else (1.0, 1.0)
    offset = (ox[0], ox[1]) if ox and len(ox) >= 2 else (0.0, 0.0)
    return UvTransform(scale, offset)


def parse_camouflages(data: bytes) -> dict:
    """返回 {entries: {name: [CamouflageEntry,...]}, color_schemes: {name: ColorScheme}, ship_groups: {group: set ships}}。"""
    root = ET.fromstring(data)
    entries: dict[str, list[CamouflageEntry]] = {}
    color_schemes: dict[str, ColorScheme] = {}
    ship_groups: dict[str, set[str]] = {}

    # shipgroups.xml
    for sg in root.iter("shipgroups.xml"):
        for group in sg:
            if not isinstance(group.tag, str):
                continue
            ships_txt = _child_text(group, "ships") or ""
            ship_groups[group.tag] = set(ships_txt.split())

    # colorschemes.xml：每个分组节点即一个 colorScheme（children color0..3）
    for cs in root.iter("colorschemes.xml"):
        for grp in cs:
            if not isinstance(grp.tag, str):
                continue
            name = grp.tag
            colors = [[0.0] * 4 for _ in range(4)]
            for i in range(4):
                c = grp.find(f"color{i}")
                if c is not None and c.text:
                    parts = c.text.split()
                    if len(parts) >= 4:
                        try:
                            colors[i] = [float(x) for x in parts[:4]]
                        except ValueError:
                            pass
            color_schemes[name] = ColorScheme(name=name, colors=colors)

    # camouflages.xml 条目
    for cams in root.iter("camouflages.xml"):
        for cn in cams:
            if not isinstance(cn.tag, str) or cn.tag != "camouflage":
                continue
            name = _child_text(cn, "name") or ""
            if not name:
                continue
            realm = _child_text(cn, "realm") or ""
            # 一个 camo 可有多个 <colorSchemes>（不同配色），每个取其首词为方案名
            camo_schemes: list[str] = []
            for cs_el in cn.findall("colorSchemes"):
                _t = (cs_el.text or "").strip()
                _n = _t.split()[0] if _t else ""
                if _n:
                    camo_schemes.append(_n)
            color_scheme = camo_schemes[0] if camo_schemes else None
            # tiled 由 <tiled> 元素决定；缺省为 false（整船涂装按 black_passthrough 处理）
            tiled = (_child_text(cn, "tiled") or "").strip().lower() in ("true", "1", "yes")
            # useColorScheme 决定「按 zone mask 重着色」还是「不透明替换」。
            # XML 缺该元素时（老客户端）才回退到「存在 colorSchemes」推断。
            ucs_txt = _child_text(cn, "useColorScheme")
            if ucs_txt is None:
                use_color_scheme = bool(camo_schemes)
            else:
                use_color_scheme = ucs_txt.strip().lower() in ("true", "1", "yes")

            textures: dict[str, str] = {}
            tx = cn.find("Textures")
            if tx is not None:
                for child in tx:
                    if not isinstance(child.tag, str):
                        continue
                    tag = child.tag.lower()
                    if tag.endswith("_mgn") or tag.endswith("_animmap"):
                        continue
                    p = (child.text or "").strip()
                    if p:
                        textures[tag] = p

            uv_transforms: dict[str, UvTransform] = {}
            uv = cn.find("UV")
            if uv is not None:
                for child in uv:
                    if not isinstance(child.tag, str):
                        continue
                    uv_transforms[child.tag.lower()] = _parse_uv(child)

            ship_groups_camo = (_child_text(cn, "shipGroups") or "").split()
            target_ships = [
                (t.text or "").strip()
                for t in cn.iter("targetShip") if isinstance(t.tag, str) and t.text and t.text.strip()
            ]

            entries.setdefault(name, []).append(CamouflageEntry(
                name=name, realm=realm, tiled=tiled, use_color_scheme=use_color_scheme,
                textures=textures, color_scheme=color_scheme, color_schemes=camo_schemes,
                uv_transforms=uv_transforms, ship_groups=ship_groups_camo,
                target_ships=target_ships,
            ))

    return {"entries": entries, "color_schemes": color_schemes, "ship_groups": ship_groups}


# ── 服务 ──────────────────────────────────────────────────


class CamoService:
    """包装 camouflages.xml 解析，为舰船枚举可切换涂装。

    DB 优先：若传入 cache(assets_cache_service) + bin_folder，则从 assets_data.db 的
    camouflages/camouflage_color_schemes/camo_ship_groups 重建；否则回退现场解包 camouflages.xml。
    额外纳入 exteriors 中 typeinfo.species 属涂装类（Mskin/Permoflage/Skin/Camouflage）且带
    peculiarityModels 的皮肤/永久涂装（origin="model"）。
    """

    #: 视为「涂装」的 Exterior species（小写）
    _CAMO_SPECIES = {"mskin", "permoflage", "skin", "camouflage"}

    def __init__(self, extractor=None, cache=None, bin_folder: str = ""):
        self._extractor = extractor
        self._cache = cache
        self._bin_folder = bin_folder or ""
        self._db: dict | None = None
        self._icon_map: dict[str, str] = {}
        self._exteriors: list[dict] = []
        #: 含 .geometry 的模型目录名缓存（None = 尚未构建）
        self._geom_dirs_cache: set[str] | None = None

    def _build_from_db(self):
        entries: dict[str, list[CamouflageEntry]] = {}
        icon_map: dict[str, str] = {}
        for row in self._cache.get_all_camouflages(self._bin_folder):
            name = row["name"]
            uv: dict[str, UvTransform] = {}
            for tag, t in (row.get("uv") or {}).items():
                sc = (t.get("scale") or [1.0, 1.0])
                of = (t.get("offset") or [0.0, 0.0])
                uv[tag] = UvTransform(scale=(float(sc[0]), float(sc[1])),
                                      offset=(float(of[0]), float(of[1])))
            schemes = [s for s in (row.get("color_scheme") or "").split(",") if s]
            entry = CamouflageEntry(
                name=name, realm=row.get("realm", ""), tiled=bool(row.get("tiled")),
                use_color_scheme=bool(row.get("use_color_scheme")),
                textures=row.get("textures") or {},
                color_scheme=schemes[0] if schemes else None,
                color_schemes=schemes,
                uv_transforms=uv,
                ship_groups=row.get("ship_groups") or [],
                target_ships=row.get("target_ships") or [],
                display_name=row.get("display_name") or "",
            )
            entries.setdefault(name, []).append(entry)
            if row.get("icon_path"):
                icon_map[name.lower()] = row["icon_path"]
        color_schemes: dict[str, ColorScheme] = {}
        for cname, cols in (self._cache.get_all_camo_color_schemes(self._bin_folder) or {}).items():
            color_schemes[cname] = ColorScheme(name=cname, colors=[list(c) for c in cols])
        self._db = {"entries": entries, "color_schemes": color_schemes,
                    "ship_groups": self._cache.get_all_camo_ship_groups(self._bin_folder)}
        self._icon_map = icon_map
        try:
            self._exteriors = self._cache.get_exteriors(self._bin_folder)
        except Exception:  # noqa: BLE001
            self._exteriors = []

    def _ensure_loaded(self):
        if self._db is not None:
            return
        if self._cache is not None and self._bin_folder:
            try:
                self._build_from_db()
                return
            except Exception:  # noqa: BLE001
                pass
        if self._extractor is None:
            self._db = {"entries": {}, "color_schemes": {}, "ship_groups": {}}
            return
        try:
            hits = self._extractor.list_files(["camouflages.xml"])
            if not hits:
                self._db = {"entries": {}, "color_schemes": {}, "ship_groups": {}}
                return
            e = hits[0]
            data = self._extractor.pkg_reader.read_file(e.volume.filename, e.file_info)
            self._db = parse_camouflages(data)
        except Exception:
            self._db = {"entries": {}, "color_schemes": {}, "ship_groups": {}}

    def _ship_group_match(self, entry: CamouflageEntry, ship_indexes: set[str]) -> bool:
        """条目是否**命中**某舰船：targetShip 精确命中，或 shipGroups 含该舰船所在组。"""
        if any(t in ship_indexes for t in entry.target_ships):
            return True
        for g in entry.ship_groups:
            members = self._db["ship_groups"].get(g)
            if members and (members & ship_indexes):
                return True
        return False

    def resolve_entry(self, name: str, ship_indexes: set[str]) -> CamouflageEntry | None:
        """同名 camo 的变体选择（对齐上游 `CamouflageDb::get`）。

        优先级：targetShip 精确命中 → shipGroups 命中 → **真正通用条目**
        （既无 shipGroups 也无 targetShip）。绝不回落到「别的船的定向变体」——
        那会用错船的贴图把船刷花。
        """
        self._ensure_loaded()
        variants = self._db["entries"].get(name) or []
        for entry in variants:
            if any(t in ship_indexes for t in entry.target_ships):
                return entry
        for entry in variants:
            if self._ship_group_match(entry, ship_indexes):
                return entry
        for entry in variants:
            if not entry.ship_groups and not entry.target_ships:
                return entry
        return None

    def _build_exterior_schemes(self, ext: dict,
                                permo: set[str] | None = None,
                                allow_unresolved: bool = False,
                                origin: str = ORIGIN_SHIP,
                                ship_indexes: set[str] | None = None) -> list[CamoSchemeInfo]:
        """把一个 Exterior（皮肤/永久/通用/消耗涂装）展开为可选涂装项（id 由调用方补齐）。

        带 hullConfig/nodesConfig/peculiarityModels → origin="model"（整体替换模型）；
        否则按 camouflage/unpeculiarCamouflage 关联 camouflages.xml 条目 → 贴图层涂装
        （``origin``，默认 ship_specific；通用/消耗由调用方指定）。一个 camo 只产出一项，
        多配色时取 ``<colorSchemes>`` 首个方案。

        permo：该船的 permoflages 集合（仅用于 origin="model" 的 model_folder 兜底）；
        独立涂装工具（无归属舰船）传 None。
        ship_indexes：用于同名 camo 的变体选择（见 :meth:`resolve_entry`）；None 时
        退化为「首个变体」，仅供独立涂装工具（无归属舰船）使用。
        allow_unresolved：贴图层但找不到对应 camouflages.xml 条目时，仍然列入
        （entry=None）；独立涂装工具需要「一个不漏」，普通切换列表保持丢弃
        以免出现无贴图可套的空项。
        """
        data = ext.get("data") or {}
        hull_config = data.get("hullConfig") or {}
        nodes_config = data.get("nodesConfig") or {}
        pmodels = data.get("peculiarityModels") or {}
        ext_name = ext.get("name") or ""
        ext_index = ext.get("index") or ""
        key = ext_index or ext_name
        icon = ext.get("icon_path") or ""
        # hidden 不在 exteriors 列里，取自原始 Exterior JSON（data）
        meta = dict(species=ext.get("species") or "", ext_index=ext_index,
                    nation=ext.get("nation") or "", hidden=bool(data.get("hidden")))
        out: list[CamoSchemeInfo] = []

        if hull_config or nodes_config or pmodels:
            # 模型变体（独立建模皮肤）
            hull_model = ""
            mf = ""
            for hv in (hull_config or {}).values():
                if isinstance(hv, dict) and hv.get("model"):
                    hull_model = str(hv["model"])
                    mf = _dir_name(hull_model)
                    break
            if not mf and pmodels:
                for k, v in pmodels.items():
                    if not isinstance(v, str) or "/" not in v:
                        continue
                    if permo is not None and _dir_name(k) not in permo:
                        continue
                    mf = _dir_name(v)
                    break
            out.append(CamoSchemeInfo(
                id=-1, display_name=ext.get("display_name") or ext_name or key,
                raw_name=key, origin="model", icon_path=icon,
                model_replace=dict(pmodels), model_folder=mf,
                skin={"hull_config": hull_config, "nodes_config": nodes_config,
                      "peculiarity_models": pmodels, "model_folder": mf},
                hull_model=hull_model, **meta))
            return out

        # 材质涂装：由 camouflage/unpeculiarCamouflage 关联 camouflages.xml 条目
        camo_name = data.get("camouflage") or data.get("unpeculiarCamouflage") or ""
        base_name = ext.get("display_name") or ext_name or key
        entry = None
        if camo_name:
            if ship_indexes is None:
                vs = (self._db or {}).get("entries", {}).get(camo_name) or []
                entry = vs[0] if vs else None
            else:
                entry = self.resolve_entry(camo_name, ship_indexes)
        if entry is None:
            if allow_unresolved:
                out.append(CamoSchemeInfo(
                    id=-1, display_name=base_name, raw_name=key, origin=origin,
                    icon_path=icon, entry=None, **meta))
            return out
        # 一个 camo 只产出一项：配色取 <colorSchemes> 首个方案（不再拆「配色N」）
        e2 = self._entry_with_colors(entry)
        out.append(CamoSchemeInfo(
            id=-1, display_name=base_name, raw_name=key, origin=origin,
            use_color_scheme=entry.use_color_scheme,
            uv_transforms=entry.uv_transforms,
            icon_path=icon or self._icon_map.get(entry.name.lower(), ""),
            entry=e2, **meta))
        return out

    def _entry_with_colors(self, entry: CamouflageEntry) -> CamouflageEntry:
        """把条目的 colorScheme 解析成 4×[r,g,b,a]（zone mask 上色需要）。"""
        if entry.colors is not None or not entry.color_scheme:
            return entry
        cs = (self._db or {}).get("color_schemes", {}).get(entry.color_scheme)
        return replace(entry, colors=cs.colors if cs is not None else None)

    def list_camos(self, ship_indexes: set[str],
                   ship_permoflages: set | list | None = None) -> list[CamoSchemeInfo]:
        """返回该船可切换涂装列表；第一项是「无涂装」。

        顺序：无涂装 → 限定/专属（含独立建模皮肤）→ 通用 → 消耗型。
        每一项都带 ``origin``，UI 据此分组（见 :data:`ORIGIN_*`）。
        """
        self._ensure_loaded()
        infos: list[CamoSchemeInfo] = [
            CamoSchemeInfo(id=0, display_name="无涂装", raw_name="stock", origin=ORIGIN_NONE)
        ]
        # 归属权威来源：ship_permoflages（= Vehicle.permoflages()），含 nativePermoflage
        permo: set[str] = set()
        for p in (ship_permoflages or ()):
            if isinstance(p, str):
                permo.add(p)
        seen_ext: set[str] = set()
        seen_camo: set[str] = set()

        def _add_schemes(items: list[CamoSchemeInfo]) -> None:
            for s in items:
                s.id = len(infos)
                infos.append(s)
                if s.entry is not None:
                    seen_camo.add(s.entry.name)

        # 1) 限定/专属：permoflages → Exterior → camouflages.xml（同名的裸条目不再重复）
        for ext in getattr(self, "_exteriors", []) or []:
            sp = (ext.get("species") or "").lower()
            if sp not in self._CAMO_SPECIES:
                continue
            key = (ext.get("index") or "") or (ext.get("name") or "")
            if key in seen_ext:
                continue
            if not ((ext.get("name") or "") in permo or (ext.get("index") or "") in permo):
                continue
            seen_ext.add(key)
            _add_schemes(self._build_exterior_schemes(
                ext, permo=permo, origin=ORIGIN_SHIP, ship_indexes=ship_indexes))

        # 2) 命中本船的裸条目（未被上面 Exterior 引用）：如按 targetShip 归属的涂装材质
        for name, variants in self._db["entries"].items():
            if name in seen_camo:
                continue
            entry = self.resolve_entry(name, ship_indexes)
            if entry is None or not self._ship_group_match(entry, ship_indexes):
                continue
            seen_camo.add(name)
            entry = self._entry_with_colors(entry)
            infos.append(CamoSchemeInfo(
                id=len(infos),
                display_name=entry.display_name or name,
                raw_name=name,
                origin=ORIGIN_SHIP,
                use_color_scheme=entry.use_color_scheme,
                uv_transforms=entry.uv_transforms,
                icon_path=self._icon_map.get(name.lower(), ""),
                entry=entry,
            ))

        # 3) 通用 tile 涂装：species == MSkin 且 isTileflage
        # 4) 消耗型涂装：species == Camouflage 且 hidden == false
        for origin, pred in ((ORIGIN_UNIVERSAL, self._is_universal_exterior),
                             (ORIGIN_EXPENDABLE, self._is_expendable_exterior)):
            for ext in getattr(self, "_exteriors", []) or []:
                if not pred(ext):
                    continue
                key = (ext.get("index") or "") or (ext.get("name") or "")
                if key in seen_ext:
                    continue
                seen_ext.add(key)
                _add_schemes(self._build_exterior_schemes(
                    ext, origin=origin, ship_indexes=ship_indexes))
        return infos

    @staticmethod
    def _is_universal_exterior(ext: dict) -> bool:
        """通用（全局 tile）涂装：species == MSkin 且 Exterior.isTileflage == true。"""
        if (ext.get("species") or "").lower() != "mskin":
            return False
        return bool((ext.get("data") or {}).get("isTileflage"))

    @staticmethod
    def _is_expendable_exterior(ext: dict) -> bool:
        """消耗型涂装：species == Camouflage 且 hidden == false。"""
        if (ext.get("species") or "").lower() != "camouflage":
            return False
        data = ext.get("data") or {}
        return not bool(data.get("hidden"))

    def permoflages_for_ship(self, ship_id: str) -> set[str]:
        """某艘船的 permoflages ∪ nativePermoflage（= 该船可用的限定涂装集合）。

        先查 game_data.db 的 entity_snapshots，再回退 data/split/Ship/<ship_id>.json。
        """
        out: set[str] = set()
        if not ship_id:
            return out
        try:
            from app.application import app as app_ctx
            from services.database_service import get_db
            db = get_db(getattr(app_ctx.ctx, "wows_type", "") or "")
            vc = db.get_latest_version_code() or ""
            if vc:
                row = db._conn.execute(
                    "SELECT data_json FROM entity_snapshots "
                    "WHERE version_code=? AND entity_type='ship' AND entity_id=?",
                    (vc, ship_id)).fetchone()
                if row:
                    d = json.loads(row[0] or "{}")
                    for v in (d.get("permoflages") or []):
                        if isinstance(v, str) and v:
                            out.add(v)
                    npf = d.get("nativePermoflage")
                    if isinstance(npf, str) and npf:
                        out.add(npf)
        except Exception:  # noqa: BLE001
            out = set()
        if out:
            return out
        try:
            from utils.path_utils import get_split_dir
            f = get_split_dir() / "Ship" / f"{ship_id}.json"
            if f.exists():
                d = json.loads(f.read_text(encoding="utf-8"))
                for v in (d.get("permoflages") or []):
                    if isinstance(v, str) and v:
                        out.add(v)
                npf = d.get("nativePermoflage")
                if isinstance(npf, str) and npf:
                    out.add(npf)
        except Exception:  # noqa: BLE001
            pass
        return out

    def collect_all_permoflages(self) -> set[str]:
        """全部舰船 permoflages ∪ nativePermoflage 的并集（= 已归属涂装名集合）。

        优先一次 SQL 从 game_data.db 的 entity_snapshots 取（json_extract，不整行读出），
        无结果时回退扫描 data/split/Ship/*.json。
        """
        out: set[str] = set()
        try:
            from app.application import app as app_ctx
            from services.database_service import get_db
            db = get_db(getattr(app_ctx.ctx, "wows_type", "") or "")
            vc = db.get_latest_version_code() or ""
            if vc:
                rows = db._conn.execute(
                    "SELECT json_extract(data_json,'$.permoflages'), "
                    "json_extract(data_json,'$.nativePermoflage') "
                    "FROM entity_snapshots WHERE version_code=? AND entity_type='ship'",
                    (vc,)).fetchall()
                for arr, npf in rows:
                    if arr:
                        for v in json.loads(arr):
                            if isinstance(v, str) and v:
                                out.add(v)
                    if isinstance(npf, str) and npf:
                        out.add(npf)
        except Exception:  # noqa: BLE001
            out = set()
        if out:
            return out
        # 回退：data/split/Ship/*.json（keep_split_json=True 时存在）
        try:
            from utils.path_utils import get_split_dir
            for f in (get_split_dir() / "Ship").glob("*.json"):
                try:
                    d = json.loads(f.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                for v in (d.get("permoflages") or []):
                    if isinstance(v, str) and v:
                        out.add(v)
                npf = d.get("nativePermoflage")
                if isinstance(npf, str) and npf:
                    out.add(npf)
        except Exception:  # noqa: BLE001
            pass
        return out

    def list_orphan_skins(self) -> list[CamoSchemeInfo]:
        """未被任何舰船收纳的皮肤类 Exterior（= 客户端存在但无归属。

        归属判定与 :meth:`list_camos` 一致（name/index ∈ 全部船的 permoflages）。
        返回项按索引排序，id 已顺序赋值；origin="model" 的项会标 geometry_present
        （客户端是否真随包了该几何目录；False ⇒ 无法 3D 预览，如未发布的皮肤）。
        """
        self._ensure_loaded()
        owned = self.collect_all_permoflages()
        geom_dirs = self._geometry_folder_names()
        infos: list[CamoSchemeInfo] = []
        for ext in getattr(self, "_exteriors", []) or []:
            sp = (ext.get("species") or "").lower()
            if sp not in self._CAMO_SPECIES:
                continue
            name = ext.get("name") or ""
            idx = ext.get("index") or ""
            if name in owned or idx in owned:
                continue
            for s in self._build_exterior_schemes(ext, allow_unresolved=True):
                if s.origin == "model" and s.model_folder and geom_dirs is not None:
                    s.geometry_present = s.model_folder in geom_dirs
                s.id = len(infos)
                infos.append(s)
        infos.sort(key=lambda s: (s.ext_index or s.raw_name))
        for i, s in enumerate(infos):
            s.id = i
        return infos

    def _geometry_folder_names(self) -> set[str] | None:
        """客户端 pkg 索引中含 .geometry 的模型目录名集合（懒构建缓存）。

        供「独立涂装」工具判断某皮肤自带模型是否真的随包；无 extractor 时返回 None。
        """
        if self._geom_dirs_cache is not None:
            return self._geom_dirs_cache
        ex = self._extractor
        if ex is None:
            return None
        try:
            names: set[str] = set()
            for path in ex.file_tree:
                if not path.endswith(".geometry"):
                    continue
                head, _, _ = path.rpartition("/")
                folder = head.rpartition("/")[2]
                if folder:
                    names.add(folder)
            self._geom_dirs_cache = names
        except Exception:  # noqa: BLE001
            return None
        return self._geom_dirs_cache

    def entry_by_name(self, name: str, ship_indexes: set[str]) -> CamouflageEntry | None:
        """同 :meth:`resolve_entry`（保留旧名，语义已改为「三级优先 + 真正通用回落」）。"""
        return self.resolve_entry(name, ship_indexes)
