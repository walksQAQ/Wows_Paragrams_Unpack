# 涂装（限定 / 通用）渲染：wows-toolkit 实现分析 + 本仓库改造设计

> 状态：设计与差距分析（2026-11-03）。上游参照 `landaire/wows-toolkit` @ `9ab2388`。
> 相关：`services/camo_service.py`、`services/geometry_service.py`、`ui/geometry_viewer.py`、
> `renderer/scene.py`、`ui/geometry_renderer.py`、`todo_list/New_function_of_camo_switcher.md`。

---

## 0. 结论先行

1. **wows-toolkit 的装甲查看器不模拟游戏的涂装着色器**。它把涂装解码成「逐部件最终 RGBA」，
   直接作为该网格的漫反射贴图上传；限定涂装与通用涂装的**渲染路径完全一致**，
   差别只在「发现 / 解析」阶段（来源不同、归属判定不同）。
2. 因此它切换涂装**不重建几何**，只换网格贴图（+ 可选 UV 变换），切换是毫秒级。
3. 本仓库现在「不可用」不是单点 bug，而是四层同时缺失：
   - 入口被 `CAMO_SWITCHER_ENABLED = is_debug_build()` 关掉（`ui/geometry_viewer.py:47`）；
   - 数据层**丢掉全部通用涂装**（实测 390 条 camo 里 289 条是「无 shipGroups 且无 targetShip」）；
   - 贴图选取规则与上游不一致（glass/net 未排除、`tiled=False` 也回落 hull/tile）；
   - 应用层把 camo 当成 `artMap` 整体替换且 artStrength 全置 1，丢掉舰船原有 art（舷号/图案），
     也没有任何 UV 变换、没有缓存 → 视觉错误 + 每次切换整船重解析（几十秒）。
4. 改造方向：**数据层对齐上游语义 → 新增解码/合成模块 → 应用层产出「逐 mfm stem 的覆盖层」→
   渲染层只换贴图**。INDEXED 走 artMap（放最终合成层），PBS 走 diffuseMap。

---

## 1. wows-toolkit 是怎么实现的

### 1.1 代码索引

| 位置 | 职责 |
|---|---|
| `crates/wowsunpack/src/export/camouflage.rs` | 解析 `camouflages.xml`：条目、colorScheme、UV 变换、shipGroups/targetShip；`CamouflageDb::get(name, ship)` 变体选择 |
| `crates/wowsunpack/src/export/ship.rs` | 发现涂装：`discover_mat_camo_schemes`（限定）/ `discover_universal_camo_schemes`（通用）/ `discover_expendable_camo_schemes`（消耗型）；`resolve_part_texture` |
| `crates/wowsunpack/src/export/camo_textures.rs` | `CamoSchemeInfo`（UI 元数据）、`CamoTextureSource`（懒解码单个 scheme）、legacy 文件名扫描 scheme |
| `crates/wowsunpack/src/export/texture.rs` | DDS 解码；`bake_tiled_camo_png`（zone mask 上色）、`zone_mask_fraction`、`discover_texture_schemes` |
| `crates/wows-toolkit-gpui/src/armor_viewer/camo.rs` | `build_active_camo`：camo 与底色合成三分支 |
| `crates/wows-toolkit-gpui/src/armor_viewer/upload_hull.rs` | 上传：`active_camo_textures` 按 mfm stem 覆盖 base albedo，UV 变换写进顶点 |
| `crates/wows-toolkit/src/armor_viewer/ui/tab.rs`、`popover.rs` | 涂装选择 UI（Stock + 限定置顶，通用/消耗/legacy 折叠分组） |

### 1.2 涂装从哪来（三源 + 一个兜底）

| 来源 | 判定 | 说明 |
|---|---|---|
| `ShipSpecific`（限定/专属） | `Vehicle.permoflages` → GameParams param → `Exterior.camouflage`（缺失时用 `unpeculiarCamouflage`）→ `camouflages.xml` | 只属于这艘船（或其皮肤）的永久涂装 |
| `Universal`（通用） | `species == MSkin` 且 `Exterior.isTileflage == true` | 全局 tile 涂装，所有船可用；**判据不是 `PCEC` 前缀** |
| `Expendable`（消耗型） | `species == Camouflage` 且 `Exterior.hidden == false` | 全局消耗涂装 |
| `LegacyScan`（兜底） | VFS 扫描 `content/gameplay/common/camouflage/textures/<stem>_<scheme>[_a].dds` | 已预上色、无需烘焙 |

细节：
- `ShipDestruction` species 是「击沉皮肤」，必须排除；
- 按 camo 名去重；
- 显示名 = `IDS_{PARAM_NAME_UPPER}` 本地化，回退到 camo 名；
- 一个 scheme 的 `CamoSchemeId` 只是它在**本船列表里的下标**，不持久化。

### 1.3 同名 camo 的多个变体：`CamouflageDb::get(name, ship_index)`

`camouflages.xml` 里同一个 camo 名可以有多条，靠 `shipGroups` / `targetShip` 区分。选择优先级
（`camouflage.rs:280-315`）：

1. `targetShip` 精确命中该船 → 用它；
2. `shipGroups` 里的组包含该船 → 用它；
3. 都不命中 → **只接受「既无 shipGroups 也无 targetShip」的真正通用条目**；
   绝不回落到别的船的定向变体（否则会用错船的贴图把船刷花）。

### 1.4 部件分类与贴图选取

`classify_part_category(mfm_stem)`（按 **mfm 名**，不是材质名）：

- 后缀 `_Hull` → `tile`（=hull）；`_DeckHouse` → `deckhouse`；含 `_Bulge` → `bulge`；
- `glass` → `glass`；`_wire` → `wire`；`_alpha`/`Razlom` → `net`；
- 国家码第 2 位：`G*`→`gun`（`GT*`→`torpedo`）、`D*`/`F*`→`director`、`A*`→`plane`、`R*`→`misc`；
- 其余 → `tile`。

`resolve_part_texture(textures, category, tiled)`（`ship.rs:2195-2222`）：

| 情况 | 结果 |
|---|---|
| `glass` / `net` | 永远 `None`（保持原样） |
| 该分类有显式贴图 | 用它 |
| 无显式 + `tiled == false`（整船手绘涂装） | `None` → 保持原样（手绘涂装只覆盖它列出的部件） |
| 无显式 + `tiled == true`（重复图案） | 回落 `tile`，再回落 `hull` |

实测数据（本机 `data/assets_data.db`，version `8871402`）验证了这条规则的必要性：

- `mat_Steel`（`tiled=0, use_color_scheme=0`）列出 hull/deckhouse/gun/director/plane/float/misc/bulge/wire；
- `Eagles_tile` / `Black_friday`（`tiled=1, use_color_scheme=1`）**只有** `tile` 一张贴图。

### 1.5 解码：一个 scheme → 逐 stem 的 RGBA

`decode_mat_scheme`（`camo_textures.rs:76-133`）：

1. 对每个 stem 求分类 → `resolve_part_texture` → DDS 路径；
2. 判断这张 DDS 是「zone mask」还是「真实手绘 albedo」：`zone_mask_fraction >= 0.90`
   （红/绿/蓝主导或近黑的像素占比）；
3. zone mask + 有 colorScheme → `bake_tiled_camo_png` 上色：
   - 红区→color1、绿区→color2、蓝区→color3、黑区→color0；
   - 颜色是**线性**空间，写回前转 sRGB；
   - 黑区语义随 `tiled`：`tiled=false` → α=0（透出底色），`tiled=true` → α=255（黑就是图案色）；
4. 真实手绘 albedo → 原样，但**强制 α=255**（DDS 的 α 存的是光泽/高度，不是覆盖度）。
   这样「带半透明 α 的只有烘焙出来的 zone mask」这条不变量成立，合成期可以靠 α 判直通。

### 1.6 合成：camo 贴图 vs 船底色（`build_active_camo`）

三分支（`armor_viewer/camo.rs:121-250`）：

| 分支 | 条件 | 做法 |
|---|---|---|
| zone-mask 直通 | camo 有 α<250 的像素，且该 stem 有底色 | 在 camo 分辨率上把 camo 合成到底色（α=0 的像素透出底色），**UV 变换烤进合成结果**并删除该 stem 的 UV 项 |
| 重着色 tile | `tiled && use_color_scheme` 且有底色 | 同上，但用底色的**高频亮度**调制：底色比邻域亮很多的地方（舷号、徽标）透出原色，平船体保持涂装色 |
| 不透明替换 | 其余 | α 全 255，保留 UV 变换交给 GPU 平铺 |

`use_color_scheme` 来自 XML 的 `<useColorScheme>` 布尔字段，**不是**「存在 colorSchemes 就算」。

### 1.7 上传与渲染

`upload_hull_meshes`（`upload_hull.rs:120-200`）：

- 键 = **mfm stem**；`active_camo_textures[stem]` 命中就顶替 `hull_textures[mfm_path]`（base albedo）；
- UV 变换**只在该 stem 命中 camo 时**应用（`uv*scale+offset`），否则沿用原 UV；
- 贴图亮度用 P95 亮度归一化（`tex_brightness`），避免深色涂装被光照压黑；
- 涂装**不改几何、不改材质数组**：装甲查看器用的是「贴图 + 简单光照」的网格管线，
  不是游戏里 INDEXED 的 albedoArray/tint/artMap 那套；
- 切换时只重新上传船体网格，不重新解析 `.visual`/`.geometry`。

### 1.8 选择与生命周期

- UI：`Stock（无涂装）` + 限定涂装平铺在最上层；通用 / 消耗 / legacy 各自可折叠分组
  （`tab.rs:3633-3695`）；
- 选中 → 后台 worker 解码（`CamoDecodeRequest` + 自增 `CamoRequestId`），主线程只应用
  「当前仍等待的那个 id」的结果，过期结果丢弃但纹理进缓存；
- 失败（worker 死掉 / 解码为空）→ 回落 Stock，并把 UI 选择也复位，避免「高亮着一个没显示的涂装」；
- 解码结果按 `CamoSchemeId` 缓存，切回已看过的涂装不再解码。

---

## 2. 本仓库现状 vs 上游：差距清单

| # | 症状 | 位置 | 与上游差异 | 影响 |
|---|---|---|---|---|
| 1 | 发布版没有涂装入口 | `ui/geometry_viewer.py:47,436-449` | 上游常开 | 功能对用户不可见 |
| 2 | 通用涂装全丢 | `services/camo_service.py:316` `_ship_group_match` | 上游有「真正通用条目」回落 | **实测 390 条里 289 条是通用条目，全被丢弃** |
| 3 | 消耗型涂装全丢 | `services/camo_service.py:454-468` | 上游按 species + `hidden` 扫描全表 | 少一大类可用涂装 |
| 4 | 限定涂装被拆成「配色1/2/3」多项 | `_build_exterior_schemes` | 上游一个 camo 一项（`<colorSchemes>` 取首词） | 同一涂装多个重复项，选到「无配色」项就变暗/变灰 |
| 5 | `use_color_scheme` 语义偏差（XML 回退路径） | `camo_service.py:192` | 上游读 `<useColorScheme>` | 把「有 colorScheme」当成「重着色」→ 该不透明的被当成重着色 |
| 6 | 部件贴图回落错误 | `services/geometry_service.py:782` | 上游 `resolve_part_texture` | 玻璃/网格被涂装盖住；手绘涂装把 hull 图集套到炮塔等部件（UV 不匹配） |
| 7 | 分类用材质名而非 mfm stem | `geometry_service.py:781`（`hm.material` 形如 `TL2_SHIPMAT_PBS_DeckHouse`） | 上游按 mfm 名 | 装备类别（gun/director/plane/torpedo）判不准 |
| 8 | UV 变换解析了但从未使用 | `camo_service.py` 只存不用 | 上游烤进合成或写进顶点 | tiled 图案错位/拉伸 |
| 9 | INDEXED 直接整体替换 artMap + artStrength 全 1 | `geometry_service.py:800-810` | 上游不用 artMap | 丢掉舰船原有 art（舷号/甲板图案）；强度与会原值不一致 → 视觉发灰/发平 |
| 10 | PBS 合成拿 INDEXED 的 32×32 占位当底色 | `geometry_service.py:823` + `docs/dds-format.md:84` | 上游底色是部件真实 albedo | 合成了个占位图，等于没合成 |
| 11 | 切涂装要整船重解析 | `ui/geometry_viewer.py:1136-1195` | 上游只重传贴图 | 每次几十秒 → 「不可用」 |
| 12 | 无解码缓存 / 无异步解码 | 同上 | 上游有 worker + 缓存 + 请求 id | 连点/来回切会互相覆盖 |
| 13 | 无 legacy 文件名扫描兜底 | — | 上游有 | 少数只有预上色贴图的涂装看不到 |

---

## 3. 改造设计

### 3.1 分层

```
camouflages.xml / exteriors / permoflages          （数据）
        │  CamoCatalog：条目 + 变体选择 + 来源
        ▼
CamoScheme（tiled / use_color_scheme / colors / uv / textures / origin）
        │  CamoDecoder：mfm stem → RGBA（zone mask 上色 / 原样强制不透明）
        ▼
CamoBake：camo RGBA + 底色图层 + UV → 最终图层（含 α 覆盖度）
        │
        ▼
MeshTextureOverride：{mfm_stem: layer} + 每网格 artStrength
        │
        ├── INDEXED → 替换 material_textures["artMap"]
        └── PBS     → 替换 material_textures["diffuseMap"] / texture_dds
```

**关键不变量**：覆盖层只按 mfm stem 索引；几何/材质数组不改；切换涂装 = 换覆盖表 + `set_scene`。

### 3.2 数据层（`services/camo_service.py`）

1. 新增 `CamoOrigin`：`none / ship_specific / universal / expendable / model`（`model` 保留现有皮肤变体）。
2. `resolve_entry(name, ship_indexes)`：实现 §1.3 的三级优先 + 真正通用回落；
   现有的 `_ship_group_match` 保留给 `entry_by_name`，语义改为「命中」而不是「唯一判据」。
3. `list_camos` 重写为三段：
   - 限定：`permoflages` → exterior → `resolve_entry`；无 `hullConfig/nodesConfig/peculiarityModels` 的走 `mat`，否则 `model`；
   - 通用：遍历 `exteriors`，`species == mskin` 且 `data_json.isTileflage == true`，`resolve_entry`；
   - 消耗：遍历 `exteriors`，`species == camouflage` 且 `not hidden`，`resolve_entry`；
   - 输出顺序：`无涂装` → 限定 → 通用 → 消耗；按 `origin` 分组供 UI 用。
4. 一个 camo 只产出一项（`<colorSchemes>` / `color_scheme` 取首词），删除「配色N」拆项。
5. XML 回退解析补 `<useColorScheme>` 布尔；DB 路径已有该列，直接用。
6. `resolve_part_texture(textures, category, tiled)` 移植到本模块（与上游同签名），
   供应用层调用；`classify_part_category` 已对齐，只需补 `float` 等实测出现过的键。

### 3.3 解码层（新文件 `services/camo_textures.py`）

```python
@dataclass
class CamoLayer:          # 一张最终贴图（部件 UV 空间）
    width: int
    height: int
    rgba: np.ndarray      # HxWx4 uint8；α = 覆盖度
    source: str           # 便于日志/探针

def decode_scheme(entry, stems, loader) -> dict[str, np.ndarray]
```

- `stems` 来自 `geom.hull_meshes + geom.mounts` 的 **mfm stem 去重集合**；
- zone mask 判定 + 上色沿用现有 `_bake_camo_art` 的向量化实现（它已对齐
  `bake_tiled_camo_png`，含 0.90 阈值与 sRGB 转换），补两点：
  - 真手绘 albedo 强制 α=255；
  - `tiled=false` 的黑区 α=0、`tiled=true` 的黑区 α=255（已有）。
- 结果按 `(entry.name, tuple(sorted(stems)))` 缓存（进程内 LRU，跨切船复用）。

### 3.4 合成层（新文件 `services/camo_composite.py`）

```python
def compose(camo_rgba, stock_rgba, *, uv, tiled, use_color_scheme) -> np.ndarray
```

- 目标分辨率 = `stock_rgba`（没有底色时用 camo 尺寸）；
- 采样 camo：`u' = u*uv.scale.x + uv.offset.x`（UV 烤进结果，GPU 不再是 tiled）；
- 三分支同上游：
  1. 有透明像素 + 有底色 → 按 α 合成（透出底色）；
  2. `tiled && use_color_scheme` + 有底色 → 用底色高频亮度（`smoothstep(0.10,0.30,dev)`）透出舷号/徽标；
  3. 其余 → 不透明替换。
- 输出统一 α=255（合成后的图层不再需要 α 语义），**供 INDEXED artMap 使用时单独保留一份覆盖度**
  （见 3.5）。

### 3.5 应用层（`GeometryService`）

新增（不修改 `apply_camo` 的对外签名，内部重写）：

```python
def build_camo_overrides(self, geom, scheme, extractor=None) -> CamoOverrides
```

`CamoOverrides = {stem: CamoLayer}` + `{mesh_name: art_strength(196,4)}`。

逐 mesh 处理：

- 取 `mesh.mfm_stem`（**新增字段**，见 3.8）→ 分类 → `resolve_part_texture`；
  `None` 就跳过（glass/net/手绘未覆盖的部件保持原样）。
- **PBS / other**：`diffuseMap`（及 `texture_dds`）= `compose(camo, mesh.texture_dds)`。
- **INDEXED**：
  - 底色图层 = 该 mesh 现有的 `artMap`（舰船艺术层，含舷号/甲板图案；512×512）；
  - `artMap_final.rgb = compose(camo, artMap.rgb)`；`artMap_final.a = max(camo.a, art.a)`；
  - `artStrengthMatIdArr[:,0] = 1.0`（只对这一个 mesh 的副本，不污染 `_material_full_cache`）；
  - `tint` 不动：着色器是 `c = mix(tint, albedo, k)` 再 `mix(c, art, am)`，am=1 时涂装色直接胜出。
  - 若无 artMap（或洋红占位）→ 直接以 camo 作为 artMap，α=覆盖度。
- 所有写入都作用在 `dict(...)` / `np.copy` 的副本上，**幂等**，切回 Stock 只需丢弃覆盖表。

> 待验证（P0 探针）：INDEXED 的 `v_uv` 是否就是涂装贴图期望的部件 UV（artMap 与 camo 同 UV 空间）。
> 用一条已知涂装（如 `mat_Steel`）在一艘 INDEXED 船上截图比对；若不一致，退路是 CPU 烘出
> 「部件 albedo」再叠加（见 §5 风险）。

### 3.6 渲染层

- GL 与 D3D 两条后端已经支持 `material_textures["artMap"]` / `["diffuseMap"]` 覆盖，
  只需保证：
  - `TEX_HINTS["artMap"]` 用 `repeat=True`（合成后已烤平铺，但边界采样仍需 wrap）；
  - `set_scene` 接受「覆盖表」而不是改 `geom` 本身（推荐）：
    `viewport.set_scene(geom, ..., camo_overrides=overrides)`；
  - 只换贴图时**不重新上传几何**（D3D 侧 `wsr_scene_set_mesh_texture` 或重建 mesh 但复用 VBO）。
- 若不想动渲染接口，最小方案：在调用 `set_scene` 前对 `geom` 深拷贝并写覆盖字段，代价是多一份内存。

### 3.7 UI / 生命周期（`ui/geometry_viewer.py`）

- 删除 `CAMO_SWITCHER_ENABLED` 门禁（入口常开）。
- 下拉改两级：`无涂装` + 限定置顶；`通用` / `消耗` / `独立建模皮肤` 用子菜单或分隔符分组
  （`QComboBox` 可用 `insertSeparator` + 前缀 emoji 或禁用项做分组标题）。
- 「加载」按钮只用于**换船 / 换独立建模皮肤（origin=model）**；
  材质涂装切换直接 `build_camo_overrides`（缓存命中 <100ms）→ `set_scene(camo_overrides=...)`，
  **不再整船 `load_ship`**。
- 解码放 `run_async`，带代数（现有 `_load_generation`）丢弃过期结果；结果进缓存。
- 失败/空结果 → 回落 Stock 并复位下拉，日志说明原因（`bus.log_message`）。

### 3.8 数据结构变更

| 位置 | 变更 |
|---|---|
| `HullMesh` / `MountMesh` | 新增 `mfm_path: str = ""`（构建时从分组 `mfm` 带入）+ `mfm_stem` 属性 |
| `CamoSchemeInfo` | 新增 `origin` 取值、`raw_name`（已存在）、去掉「配色N」语义 |
| `ShipGeometry` | 新增 `camo_overrides: dict[str, CamoLayer] = {}`（可选；也可完全外置） |

---

## 4. 落地顺序与验收

### P0 探针（先量再改）

脚本 dump（读 `assets_data.db` + 客户端 pkg，不写库）：

1. 目标船（`PJSB018_Yamato_1944`）当前能列出的条目 vs 上游规则能列出的条目（预期 2 → 十余条 + 通用数百条）；
2. `mat_Steel`（手绘不透明）、`Eagles_tile`（通用 tile + colorScheme）、
   `Alabama_Veteran_VL_Blue`（zone mask 直通）、某 permoflage 皮肤（`origin=model`）四类样本：
   - 解析出的 `tiled / use_color_scheme / colors / textures / uv`；
   - 每张 DDS 的尺寸、`zone_mask_fraction`、α 直方图；
   - 烘焙后各 zone 的像素占比与最终 RGB 均值（用于定位「全灰」是数据本身还是映射错）。
3. INDEXED 与 PBS 网格各取一个，打印 `v_uv` 范围与 camo 贴图期望 UV 是否同空间。

### P1 数据层（不碰渲染）

- `list_camos` 重写 + `resolve_entry` + `resolve_part_texture`；
- 单测：同名多 variant（targetShip 优先 / 组命中 / 真正通用 / 别船变体不得借用）；
- 验收：Yamato 列表包含 `mat_Steel`、`mat_HSF_Plane`、10 条 permoflages 皮肤、通用 tile 涂装。

### P2 解码 + 合成

- 新模块 + 单测（合成 4×4 合成用例：直通 / 重着色 / 不透明；UV scale≠1）；
- 验收：四类样本的最终图层 RGB 与游戏内观感一致（截图比对）。

### P3 应用 + 轻量切换

- `build_camo_overrides` + INDEXED/PBS 双路；`set_scene` 覆盖表；
- 验收：连续切换 5 个涂装，除首次解码外每次 <1s；切回「无涂装」无残留。

### P4 UI + 视觉核对（AGENTS.md §5）

- 入口常开、分组下拉、恒亮/深色/角色配色三套主题截图；
- 空态（无涂装可选）与真实数据态；
- 独立工具（模型查看器 / 独立涂装）冒烟。

---

## 5. 风险与取舍

| 风险 | 说明 | 应对 |
|---|---|---|
| INDEXED 的 UV 空间假设 | artMap 与 camouflages.xml 贴图是否同 UV | P0 探针验证；不成立则 CPU 烘「部件 albedo」（采样 albedoArray+tileIdx+offsetScale 还原 shader 结果）再叠加，代价高但可行 |
| 替换 artMap 会丢原有 art | 上游用「底色高频亮度」保留舷号 | 合成在 artMap 上做（art 就是我们的「底色细节」），并保留 `max(α)` |
| artStrength 全置 1 会放大原有 art | 若原值 <1 | 只在有 camo 覆盖的 mesh 上置 1；无覆盖的材质沿用原值（P0 打印原值分布） |
| `use_color_scheme` 语义 | 决定「重着色」还是「不透明替换」 | 以 `<useColorScheme>` / DB 列为准，不再按 colorSchemes 存在推断 |
| 大量通用条目 = UI 过载 | 289 条 | 分组 + 搜索（`QComboBox` 可编辑 + completer，注意 `theme.style_popup_view`） |
| 解码内存 | 512² RGBA ≈ 1MB/stem | 按需解码 + LRU；只解码实际用到的 stem |

---

## 6. 附：本仓库可直接复用的部分

- `services/camo_service.py::parse_camouflages` 的 XML 解析基本对齐上游，只需补 `<useColorScheme>`；
- `services/geometry_service.py::_bake_camo_art` 已是向量化 zone mask 上色，与
  `bake_tiled_camo_png` 语义一致（0.90 阈值、线性→sRGB、黑区 α 随 tiled），可直接搬到新模块；
- `_composite_camo_over_base` 的 α 混合是正确的，缺的是「重着色 tile 的高频细节透出」；
- 渲染层 `artMap` / `diffuseMap` 槽位、`_SLOT_BY_KEY`、索引数组合成（`_INDEXED_ROT_KEYS`）都已就绪。

## 7. 落地记录（2026-11-03）

按 §4 顺序实现完毕（P0 探针 → P4 UI），实际落点与偏差如下。

### 7.1 文件

| 文件 | 变更 |
|---|---|
| `services/camo_service.py` | `ORIGIN_*` 常量、`resolve_entry`（三级优先 + 真正通用）、`resolve_part_texture`、`classify_part_category` 补 `float`、`parse_camouflages` 补 `<useColorScheme>`、`list_camos` 重写为「permoflages→Exterior / 命中本船的裸条目 / 通用 / 消耗」四段、`permoflages_for_ship`、`_entry_with_colors` |
| `services/camo_textures.py`（新） | `CamoLayer` / `DecodedPart` / `zone_masks` / `zone_mask_fraction` / `bake_zone_mask` / `CamoTextureDecoder`（进程级 LRU）/ `decode_scheme` |
| `services/camo_composite.py`（新） | `resample`（双线性 + wrap + 烤 UV；恒等 UV 走 PIL）/ `compose` 三分支 / `rgba_to_dds_bgra` / `to_rgba_dds` |
| `services/geometry_service.py` | `HullMesh/MountMesh.mfm_path` + `mfm_stem`、`ShipGeometry.camo_cache`、`CamoTextureOverride`、`build_camo_overrides` / `apply_camo_overrides` / `_mesh_with_override`、`_camo_stock_rgba`（底色缓存）、`apply_camo` 改为兼容包装；删除 `_bake_camo_art` / `_composite_camo_over_base` / `_rgba_to_dds_bgra` |
| `ui/geometry_viewer.py` | 删除 `CAMO_SWITCHER_ENABLED` 门禁；下拉按来源分组（禁用标题项）；选中即预览（后台合成 + 代数防过期）；`_show_geom` 统一换场景；「加载」只用于换船 / 独立建模皮肤 |
| `renderer/texture.py` | `artMap` 采样改 `repeat=True`（合成层已烤平铺，边界仍需 wrap） |

### 7.2 与本文设计的偏差（有意为之）

1. **覆盖表用 `CamoTextureOverride`（已合成好的 DDS 字节），不是 `CamoLayer`**：合成结果
   在 `build_camo_overrides` 里一次落地，`apply_camo_overrides` 只做字段替换（4ms），
   避免每次应用都重跑 `rgba→DDS`。`CamoLayer` 仍是解码层的产物（`camo_textures.py`）。
2. **合成分辨率有上限**：船体 albedo 常是 4096²，按原分辨率合成 72 个 mfm 要 25s+/张
   4.6GB。`MAX_COMPOSITE_SIZE = 1024`，重着色分支的非船体部件用 `RECOLOR_MAX_SIZE = 512`
   （船体/甲板室保留 1024，舷号/甲板图案仍清晰）。
3. **重着色分支只在需要时解底色**：不透明替换（α 全 255 且非 `tiled && ucs`）既不读
   底色也不放大，直接输出涂装原图；同源贴图 + 同底色 + 同 UV 的部件共享一份结果。
4. **zone mask 判定加了「主色占优」约束**（≥ 另两通道 2 倍）：仅按「谁最大」会把
   `mat_Steel_01_a.dds`（140/145/151 的灰蓝手绘）整张判成蓝区并烘成纯色。
5. **INDEXED 不走重着色分支**：它的「底色」是 artMap（整张舰体涂装层）。
   若当细节透出 + `artStrength=1`，整船会变成 art 层的暗色剪影（实测：黑船 + 一块亮斑）。
   INDEXED 只允许直通（α=0 处保留 art）或不透明替换，见 `build_camo_overrides` 的
   `recolor = tiled and ucs and not indexed`。
6. **重着色分支 = 有界调制 + 极亮细节透出**：`k = clip(底色亮度/邻域模糊, 0.75, 1.25)` 调制
   涂装色（甲板/舷侧结构以亮暗呈现），只有 `ratio ≥ 1.8` 的极亮细节（白舷号/徽标）按
   `smoothstep(1.8, 2.8)` 最多透出 70% 原色。早期按「差值与底色混合」实现，在结构密集的
   贴图（航母飞行甲板、舷侧细节）上原图会占据绝大部分面积 —— 涂装等于没套上。

### 7.3 实测（大和 `PJSB018_Yamato_1944`，72 个可覆盖 mfm）

| 涂装 | 首次合成 | 换另一个 | 切回已看过 | 应用 | 覆盖表内存 |
|---|---|---|---|---|---|
| `mat_Steel`（手绘不透明） | 0.7s | — | 0s | 4ms | 4MB（2 张） |
| `camo_1_tile`（tile + 重着色） | 5.7s | 3.5s | 0s | 4ms | 31MB |
| `camo_economic_tile` | — | 3.5s | 0s | 5ms | 31MB |

对照：改造前每次切换都要整船重解析（实测 ~185s）。

### 7.4 D3D 后端「整船发黑」的真凶：未压缩贴图只拷了 1/16

改造初期实测「涂装船整船发黑、只有一小块亮斑」（中途岛 PBS），原因不在合成，而在
`native/src/renderer.cpp::format_pitch()`：

```cpp
if (fmt >= DXGI_FORMAT_BC1_UNORM && fmt <= DXGI_FORMAT_BC7_UNORM_SRGB)  // 71..99
    fp.block_w = fp.block_h = 4;
```

`B8G8R8A8_UNORM = 87`、`B8G8R8X8_UNORM = 88`、`B8G8R8A8_UNORM_SRGB = 91` 都落在 71..99 里
⇒ 1024² 的未压缩贴图被按 4×4 块处理：`rows = h/4 = 256`、`src_row = w = 1024`，
只 `memcpy` 256×1024 = 256KB / 4MB（**6.25%**），其余纹素保持未初始化（黑）。

修法（两处，缺一不可）：

1. `renderer/texture.py::build_texture_spec` 把未压缩 DDS（本仓库写的是 BGRA 字节序）
   转成 **R8G8B8A8（DXGI 28/29）** 再交给 DLL —— 28/29 不在 71..99，走「1×1 块」分支；
2. `native/src/renderer.cpp::format_pitch` 改成按具体 BC 格式 `switch`（不再用范围判断），
   这样重建 DLL 后 BGRA8 也不会再踩坑。

> GL 后端（`ui/geometry_renderer.py::_upload_texture`）仍按 **BGRA** 解释未压缩 DDS，
> 所以 DDS 字节本身**不要**改成 RGBA——只在 D3D 的 `build_texture_spec` 里转。

### 7.5 尚未完成 / 未覆盖

- **INDEXED 的 UV 空间**（§5 风险表首行）：结构性验证通过（artMap 被替换、`artStrength`
  置 1 且只改副本、场景槽位齐全），但**没有截图比对**——本机无头环境（`offscreen` +
  `WA_DontShowOnScreen`）里 GL/D3D 视口都不出图（截到的是背景）。需要在有桌面的环境里
  用一艘 INDEXED 船（如 `FSB101_Aquitaine_White`）切 tile 涂装目视确认。
- **legacy 文件名扫描兜底**（§1.2 `LegacyScan`，差距表 #13）未实现：只有预上色 DDS、
  没有 `camouflages.xml` 条目的少数涂装仍看不到。它不属于 §3.2 的三段来源，单独做更合适。
- 4096² artMap 合成后按 1024/512 落地，舷号细节会比游戏内软一些；若观感不可接受，
  把 `MAX_COMPOSITE_SIZE` 提到 2048（代价是每套涂装覆盖表 ×4 内存、首次合成时间 ×2~3）。
- UI 三套主题截图只完成了「无头可出图」的部分（下拉分组结构、禁用标题项、选中即时预览
  的日志/状态），GL/D3D 渲染区本身在此环境截不到图。
