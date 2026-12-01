<!-- markdownlint-disable MD032 -->
# AGENTS.md — 仓库记忆

本文件是给 AI 助手/新贡献者的**项目长期记忆**：约定、红线、常见坑。改代码前先读这里。
细节设计文档见 [docs/ui-design-system.md](docs/ui-design-system.md)。

---

## 1. 项目速览

PySide6 桌面工具：从《战舰世界 / Korabli》客户端提取并分析游戏数据（舰船、模块、火炮、弹药、飞机、消耗品、升级品、舰长等），支持 Lesta 与 Wargaming 双服务器。

| 目录 | 职责 |
|---|---|
| `main.py` | 入口：字体、调色板、全局 QSS、主题应用 |
| `app/` | 应用上下文、配置（`config.py`）、信号总线（`signals.py`） |
| `services/` | 数据服务：数据库、解析、导出 |
| `presenters/` | 数据 → 视图模型 |
| `models/` | 数据模型、名称映射 |
| `ui/` | 全部界面；`ui/widgets/` 为自绘控件与主题组件 |
| `utils/` | 主题（`theme.py`）、路径、子进程工具 |
| `uncode_assets/` | assets.bin / PKG / IDX 等二进制解析与其独立 GUI |
| `resources/styles/main.qss` | 全局样式表（`@token@` 占位符） |

**验证环境**：一律用 `.venv\Scripts\python.exe`（系统 Python 缺依赖）。

---

## 2. UI 约定（改界面必读）

### 2.1 颜色只能来自主题 token

- 所有颜色必须走 `utils/theme.py` 的 token（`theme["key"]` / `theme.qcolor("key")` / QSS 里的 `@key@`）。
- **禁止**在业务代码里写死十六进制色值。
- QSS 块必须用 `theme.qss(...)` 或 `theme.bind(...)` 包裹，否则 `@token@` 不会被替换。

### 2.2 主题 = 深浅模式 × 角色配色

- 深浅：`auto` / `light` / `dark`；角色配色：见 `utils/theme.py` 的 `SKINS` 注册表。
- 角色配色**只替换整份调色板**，不含任何纹样/立绘/水印；界面结构（网格、切角、辉光）在所有主题下完全一致。
- 启用角色配色时 `theme.dark` 恒为 `False`。
- 所有调色板（`_LIGHT` / `_DARK` / 各角色）的**键集必须完全一致**，新增 token 时每份都要加。
- **角色配色仅在源码/调试运行时可用**：`skin_ids()` 在 Nuitka 编译的发布版里返回空元组，因此发布版的下拉里只有 auto/light/dark，配置文件里写皮肤 id 也会被 `get_skin()` 判为不可用并回落到普通深浅色。

### 2.3 圆角规则（2026-10 明确）

- **没有特殊造型的普通控件一律圆角**：滑条、输入框、下拉框、普通按钮、数值框、滚动条滑块、分组框等。半径集中在 `resources/styles/main.qss`（3–7px），不要在各个页面重复定义。
- **只有带斜角切割的专用控件才有直角/切角**：`SciFiPanel`、`SciFiButton`、`HoloDialog` 外框等，由自绘代码实现，不受 QSS 圆角影响。
- 判断标准：这个控件是不是"光学结构"的一部分？不是 → 圆角。

### 2.4 装饰要素不得影响数据

- 底纹、光带、品牌标识**只能出现在背景层**（`HoloBackdrop` 的底图上），即所有面板之下，绝不覆盖任何文字或数值。
- **禁止**用置顶叠加层（`raise_()` 之后绘制）去盖文字实现"水印感"。
- 角色主题**只改配色**；唯一允许保留的结构性空间是「立绘预留位」（`ui/widgets/skin_art.py` 的 `SkinArtSlot`），它只占横向空间、不绘制内容，也不接收鼠标。
- **唯一允许的颜色叠加**：舰长技能、舰船配件等图标格子的深色底——因为游戏图标是白色单色图形，浅色主题下必须有高对比底才能看清。
- 半透明只作用于**背景层**；禁止 `setWindowOpacity`（会把文字一起淡化）。

### 2.5 图标按钮（技能/配件/升级品/信号旗）

- 底色在深浅两套主题下**都保持深色**，白图标对比度 ≥ 9:1。
- 三态靠亮度分档 + 亮色描边表达，不靠把底色刷亮。
- 相关 token：`icon_btn_bg` / `icon_btn_bg_hover` / `icon_btn_checked` / `icon_btn_border` / `icon_btn_border_hi` / `icon_btn_text` / `icon_btn_text_hi`。

### 2.6 模型查看器左栏（部件列表 / 装甲结构）

- 左栏是 `QStackedWidget`，两块列表**互斥显示**：`PartsTreePanel`（模型部件）+ `ArmorTreePanel`（装甲结构），由右栏「显示船体 / 显示装甲」切换（两者本就互斥，`_show_side_page` 负责翻页）。
- **不要**把装甲结构树塞回右栏：右栏是固定 330px 宽的控件堆栈，多一个 `stretch=1` 的列表会把其它分组挤成缝、列表本身只剩几行。
- 右栏布局末尾必须保留 `addStretch(1)`，否则隐藏/新增控件会让各分组之间冒出随机空隙。

### 2.7 舰载机模型（3D 查看器）

- **数据口径**：`ship_module_aircraft` 的 `plane_name` 就是 `plane_basic_info.plane_id`；
  「完全体」= 每个 `plane_type` 取 `module_variant` **最大**的一条（stock → top），见
  `GeometryService.aircraft_for_ship(ship_id, elite=True)`。
- **模型目录**：`entity_snapshots`（`entity_type='plane'`）的 `data_json.model` 父目录；
  目录不存在时回退 `<目录>_proto`（游戏内实际用的共享模型），再按机型编号前缀兜底，
  见 `plane_model_folder`。少数老机型客户端未随包几何 → 跳过并在日志里给警告。
- **船模式**：右栏「载入舰载机（完全体 N 型）」开关（有舰载机数据才显示，默认勾选）。
  摆放**严格照客户端口径**（`AirPlanes/AirplaneUtils.arrangeSquadronsOnDeck` +
  `pAA084324/DeckLaunchpad.Deck.__init__`，反编译确认）：
  1. 机队顺序取 `flightControl.squadrons`（如 `['Fighter','Bomber','Dive']`；
     **Bomber=鱼雷机、Dive=轰炸机**，见 `PLANETYPE_2_CONSUMABLE` 的对应）；
  2. 每队目标架数 = `arrangeSize`（为 -1 时用 `attackerSize`）；
  3. 逐**轮次**分配（每轮按机队顺序各加一架），直到用满 `airArmament.deckPlaceCount`
     ——兰利 8 位 → 3 战斗机 + 2 鱼雷机 + 2 轰炸机（第 8 位空着）；
  4. 停机位**按机队连续占用**：`HP_Deck_00..` 从**船尾**（`HP_DeckLand` 侧）往船首排，
     一队占一段（不是几型交替）。
  实现见 `GeometryService.aircraft_deck_slots()`（没有 `flightControl` 数据时才回退
  「机型循环填满」）。飞机网格是解析期生成的 ⇒ 切换开关会重新解析整艘船。
- **朝向**：机型几何与自身骨架同向（`HP_Air_enginelight_*` 在机头 +Z、螺旋桨也在模型
  +Z），所以**不要**套挂载用的 `Root_BlendBone`——SBU/BTD 的 rb 是 Z 镜像，套上会把
  机头拧到机尾（停到甲板上就变成机尾朝船首）。船体 **+Z 是船首**
  （`*_Bow.geometry` 在 +Z，`*_Stern.geometry` 在 -Z），所以不套 rb 正好朝船首起飞方向。
- **弹药**：`plane_basic_info.bomb_name` 就是这型飞机挂的弹药（火箭弹/炸弹/鱼雷都存这里），
  模型取该弹药 `entity_snapshots.data_json.model` 的父目录，挂在机型骨架的
  `HP_Air_rocket_*` / `HP_Air_bomb_*` / `HP_Air_torpedo_*` 节点上
  （见 `GeometryService.plane_armament`），**每个实例各挂一份**。
- **部件树层级**：`MountMesh.part_group` 存 `"/"` 分隔的分组路径，最终是
  「舰载机 → 机型 → 弹药」三级（`PartsTreePanel` 支持多级路径；括号里显示
  架数/枚数而不是网格行数）。别再把弹药做成和机型并列的一级分组——那样看着
  像"只有一架带弹"。
- **飞机模式**：详情面板「舰载机」卡片的 `3D 模型 → 查看` 调
  `GeometryViewerDialog.open_aircraft(ship_id, plane_id)`，只载入飞机（含弹药）、
  按机身长度排成一行（部件树按机型分组），退出时通过 `open_ship` / 切船自动复位。

### 2.8 涂装（3D 查看器的涂装切换）

设计/差距分析见 [docs/camo-rendering-design.md](docs/camo-rendering-design.md)。分层固定为
「数据（`CamoService`）→ 解码（`services/camo_textures.py`）→ 合成（`services/camo_composite.py`）
→ 覆盖表（`GeometryService`）→ 渲染（只换贴图）」。

- **来源**（`CamoSchemeInfo.origin`）：`none` / `ship_specific`（permoflages → Exterior →
  camouflages.xml）/ `universal`（`species==MSkin` 且 `data.isTileflage`）/ `expendable`
  （`species==Camouflage` 且 `hidden==false`）/ `model`（带 hullConfig/nodesConfig/
  peculiarityModels 的皮肤，**要重载模型**）。贴图层涂装一律 `is_texture_camo == True`。
- **同名 camo 变体**只用 `CamoService.resolve_entry`：targetShip 精确 → shipGroups 命中 →
  **真正通用条目**（既无 targetShip 也无 shipGroups）。绝不回落到别的船的定向变体。
- **部件分类按 mfm stem**（`HullMesh/MountMesh.mfm_path` → `mfm_stem`），不按材质名；
  贴图选取只用 `resolve_part_texture`：玻璃/网格永不覆盖，非 tile 涂装不给未列出部件补图，
  tile 涂装才回落 `tile`→`hull`。
- **切换涂装不许重新解析几何**：`build_camo_overrides` 产出 `{mfm stem: CamoTextureOverride}`，
  `apply_camo_overrides` 返回**几何副本**（原始几何保留 ⇒ 切回「无涂装」= 显示原几何）。
  PBS 换 `diffuseMap`/`texture_dds`；INDEXED 换 `artMap` 并把该 mesh 的
  `artStrengthMatIdArr[:,0]` 置 1（只改副本，别污染 `_material_full_cache`）。
- **α 语义**：只有烘焙出来的 zone mask 带覆盖度 α（`tiled=false` 黑区 α=0 透出底色，
  `tiled=true` 黑区 α=255 是图案色）；真实手绘 albedo 一律强制 α=255。
  `compose()` 输出 α=255，INDEXED artMap 另用 `max(涂装α, 原artα)`。
- **INDEXED 不许走「重着色」分支**：它的「底色」是 artMap（整张舰体涂装层，不是
  「平坦船体 + 高频舷号」）。把 art 层当细节透出，再配上 `artStrength=1`，
  结果是整船变成 art 的暗色剪影（实测：黑船 + 一块亮斑）。INDEXED 只允许
  直通（α=0 处保留 art）或不透明替换（涂装整片覆盖 artMap）。
- **重着色 tile = 有界调制 + 极亮细节透出**：`k = clip(底色亮度/邻域模糊, 0.75, 1.25)` 调制涂装色，
  只有 `ratio ≥ 1.8` 的极亮细节（白舷号/徽标）按 `smoothstep(1.8, 2.8)` 最多透出 70% 原色。
  **不要**用「按差值把原色混回来」的写法：结构密集的贴图（航母飞行甲板/舷侧）会让原图占据
  绝大部分面积，涂装等于没套上。
- **分辨率上限**（性能/内存）：合成通用上限 `MAX_COMPOSITE_SIZE=1024`，重着色分支的
  非船体部件 `RECOLOR_MAX_SIZE=512`；船体/甲板室保留 1024。实测大和（72 个 mfm）：
  手绘涂装 0.7s、tile 涂装首次 5.7s / 换第二个 3.5s / 切回已看过 0s、`apply` 4ms。
- **zone mask 判定要求主色通道明显占优**（≥ 另两个通道 2 倍）：按「谁最大谁就是 zone」
  会把灰蓝手绘贴图（`mat_Steel_01_a.dds` 140/145/151）整张判成蓝区、烘成纯色。
- **缓存**：贴图解码按 (路径, 配色, tiled) 进程级缓存；覆盖表按涂装存在 `geom.camo_cache`
  （≤3 套）；底色图层按**贴图字节对象**存在 `GeometryService._camo_stock_cache`（≤96MB，
  随 `load_ship` 清理）。别按 `mesh.texture_path` 缓存——INDEXED 的 `texture_path` 是共享
  albedoArray，而底色是每个部件不同的 artMap，会串用别的船的艺术层。
- **下拉分组标题**：只给条目设 `~ItemIsEnabled` 不够——Qt 仍会在禁用行上画悬停底色，
  看起来像可选项。分组标题行由 `_CamoGroupHeaderDelegate` 自绘（细分隔线 + 弱化文字，
  忽略 hover），`UserRole` 为 `None` 即视为标题行；选中标题行不会改变当前涂装。


---

## 4. 常见坑（踩过的）

| 坑 | 说明 |
|---|---|
| QSS 能力边界 | 不支持 `box-shadow` / `transition` / `transform` / `backdrop-filter` / `letter-spacing` |
| `QPen(col, w, cap=...)` | PySide6 非法，必须用 `QPen(col, w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)` |
| `WA_StyledBackground` | 纯 `QWidget` 子类必须设置，否则 QSS 的 `background-color` 静默不绘制 |
| 内联样式优先级 | `widget.setStyleSheet()` > `app.setStyleSheet()`；`QPalette.Highlight` 又压过 QSS 的 `::item:selected` |
| 弹出列表必须自带不透明底 | 全局 QSS 为了让列表融进面板把 `QListView` 设成 `transparent`；`QCompleter` 的 popup 是**独立顶层窗口**，透明 = 什么都不绘制 = 黑块 + 深色文字不可读。新建 completer 后必须调 `theme.style_popup_view(completer.popup())` |
| 父控件绘制会被子控件覆盖 | 装饰必须画在内容区之外的空带里，或退回背景层 |
| 切角是斜的 | 内容四角必须满足 `x + y >= 2*MARGIN + chamfer`，否则控件从切掉的角穿出；用 `SciFiPanel.content_margins()` |
| `apply_theme()` 不广播 | `main.apply_theme()` 单独调用不会发 `theme_changed`，自绘控件缓存会滞留旧色；只有 `application.set_theme_mode()` 会广播 |
| `compileall` 触发 qrc 重建 | `resources/__pycache__` 曾被打进资源包；`.pyc` 与缓存目录已在 qrc 生成脚本里排除 |
| 子进程约束 | spawn 下 worker 必须是模块级函数、参数可 pickle、子进程内无 Qt 事件循环；打包必须 `multiprocessing.freeze_support()` |
| 输出路径必须校验落点 | `.idx`/`.pkg` 条目名与游戏数据字段都是外部输入，可直接 `Path / name` 或 `os.path.join` 会被 `../`、反斜杠、盘符前缀带出输出目录（任意文件写入）。一律用 `utils.path_utils.safe_join(base, *parts)`，越界抛 `ValueError` |
| 部件树 key 必须与后端一致 | `hull:i` / `mount:i` 由 `GeometryViewport.set_scene` 与 `renderer/scene.py::build_scene` 按**生成顺序**分配，左侧 `PartsTreePanel` 与两套后端共用这套 key；改生成顺序或再跳过某类网格会让勾选错位/指向不存在的网格（损坏网格改为「默认隐藏」而不是丢弃） |
| 网格 key 不能被贴图 key 覆盖 | `renderer/scene.py::_build_mesh` 内部的局部变量 `key` 是**贴图** key（`t12` 之类）。新增参数误命名成 `key` 会让全部网格 key 变成贴图 key ⇒ 大量重名 ⇒ DLL 同名网格就地替换（模型炸开/错乱、`set_mesh_visible` 全失效）。显式网格 key 参数必须叫 `mesh_key`，并统一经 `_KeyGen.take()` 去重 |
| `ItemIsAutoTristate` 会向下传染 | 部件树的父行**不能**加 `Qt.ItemIsAutoTristate`：程序里把父项设成 `PartiallyChecked` 时 Qt 会把它写给所有子项 ⇒ 取消任意一行都会让"隐藏集合"变成全集（整个模型消失）。级联与父项汇总由 `PartsTreePanel` 手工处理 |
| 递归删除必须先认目录 | `rmtree` 的目标若由「exe 同级 / 数据目录」推出来，删除前要确认它确实是本程序的产物（例：旧工具的 `content/` 根下必有 `GameParams*.data`）。否则把解包器 exe 放进客户端或 `res_unpack/` 旁边，一次「加载数据」就会连带删掉整棵 `content/` 资源树 |
| 解包落点必须收进 `res_unpack` | 客户端目录内只能落在 `<客户端>/res_unpack/`：客户端根自动改指，客户端内其它位置直接拒绝；另一个客户端（根或子目录）一律拒绝；普通目录自动套一层 `res_unpack`。规则集中在 `ui/unpacker_dialog.py::_resolve_output_dir`。判「是不是客户端根」只看目录自身（主程序名，或 `res_packages/` + `bin/` 并存），**不能**用 `detect_wows_type` 的递归探测——`res_unpack/` 里解包出的 `bin/` 会让它把自己的产物误判成客户端 |
| Qt 对象被 GC | 冒烟脚本里窗口必须用列表持有引用，否则 C++ 析构可能崩溃（`0xC0000409`） |
| 中文乱码 | PowerShell 内联 here-string 经管道传给 Python 会变 `?`；复杂脚本写成 UTF-8 `.py` 文件再执行 |
| 启动闪小窗 | 自绘控件在 `__init__` 里对**还没有父控件**的自己调 `setVisible(True)`，会让它先变成一个独立的顶层窗口（12×12 闪一下）。构造期只在需要隐藏时 `setVisible(False)`，显示交给布局；给控件设显隐要放在 `layout.addWidget()` 之后 |
| D3D 视口鼠标悬停没反应 | `D3DViewportAdapter`（原生子窗口 + `WA_PaintOnScreen`）不会自动收到「无按键移动」：Qt 默认只在按住鼠标时发 `mouseMoveEvent`，所以装甲厚度提示 / 悬停高亮全军覆没而**点击选中仍然正常**。`D3DViewportAdapter.__init__` 里必须 `setMouseTracking(True)` |
| D3D 后端未压缩贴图只拷 1/16 | `native/src/renderer.cpp::format_pitch()` 原来用 `fmt >= DXGI_FORMAT_BC1_UNORM(71) && fmt <= DXGI_FORMAT_BC7_UNORM_SRGB(99)` 判断块格式，而 `B8G8R8A8_UNORM(87)` / `B8G8R8X8_UNORM(88)` / `B8G8R8A8_UNORM_SRGB(91)` 都落在这个区间 ⇒ 被当成 4×4 块：`rows=h/4`、`src_row=w`，只拷 1/16 的字节，其余纹素保持未初始化（黑）。涂装合成图是未压缩 BGRA，实测表现就是「整船发黑 + 只有一小块亮斑」（中途岛实测）。`renderer/texture.py` 现在把未压缩 DDS 转成 `R8G8B8A8(28/29)` 上传（GL 路径仍按 BGRA 读，不要一起改），原生侧也已改成按具体 BC 格式 switch |
| 加载遮罩不能叠在 D3D 面上 | D3D 视口（`RenderView`）是 `WA_PaintOnScreen` 原生子窗口，Qt 自绘控件叠在它上面无法可靠合成：进度文字会留鬼影，上传早在 0.1s 内结束、屏幕上却一直停在旧百分比（`正在上传到 GPU 172/215（80%）`，实测被当成卡死）。D3D 后端不叠遮罩：加载文字写右侧面板状态区，上传进度走面板进度条（`RenderView.scene_upload` → `GeometryViewerDialog._on_scene_upload`）；遮罩只给 OpenGL 后端用 |
| 重载期间别先清场景 | 3D 查看器加载/重载**不要**先 `viewport.clear_scene()`：解析一艘船几十秒，渲染区整段全黑，看起来像卡死。保留上一帧模型，新场景上传时一次换掉；只有加载失败/关闭时才清 |
| `stretchLastSection` 会吃掉横向滚动条 | `assets.bin` 浏览器文件树（`uncode_assets/gui.py`）的最后一列若用 `stretchLastSection`，列宽之和恒等于视口 ⇒ 横向滚动条永远不出现，长文件名 / 深层目录只能拖中间分隔线才看得全。名称列改由 `_content_column_widths` 按内容（含层级缩进、遍历含折叠节点）算宽、类型列手工补满余量（`_fit_tree_columns`），用户拖分隔线后由 `_on_section_resized` 记住并继续维护类型列 |
| 「本地化缺失」口径 | 只认「语言文件里**没有该键**」。键存在但译文为空/只有一个空格/原样回填 `IDS_xxx` 只算"未翻译"，**不算**缺失——这类条目在列表/详情名称后标「⚠ 未翻译」，由 `utils/loc_status.py` 统一文案与判定。语言文件侧仍以 `lang_zh=''` 写进 `name_mappings`（保留键存在性、不覆盖已有译名），读取侧（Python 真值判断、SQL 一律 `COALESCE(NULLIF(lang_zh,''), ...)`）自动回退。判断缺失用 `nm.id IS NULL`，不要用 `TRIM(lang_zh)=''` |

---

## 5. 验证流程
1. 全量语法检查（排除 `.venv` / `__pycache__` / `_decompile`）：
   ```powershell
   .venv\Scripts\python.exe -c "import pathlib,py_compile,os; ..."
   ```
2. 界面改动必须**实际渲染截图**核对，而不是凭代码推断：
   - `WA_DontShowOnScreen` + `windows` 平台可无窗口抓图；
   - 覆盖三套主题（`light` / `dark` / 皮肤）；
   - 覆盖空态与真实数据态。
3. 真实数据验证路径：
   - `ship_basic_info` 里按 `shiptype='Battleship'` + `group_status_key NOT IN ('disabled','unavailable')` 取 `ship_id`；
   - 发信号：`bus.folder_selected.emit("Ship")` → `bus.file_selected.emit("Ship", ship_id)`。
4. 主题往返切换（含角色配色）后，确认调色板、立绘预留位显隐、配置保存都正确，并恢复用户原配置。
5. 独立工具（模型查看器 / 资源浏览器 / 场景浏览器 / 版本比对 / 解包器 / 计算工具）改动后要逐个实例化冒烟。

---

## 6. 版式 PSD

`docs/ui/` 下有从代码渲染导出的分层 PSD（浅色 / 深色 / 角色主题各一份），图层名格式
`分区 / 元素  @token@`。用途与回填流程见 [docs/ui/README.md](docs/ui/README.md)。

配色或布局改动后重新导出：

```powershell
pip install psd-tools        # 仅生成 PSD 需要，不是运行依赖
.venv\Scripts\python.exe scripts\gen_ui_psd.py
```

⚠️ PSD 的**图层名必须是纯 ASCII**：psd-tools 用 macroman 写图层名，中文会直接抛
`UnicodeEncodeError`。中文说明请画进图层像素或写在文档里。
