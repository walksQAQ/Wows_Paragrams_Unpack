"""
geometry_viewer.py —— 3D 模型查看器（独立顶层窗口）。

复刻穿深计算器的集成模式：独立 QDialog + 懒创建单实例 + 后台线程加载 +
bus.log_message + theme.bind。含装甲厚度图例与显示开关。

渲染后端由 :func:`resolve_viewport_backend` 决定：**源码模式默认 D3D11**
（``renderer`` + ``wows_renderer.dll``），发布版仍走 OpenGL。

涂装切换（查看舰船不同皮肤）常开：贴图层涂装（限定 / 通用 / 消耗型）只换材质贴图，
切换不重新解析几何；独立建模皮肤（origin="model"）才需要重新载入模型。
"""

from __future__ import annotations

import os
import threading

from PySide6.QtCore import Qt, QSettings, Signal, QTimer, QSize
from PySide6.QtGui import QPainter, QColor, QPen, QPixmap, QIcon
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QComboBox, QCompleter,
    QPushButton, QCheckBox, QWidget, QProgressBar, QFileDialog, QMessageBox,
    QSlider, QSplitter, QStackedWidget, QToolTip, QStyledItemDelegate,
    QStyleOptionViewItem,
)

from app.signals import bus
from utils.theme import theme
from utils import ship_badge
from utils.threading_utils import run_async
from utils.path_utils import get_data_dir
from utils.mem_info import memory_suffix
from models.collision_materials import ARMOR_COLOR_SCALE, zone_display

from ui.widgets.armor_tree import ArmorTreePanel
from ui.widgets.dialog_style import PRIMARY_BTN_QSS, HoloDialog
from ui.widgets.parts_tree import PartEntry, PartsTreePanel


#: 舰船下拉里徽章图标边长（px）
SHIP_BADGE_SIZE = 18
#: 3D 视口后端开关（环境变量）：``1``/``d3d`` 强制 D3D11，``0``/``gl`` 强制 OpenGL。
VIEWPORT_BACKEND_ENV = "WSR_USE_D3D_VIEWER"


def _strip_vertices(shape_name: str) -> str:
    """渲染集形状名去掉 ``.vertices`` 后缀（`BowShape.vertices` → `BowShape`）。"""
    return shape_name[:-len(".vertices")] if shape_name.endswith(".vertices") else shape_name


#: 合并进同一网格的「附加形状」标记 → 排序权重（越大越靠后，主形状永远在前）
_SHAPE_MARKERS = (("_patch_", 1), ("_hide", 2), ("_in", 3))


def _shape_rank(shape_name: str) -> int:
    """形状名排序权重：主形状 0 → patch 1 → hide 2 → in 3。

    同一材质的多个形状会被合并成一个网格，合并顺序来自图元出现顺序，不保证
    主形状在前（有船的第一个图元就是 patch 补片）。这里按语义排序，让行标题
    显示真正的主体形状，附加形状用 ``+N`` 表示。
    """
    low = shape_name.lower()
    for marker, rank in _SHAPE_MARKERS:
        if marker in low:
            return rank
    return 0


def _sorted_shapes(shape_names) -> list[str]:
    """去 ``.vertices`` 并按「主形状优先」排序的形状名列表。"""
    shapes = [_strip_vertices(s) for s in (shape_names or []) if s]
    return sorted(shapes, key=lambda s: (_shape_rank(s), len(s), s))


def resolve_viewport_backend() -> tuple[str, str]:
    """决定 3D 视口渲染后端，返回 ``(kind, note)``。

    ``kind``：``"d3d"``（D3D11）或 ``"gl"``（既有 OpenGL 后端）。
    ``note``：需要提示给用户的回退说明，无需提示时为空串。

    判定顺序：

    1. :data:`VIEWPORT_BACKEND_ENV` **显式**指定时完全听从，不做自动回退
       （排障时可直接看到「DLL 缺失」的确切报错）；
    2. 未指定时**默认使用 D3D11**（源码模式与发布版一致）；
    3. 找不到 ``wows_renderer.dll`` 时自动回退 OpenGL 并给出提示
       （发布包未随包 DLL 时也能正常跑，不会因一个 DLL 缺失而打不开查看器）。
    """
    env = os.environ.get(VIEWPORT_BACKEND_ENV, "").strip().lower()
    if env in ("0", "false", "no", "off", "gl", "opengl"):
        return "gl", ""
    if env in ("1", "true", "yes", "on", "d3d", "d3d11"):
        return "d3d", ""

    from renderer.api import find_library

    if find_library() is None:
        return "gl", (
            "未找到 wows_renderer.dll，3D 视口已回退 OpenGL。"
            "构建：cmake -S native -B native/build && cmake --build native/build --config Release"
        )
    return "d3d", ""


class _Spinner(QWidget):
    """转圈加载指示器：paintEvent 画旋转弧线 + QTimer 驱动（不依赖 QProgressBar 动画）。"""

    def __init__(self, parent=None, size: int = 56, color=None):
        super().__init__(parent)
        self._angle = 0
        self._color = QColor(color) if color is not None else theme.qcolor("accent")
        self.setFixedSize(size, size)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._step)

    def _step(self):
        self._angle = (self._angle + 12) % 360
        self.update()

    def start(self):
        self._timer.start(28)

    def stop(self):
        self._timer.stop()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(self._color, max(3.0, self.width() * 0.07))
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        m = max(4.0, self.width() * 0.12)
        rect = self.rect().adjusted(int(m), int(m), -int(m), -int(m))
        p.drawArc(rect, int(self._angle * 16), 110 * 16)
        p.end()


class _ArmorLegend(QWidget):
    """装甲厚度颜色图例（10 色桶）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(96)
        self.setMinimumHeight(170)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)
        h = self.height()
        rows = len(ARMOR_COLOR_SCALE)
        row_h = h / rows
        prev_max = 0.0
        for i, (bp, r, g, b) in enumerate(ARMOR_COLOR_SCALE):
            y = i * row_h
            p.fillRect(0, int(y), 16, int(row_h) + 1, QColor.fromRgbF(r, g, b))
            p.setPen(theme["text_muted"] if hasattr(theme, "__getitem__") else QColor("#999999"))
            low = int(prev_max) if i > 0 else 0
            high = int(bp)
            p.drawText(20, int(y + row_h * 0.62), f"{low}–{high} mm")
            prev_max = bp
        p.end()


class _CamoGroupHeaderDelegate(QStyledItemDelegate):
    """涂装下拉的分组标题行：画成「细分隔线 + 弱化标题」，不可选、无悬停高亮。

    ⚠️ 只靠 `item.setFlags(~ItemIsEnabled)` 是不够的：Qt 仍会把鼠标悬停的底色画在
    禁用行上（看起来像可选项）。这里接管绘制，顺带把它画成分隔条。
    分组标题行的 ``Qt.UserRole`` 数据为 ``None``（涂装项都是 CamoSchemeInfo）。
    """

    def paint(self, painter, option, index):
        if index.data(Qt.ItemDataRole.UserRole) is not None:
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        painter.save()
        r = opt.rect
        line = theme.qcolor("line_strong")
        muted = theme.qcolor("text_muted")
        painter.setPen(QPen(line, 1))
        painter.drawLine(r.left() + 6, r.top(), r.right() - 6, r.top())
        painter.drawLine(r.left() + 6, r.top() + 1, r.right() - 6, r.top() + 1)
        f = opt.font
        f.setBold(True)
        if f.pointSizeF() > 0:
            f.setPointSizeF(max(7.5, f.pointSizeF() - 1.0))
        painter.setFont(f)
        painter.setPen(QPen(muted, 1))
        painter.drawText(r.adjusted(8, 0, -8, 0),
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         opt.text)
        painter.restore()

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.data(Qt.ItemDataRole.UserRole) is None:
            size.setHeight(max(size.height(), option.fontMetrics.height() + 10))
        return size


class GeometryViewerDialog(HoloDialog):
    """舰船 3D 模型 / 装甲查看器。"""

    #: 记录加载状态供外部查询
    ship_loaded = Signal(str)
    #: 后台加载进度（0..100, 消息, 代数）→ 主线程更新右侧进度条
    progress_changed = Signal(float, str, int)
    #: 分阶段交付：(几何快照, 代数) —— 船体/装甲就绪时先发一次，供提前显示
    partial_ready = Signal(object)
    #: 后台导出进度（0..100, 消息）→ 主线程更新导出进度条
    export_progress_changed = Signal(float, str)

    #: 默认窗口尺寸（首次打开、或旧配置里存的窗口比默认窄时套用）
    DEFAULT_WIDTH = 1480
    DEFAULT_HEIGHT = 840

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("3D 模型查看器")
        self.resize(self.DEFAULT_WIDTH, self.DEFAULT_HEIGHT)
        self.setMinimumSize(960, 560)

        self._settings = QSettings("walksQAQ", "WowsParagrams")
        self._service = None
        self._ships = []
        self._loading = False
        self._current_geom = None
        self._armor_scene = None
        #: 详情面板入口：尚未拿到舰船列表前先挂起，列表就绪后自动载入
        self._pending_ship_id = None
        #: 独立皮肤模式：由「独立涂装」工具直接载入无归属皮肤（合成 ShipInfo）
        self._skin_mode = False
        #: 舰载机模式：只载入飞机模型（详情面板「舰载机」卡片的 3D 按钮）
        self._aircraft_only = False
        #: 舰载机模式的载入请求 {ship_id, plane_id, display_name}
        self._aircraft_request: dict | None = None
        #: 当前选中船只有多少种「完全体」舰载机（决定是否显示载入开关）
        self._ship_aircraft_n = 0
        self._restored_geometry = self._restore_geometry()
        self._ensure_default_width()

        # ── 生命周期 / 取消状态 ──
        self._closed = False          # 关闭标记：关闭后丢弃一切过期任务回调
        self._load_generation = 0     # 加载代数：新任务取代旧任务
        self._loading_ships = False   # 舰船列表后台任务进行中
        self._ships_task = None       # 舰船列表任务句柄（可取消）
        self._load_task = None        # 舰船模型加载任务句柄（可取消）
        #: 正在解析/已显示的那艘船（game_key）：重复点「查看」同一艘时不用重来
        self._active_ship_key = ""
        # ── 涂装状态 ──
        #: 涂装合成代数（连点下拉时丢弃过期结果）
        self._camo_generation = 0
        #: 涂装合成任务句柄（可取消）
        self._camo_task = None
        # ── 导出状态 ──
        self._exporting = False       # 导出进行中
        self._export_task = None      # 导出任务句柄（可取消）

        self._build_ui()
        theme.bind(self, "QDialog { background: @window_bg@; color: @text@; }")
        bus.log_message.connect(self._on_log)
        self._report_backend()
        # 分阶段交付：船体/装甲先到就先显示（挂载/装甲继续后台解析）
        self.partial_ready.connect(self._on_partial_geometry)
        # D3D 后端：场景分片上传的进度显示到加载遮罩（避免「看着像卡死」）
        if hasattr(self.viewport, "scene_progress"):
            self.viewport.scene_progress.connect(self._on_scene_upload_progress)
        # D3D 后端不叠遮罩（见 _overlay_usable）：上传进度走右侧面板进度条
        if hasattr(self.viewport, "scene_upload"):
            self.viewport.scene_upload.connect(self._on_scene_upload)

        # 舰船列表后台加载（保存句柄，关闭时可取消）
        self._start_ships_load()

    # ── 渲染后端（D3D11 / OpenGL）────────────────────────

    def _report_backend(self) -> None:
        """把当前 3D 渲染后端写进日志面板（回退时给出原因）。"""
        if self._backend_note:
            bus.log_message.emit(f"⚠️ {self._backend_note}")
        elif self._backend == "d3d":
            bus.log_message.emit("ℹ️ 3D 视口渲染后端：D3D11（wows_renderer.dll）")

    def _report_backend_unsupported(self) -> None:
        """D3D11 后端「尚未支持」的功能汇总提示**一次**（不静默降级）。"""
        if self._backend != "d3d" or self._backend_gaps_logged:
            return
        summary = getattr(self.viewport, "unsupported_summary", None)
        text = summary() if callable(summary) else ""
        if not text:
            return
        self._backend_gaps_logged = True
        bus.log_message.emit(
            f"⚠️ {text}（D3D11 后端仍在开发中；设 {VIEWPORT_BACKEND_ENV}=0 可回退 OpenGL）")

    def _on_scene_upload_progress(self, text: str) -> None:
        """场景「上传到 GPU」进度（空串 = 已结束）。

        ⚠️ 只用于能把 Qt 控件可靠叠在渲染面上的后端（OpenGL）。D3D 视口是原生
        子窗口，遮罩会残留旧文字（见 ``_overlay_usable``）⇒ D3D 走
        :meth:`_on_scene_upload`，进度显示在右侧面板。
        """
        if self._closed or not getattr(self, "_overlay_usable", True):
            return
        if text:
            self._set_loading_overlay(True, text)
        else:
            self._set_loading_overlay(False)

    def _on_scene_upload(self, done: int, total: int) -> None:
        """D3D：GPU 上传的量化进度 → 右侧面板进度条（``total <= 0`` = 结束）。

        上传本身只要 0.1~0.4s，但**绝不能再画在渲染面上**：那正是「卡在
        上传到 GPU 80%」的来源（遮罩不重绘，百分比永远停在上一次的旧值）。
        """
        if self._closed or getattr(self, "_overlay_usable", True):
            return
        if total <= 0 or done >= total:
            # 解析还没结束（船体预览那次上传）时不要抢走进度条，它还在显示解析进度
            if not self._loading:
                self.progress.setVisible(False)
            return
        self.progress.setVisible(True)
        self.progress.setValue(int(done * 100 / total))
        self.progress.setFormat(f"上传到 GPU {done}/{total}  %p%")

    # ── UI 构建 ──────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        # 留出 12px，让 HoloDialog 的 6px 光学结构边框不被内容覆盖
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        body = QHBoxLayout()
        body.setSpacing(8)
        root.addLayout(body, stretch=1)

        # ── 左侧：3D 视口（容器内叠加转圈加载提示）──
        # 后端选择：源码模式默认 D3D11（见 resolve_viewport_backend）
        self._backend, self._backend_note = resolve_viewport_backend()
        self._backend_gaps_logged = False
        # 遮罩能否盖在渲染面上：D3D 视口是 WA_PaintOnScreen 的**原生子窗口**，
        # Qt 自绘控件叠在它上面无法可靠合成（实测：进度文字留下鬼影，上传早已
        # 在 0.1s 内结束、屏幕上却一直停在旧百分比 ⇒ 用户以为卡死）。
        # ⇒ D3D 后端不往渲染面叠控件，加载/上传进度一律走右侧面板。
        self._overlay_usable = self._backend != "d3d"
        if self._backend == "d3d":
            # 新渲染后端（D3D11）：见 todo_list/New_function_of_d3d11_renderer.md
            from renderer.qt_viewport import D3DViewportAdapter

            self.viewport = D3DViewportAdapter()
        else:
            from ui.geometry_renderer import GeometryViewport

            self.viewport = GeometryViewport()
        theme.bind(self.viewport,
                   "QOpenGLWidget { background:#0A1524; border:1px solid @line_structure@;"
                   " border-radius:2px; }")
        self.view_container = QWidget()
        _vc = QGridLayout(self.view_container)
        _vc.setContentsMargins(0, 0, 0, 0)
        _vc.setSpacing(0)
        _vc.addWidget(self.viewport, 0, 0)
        # 加载覆盖层：半透明遮罩 + 居中转圈 + 文本（覆盖在渲染区之上）
        # ⚠️ 遮罩底色恒为深色（渲染区背景固定 #16181d，与应用主题无关）⇒ 文字必须用
        #    **固定浅色**。之前用 @text@ 绑主题，浅色主题下它是近黑色，压在深色遮罩上
        #    基本看不清（用户实测反馈）。再给文字加一层半透明底板保证对比度。
        self.loading_overlay = QWidget(self.view_container)
        self.loading_overlay.setObjectName("loadingOverlay")
        self.loading_overlay.setVisible(False)
        self.loading_overlay.setStyleSheet(
            "QWidget#loadingOverlay { background: rgba(10,12,16,196); border-radius:6px; }")
        _lo = QVBoxLayout(self.loading_overlay)
        _lo.setAlignment(Qt.AlignCenter)
        _lo.setSpacing(16)
        self.spinner = _Spinner(size=56)
        _lo.addWidget(self.spinner, 0, Qt.AlignCenter)
        self.loading_label = QLabel("加载舰船模型...")
        self.loading_label.setAlignment(Qt.AlignCenter)
        self.loading_label.setWordWrap(True)
        self.loading_label.setStyleSheet(
            "color:#f2f5f9; font-size:13px; font-weight:600; background:rgba(0,0,0,120);"
            "border-radius:6px; padding:5px 12px;")
        _lo.addWidget(self.loading_label, 0, Qt.AlignCenter)
        _vc.addWidget(self.loading_overlay, 0, 0)
        # ── 左侧：模型部件 / 装甲结构 两套列表（同一栏位切换）──
        # 同一时刻只显示一套：显示船体 = 部件列表，显示装甲 = 装甲板块列表。
        # 装甲树以前挤在右栏最下方（stretch 抢不到高度、只有几行可见），
        # 合并到左栏后两块列表都能占满整列高度。
        self.parts_panel = PartsTreePanel("模型部件", 400)
        self.armor_panel = ArmorTreePanel("装甲结构", 400)
        self.side_stack = QStackedWidget()
        self.side_stack.setObjectName("ModelSide")
        self.side_stack.setMinimumWidth(PartsTreePanel.MIN_WIDTH)
        self.side_stack.setMaximumWidth(PartsTreePanel.MAX_WIDTH)
        self.side_stack.addWidget(self.parts_panel)
        self.side_stack.addWidget(self.armor_panel)
        self.body_split = QSplitter(Qt.Horizontal)
        self.body_split.setChildrenCollapsible(False)
        self.body_split.setHandleWidth(6)
        self.body_split.addWidget(self.side_stack)
        self.body_split.addWidget(self.view_container)
        self.body_split.setStretchFactor(0, 0)
        self.body_split.setStretchFactor(1, 1)
        self.body_split.setSizes([self.parts_panel.preferred_width, 900])
        theme.bind(self.body_split,
                   "QSplitter::handle { background: transparent; }")
        body.addWidget(self.body_split, stretch=1)
        # ── 右侧：控制面板 ──
        panel = QWidget()
        panel.setFixedWidth(330)
        panel.setObjectName("HoloSide")
        # 透明底 + 左侧结构线，让对话框的光学边框与网格继续透上来
        theme.bind(panel, "#HoloSide { background: transparent;"
                          " border-left: 1px solid @line_structure@; }")
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(14, 2, 2, 2)
        pl.setSpacing(6)

        title = QLabel("3D 模型查看器")
        theme.bind(title, "font-size:15px; font-weight:bold; color:@text@; background:transparent; border:none;")
        pl.addWidget(title)

        # 渲染后端标识：仅在启用 D3D11 或发生回退时出现（发布版不显示）
        if self._backend == "d3d" or self._backend_note:
            self.backend_label = QLabel(
                "渲染后端：D3D11" if self._backend == "d3d" else "渲染后端：OpenGL（已回退）")
            theme.bind(self.backend_label,
                       "color:@text_muted@; font-size:11px; background:transparent; border:none;")
            self.backend_label.setToolTip(self._backend_note or "源码模式默认启用 D3D11 渲染后端")
            pl.addWidget(self.backend_label)

        # 舰船选择（筛选入口已移到详情面板「基础属性」卡片，此处隐藏保留实例供内部复用）
        ship_row = QHBoxLayout()
        self.ship_combo = QComboBox()
        self.ship_combo.setEditable(True)
        self.ship_combo.setPlaceholderText("搜索舰船...")
        self.ship_combo.setInsertPolicy(QComboBox.NoInsert)
        self.ship_combo.setMinimumWidth(180)
        self.ship_combo.setIconSize(ship_badge.icon_box(SHIP_BADGE_SIZE))
        theme.bind(self.ship_combo, "QComboBox { background:@input_bg@; color:@text@; border:1px solid @border@; border-radius:4px; padding:4px 6px; }")
        ship_row.addWidget(self.ship_combo, 1)
        self._ship_row_widget = QWidget()
        self._ship_row_widget.setLayout(ship_row)
        self._ship_row_widget.setVisible(False)
        pl.addWidget(self._ship_row_widget)

        self.ship_status = QLabel("正在加载舰船列表...")
        theme.bind(self.ship_status, "color:@text_muted@; font-size:11px; background:transparent; border:none;")
        self.ship_status.setVisible(False)
        pl.addWidget(self.ship_status)

        # 进度
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setFixedHeight(16)
        theme.bind(self.progress, "QProgressBar { border:1px solid @accent@; border-radius:4px; background:@input_bg@; text-align:center; color:@text@; }"
                    "QProgressBar::chunk { background:@accent@; }")
        pl.addWidget(self.progress)
        # 后台线程经信号投递进度 → 主线程更新进度条
        self.progress_changed.connect(self._on_progress_changed)

        sec_style = "color:@text_muted@; font-size:11px; font-weight:bold; background:transparent; border:none; padding-top:4px;"
        cb_style = "QCheckBox { color:@text@; font-size:12px; spacing:6px; }"

        # ── 涂装切换（查看不同皮肤）──
        # 贴图层涂装（限定 / 通用 / 消耗型）只换材质贴图，切换不重新解析几何；
        # 独立建模皮肤（origin="model"）才需要重新载入模型。
        camo_title = QLabel("涂装")
        theme.bind(camo_title, sec_style)
        pl.addWidget(camo_title)
        camo_row = QHBoxLayout()
        self.camo_combo = QComboBox()
        self.camo_combo.setEditable(False)
        self.camo_combo.setMinimumWidth(200)
        self.camo_combo.setIconSize(QSize(40, 40))
        self.camo_combo.setToolTip("选中涂装即时预览；「加载」用于换船 / 独立建模皮肤")
        theme.bind(self.camo_combo, "QComboBox { background:@input_bg@; color:@text@; border:1px solid @border@; border-radius:4px; padding:4px 6px; }")
        # 分组标题自绘（禁用行会被 Qt 画上悬停底色 → 看起来像可选项）
        self._camo_header_delegate = _CamoGroupHeaderDelegate(self.camo_combo.view())
        self.camo_combo.view().setItemDelegate(self._camo_header_delegate)
        camo_row.addWidget(self.camo_combo, 1)
        self.btn_load = QPushButton("加载")
        theme.bind(self.btn_load, PRIMARY_BTN_QSS)
        camo_row.addWidget(self.btn_load)
        pl.addLayout(camo_row)

        # ── 显示选项 ──
        self._add_section_title(pl, "显示", sec_style)
        self.cb_hull = QCheckBox("显示船体（左侧：模型部件）")
        self.cb_hull.setChecked(True)
        self.cb_armor = QCheckBox("显示装甲（左侧：装甲结构）")
        # 默认关闭装甲叠加：先显示干净的贴图船体
        self.cb_armor.setChecked(False)
        self.cb_wire = QCheckBox("线框叠加")
        self.cb_wire.setChecked(False)
        self.cb_edges = QCheckBox("板块边界描边")
        self.cb_edges.setChecked(True)
        for cb in (self.cb_hull, self.cb_armor, self.cb_wire, self.cb_edges):
            theme.bind(cb, cb_style)
            pl.addWidget(cb)

        # 舰载机（只有带舰载机数据的舰船才显示）：完全体口径，排在船体左舷外侧
        self.cb_aircraft = QCheckBox("载入舰载机（完全体）")
        self.cb_aircraft.setChecked(True)
        self.cb_aircraft.setToolTip(
            "把该舰的舰载机模型（每种机队取最高型号）连同弹药（火箭弹 / 炸弹 / 鱼雷）\n"
            "按骨架里的飞行甲板停机位（HP_Deck_NN）摆放；没有停机位的船排在船体上方。\n"
            "切换后会重新加载整艘船（需要重新解析模型）")
        theme.bind(self.cb_aircraft, cb_style)
        self.cb_aircraft.setVisible(False)
        pl.addWidget(self.cb_aircraft)

        # ── 渲染风格（游戏原版 / Studio PBR）与环境光参数 ──
        # 仅 D3D11 后端有效（GL 视口没有 set_render_style）⇒ 整体装进容器，
        # GL 模式下隐藏，避免出现"点了没反应"的控件。
        self.style_box = QWidget()
        sb = QVBoxLayout(self.style_box)
        sb.setContentsMargins(0, 0, 0, 0)
        sb.setSpacing(6)

        style_row = QHBoxLayout()
        style_label = QLabel("渲染风格")
        theme.bind(style_label, "color:@text@; font-size:12px; background:transparent; border:none;")
        self.style_combo = QComboBox()
        self.style_combo.addItems(["游戏原版（还原）", "Studio PBR（Blender 式环境光）"])
        self.style_combo.setCurrentIndex(1)
        self.style_combo.setToolTip(
            "游戏原版：只加环境反射（保留原版半兰伯特光）\n"
            "Studio PBR：程序化 studio 环境（渐变 + 3 灯箱）+ IBL + 曝光 + ACES")
        theme.bind(self.style_combo,
                   "QComboBox { background:@input_bg@; color:@text@; border:1px solid @border@;"
                   " border-radius:4px; padding:3px 6px; font-size:11px; }")
        style_row.addWidget(style_label)
        style_row.addWidget(self.style_combo, 1)
        sb.addLayout(style_row)

        env_row = QHBoxLayout()
        env_label = QLabel("环境亮度")
        theme.bind(env_label, "color:@text@; font-size:12px; background:transparent; border:none;")
        self.env_slider = QSlider(Qt.Horizontal)
        self.env_slider.setRange(0, 200)
        self.env_slider.setValue(100)
        self.env_slider.setToolTip("0 = 完全关闭环境光/环境反射")
        self.env_value = QLabel("1.00")
        self.env_value.setFixedWidth(36)
        theme.bind(self.env_value, "color:@text_muted@; font-size:11px; background:transparent; border:none;")
        env_row.addWidget(env_label)
        env_row.addWidget(self.env_slider, 1)
        env_row.addWidget(self.env_value)
        sb.addLayout(env_row)

        exp_row = QHBoxLayout()
        exp_label = QLabel("曝光")
        theme.bind(exp_label, "color:@text@; font-size:12px; background:transparent; border:none;")
        self.exposure_slider = QSlider(Qt.Horizontal)
        self.exposure_slider.setRange(10, 400)
        self.exposure_slider.setValue(100)
        self.exposure_slider.setToolTip("仅 Studio PBR 生效（配合 ACES 滞降高光）")
        self.exposure_value = QLabel("1.00")
        self.exposure_value.setFixedWidth(36)
        theme.bind(self.exposure_value, "color:@text_muted@; font-size:11px; background:transparent; border:none;")
        exp_row.addWidget(exp_label)
        exp_row.addWidget(self.exposure_slider, 1)
        exp_row.addWidget(self.exposure_value)
        sb.addLayout(exp_row)

        self.style_box.setVisible(callable(getattr(self.viewport, "set_render_style", None)))
        pl.addWidget(self.style_box)

        op_row = QHBoxLayout()
        op_label = QLabel("装甲不透明度")
        theme.bind(op_label, "color:@text@; font-size:12px; background:transparent; border:none;")
        self.opacity_slider = QSlider(Qt.Horizontal)
        self.opacity_slider.setRange(5, 100)
        self.opacity_slider.setValue(100)
        self.opacity_value = QLabel("100%")
        self.opacity_value.setFixedWidth(36)
        theme.bind(self.opacity_value, "color:@text_muted@; font-size:11px; background:transparent; border:none;")
        op_row.addWidget(op_label)
        op_row.addWidget(self.opacity_slider, 1)
        op_row.addWidget(self.opacity_value)
        pl.addLayout(op_row)

        # ── 装甲结构树已并入左栏（与模型部件共用同一栏位切换），此处不再放列表 ──

        # ── 选中信息 ──
        self._add_section_title(pl, "选中信息", sec_style)
        self.sel_label = QLabel("未选中（点击装甲板块选中）")
        self.sel_label.setWordWrap(True)
        self.sel_label.setAlignment(Qt.AlignTop)
        theme.bind(self.sel_label, "color:@text@; font-size:11px; background:transparent; border:none;")
        pl.addWidget(self.sel_label)

        # 统计
        self.stats_label = QLabel("未加载")
        self.stats_label.setWordWrap(True)
        self.stats_label.setAlignment(Qt.AlignTop)
        theme.bind(self.stats_label, "color:@text_muted@; font-size:11px; background:transparent; border:none;")
        pl.addWidget(self.stats_label)

        # ── 模型导出（渲染模型 / 装甲模型 分开导出）──
        self._add_section_title(pl, "导出模型", sec_style)
        export_row = QHBoxLayout()
        self.btn_export_render = QPushButton("导出渲染模型")
        self.btn_export_armor = QPushButton("导出装甲模型")
        export_row.addWidget(self.btn_export_render)
        export_row.addWidget(self.btn_export_armor)
        pl.addLayout(export_row)
        self.chk_export_skins = QCheckBox("导出骨骼顶点组")
        self.chk_export_skins.setChecked(True)
        self.chk_export_skins.setToolTip(
            "默认勾选：写 glTF skin（顶点组 + 权重 + Armature），Blender 里直接可用；\n"
            "每个 skin 会加一根 <网格名>_root 骨骼（恒等变换）+ 0.2m 骨尖，\n"
            "使 Blender 推断出的骨长恒为 0.2（骨骼棱角球不再比部件还大）。\n"
            "不勾选：权重仍完整保留（自定义属性 _JOINTS_0/_WEIGHTS_0 + bone_palette），\n"
            "导入后没有骨架、也没有骨骼显示球；需要顶点组时在 Blender 运行\n"
            "tools/blender_wows_vertex_groups.py 还原（不会创建骨架）。")
        theme.bind(self.chk_export_skins,
                   "QCheckBox { color:@text_muted@; font-size:11px; background:transparent; }")
        pl.addWidget(self.chk_export_skins)
        self.export_progress = QProgressBar()
        self.export_progress.setVisible(False)
        self.export_progress.setFixedHeight(14)
        theme.bind(self.export_progress, "QProgressBar { border:1px solid @accent@; border-radius:4px; background:@input_bg@; text-align:center; color:@text@; }"
                    "QProgressBar::chunk { background:@accent@; }")
        pl.addWidget(self.export_progress)
        self.export_status = QLabel(
            "渲染模型：舰体 + 挂载（含 PBR 通道贴图 / 挂点层级 / 顶点权重）；"
            "装甲模型：厚度着色板块")
        self.export_status.setWordWrap(True)
        self.export_status.setAlignment(Qt.AlignTop)
        theme.bind(self.export_status, "color:@text_hint@; font-size:11px; background:transparent; border:none;")
        pl.addWidget(self.export_status)
        # 后台线程经信号投递导出进度 → 主线程更新进度条
        self.export_progress_changed.connect(self._on_export_progress)

        # ── 装甲厚度图例（可折叠） ──
        self.btn_legend = QPushButton("▸ 装甲厚度图例")
        self.btn_legend.setFlat(True)
        theme.bind(self.btn_legend, "QPushButton { color:@text@; font-size:12px; font-weight:bold; text-align:left; background:transparent; border:none; padding:2px 0; }")
        self.legend_widget = _ArmorLegend()
        self.legend_widget.setVisible(False)
        pl.addWidget(self.btn_legend)
        pl.addWidget(self.legend_widget)

        # 操作提示
        hint = QLabel("左键拖拽：旋转　滚轮：缩放　右键拖拽：平移\n"
                      "悬停装甲：查看厚度　点击装甲：选中板块")
        hint.setWordWrap(True)
        theme.bind(hint, "color:@text_hint@; font-size:11px; background:transparent; border:none;")
        pl.addWidget(hint)
        # 右栏内容固定从顶部排布：多出的高度留白在底部，不再把各分组撑出空隙
        # （装甲列表搬到左栏后，右栏失去了原先吃 stretch 的列表控件）
        pl.addStretch(1)

        body.addWidget(panel)

        # ── 信号 ──
        self.btn_load.clicked.connect(self._on_load)
        self.ship_combo.lineEdit().returnPressed.connect(self._on_load)
        self.ship_combo.activated.connect(self._on_ship_changed)
        self.camo_combo.currentIndexChanged.connect(self._on_camo_changed)
        self.cb_hull.toggled.connect(self._on_hull_toggled)
        self.cb_aircraft.toggled.connect(self._on_aircraft_toggled)
        self.style_combo.currentIndexChanged.connect(self._on_style_changed)
        self.env_slider.valueChanged.connect(self._on_env_strength_changed)
        self.exposure_slider.valueChanged.connect(self._on_exposure_changed)
        self.cb_armor.toggled.connect(self._on_armor_toggled)
        self.cb_wire.toggled.connect(lambda v: self.viewport.set_view_options(wireframe=v))
        self.cb_edges.toggled.connect(lambda v: self.viewport.set_armor_display(show_edges=v))
        self.opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self.btn_legend.clicked.connect(self._toggle_legend)
        # 左栏装甲列表：勾选显隐 / 选中板块 → 3D 高亮
        self.armor_panel.visible_tris_changed.connect(self._on_armor_visibility_changed)
        self.armor_panel.plate_selected.connect(self._on_armor_plate_selected)
        # 模型导出（渲染 / 装甲 分开）
        self.btn_export_render.clicked.connect(lambda: self._start_export(False))
        self.btn_export_armor.clicked.connect(lambda: self._start_export(True))
        # 3D 拾取回调
        self.viewport.on_hover = self._on_viewport_hover
        self.viewport.on_select = self._on_viewport_select
        # 左侧部件树 → 逐网格显隐（两套后端同名 API）
        self.parts_panel.hidden_changed.connect(self.viewport.set_hidden_meshes)
        # 主题切换：徽章按主题着色，需重建下拉条目
        bus.theme_changed.connect(self._on_theme_changed_badges)

    def _add_section_title(self, layout, text, style):
        t = QLabel(text)
        theme.bind(t, style)
        layout.addWidget(t)

    def _toggle_legend(self):
        show = not self.legend_widget.isVisible()
        self.legend_widget.setVisible(show)
        self.btn_legend.setText("▾ 装甲厚度图例" if show else "▸ 装甲厚度图例")

    def _on_opacity_changed(self, v: int):
        self.opacity_value.setText(f"{v}%")
        self.viewport.set_armor_display(opacity=v / 100.0)

    # ── 显示开关 ─────────────────────────────────────────

    #: 左栏栏位索引：0 = 模型部件（船体），1 = 装甲结构（装甲板块）
    _SIDE_PARTS = 0
    _SIDE_ARMOR = 1

    def _show_side_page(self, idx: int) -> None:
        """切换左栏列表：船体 → 模型部件，装甲 → 装甲结构。"""
        if self.side_stack.currentIndex() != idx:
            self.side_stack.setCurrentIndex(idx)

    def _on_hull_toggled(self, v: bool):
        """显示船体/装甲互斥：勾选船体时取消装甲，左栏切回部件列表。"""
        if v:
            self.cb_armor.setChecked(False)
        self.viewport.set_view_options(show_hull=v)
        if v:
            self._show_side_page(self._SIDE_PARTS)

    def _on_aircraft_toggled(self, v: bool):
        """舰载机显示开关：机载网格在解析时生成 ⇒ 需要重新加载整艘船。"""
        if self._loading or self._aircraft_only or self._current_geom is None:
            return
        bus.log_message.emit(
            f"ℹ️ 3D: 舰载机{'载入' if v else '不载入'}，重新解析模型...")
        self._on_load()

    def _on_env_strength_changed(self, v: int):
        """环境亮度：原版路径下=环境反射强度；Studio 模式=IBL 强度；0 = 关闭。"""
        self.env_value.setText(f"{v / 100:.2f}")
        setter = getattr(self.viewport, "set_render_style", None)
        if callable(setter):
            setter(env_strength=v / 100.0)

    def _on_exposure_changed(self, v: int):
        """曝光（仅 Studio PBR 生效）。"""
        self.exposure_value.setText(f"{v / 100:.2f}")
        setter = getattr(self.viewport, "set_render_style", None)
        if callable(setter):
            setter(exposure=v / 100.0)

    def _on_style_changed(self, idx: int):
        """渲染风格：0 = 游戏原版，1 = Studio PBR。"""
        setter = getattr(self.viewport, "set_render_style", None)
        if callable(setter):
            setter(lighting_mode=1 if idx == 1 else 0)

    def _on_armor_toggled(self, v: bool):
        """装甲显示开关：启用时取消船体，并把左栏切到装甲结构列表。"""
        if v:
            self.cb_hull.setChecked(False)
        else:
            self.cb_hull.setChecked(True)
            # 关闭装甲时清除悬停状态与残留提示（鼠标静止时不会触发 hover 回调）
            self.viewport._hover_tri = None
            QToolTip.hideText()
        self.viewport.set_view_options(show_armor=v)
        self._show_side_page(self._SIDE_ARMOR if v else self._SIDE_PARTS)

    # ── 装甲结构列表（左栏）────────────────────────────────

    def _on_armor_visibility_changed(self, mask):
        """左栏装甲列表勾选变化 → 可见三角形掩码 → 视口。"""
        if mask is None or not getattr(mask, "size", 0):
            return
        self.viewport.set_visible_tris(mask)

    def _on_armor_plate_selected(self, key):
        """列表选中 → 3D 高亮（仅板块级）。"""
        if key == getattr(self.viewport, "_selected_plate", None):
            return
        from ui.geometry_renderer import HIGHLIGHT_SELECT
        self.viewport._hl_color = HIGHLIGHT_SELECT
        self.viewport.select_plate(key)
        self._update_sel_label(key)
        self._report_backend_unsupported()

    # ── 3D 拾取联动 ──────────────────────────────────────

    def _on_viewport_hover(self, tri, global_pos):
        """悬停拾取 → QToolTip（厚度色块 + zone/材质 + 多层堆叠）。"""
        sc = self._armor_scene
        if tri is None or sc is None:
            QToolTip.hideText()
            self._report_backend_unsupported()
            return
        info = sc.tri_info[tri]
        mm = info.thickness_mm
        r, g, b = int(info.color[0] * 255), int(info.color[1] * 255), int(info.color[2] * 255)
        swatch = (f'<span style="display:inline-block;width:10px;height:10px;'
                  f'background:rgb({r},{g},{b});border:1px solid #888;"></span>')
        lines = [f'{swatch} <b>{mm:g} mm</b>　{zone_display(info.zone)} / {info.material_name}']
        if len(info.layers) > 1:
            layer_txt = "、".join(
                f'<b>{l:g}</b>' if abs(l - mm) < 0.05 else f'{l:g}' for l in info.layers)
            lines.append(f'层堆叠：{layer_txt} mm')
        QToolTip.showText(global_pos, "<br>".join(lines), self.viewport)

    def _on_viewport_select(self, key):
        """3D 点击选中 → 左栏装甲列表定位 + 信息面板。"""
        from ui.geometry_renderer import HIGHLIGHT_SELECT
        self.viewport._hl_color = HIGHLIGHT_SELECT
        self._update_sel_label(key)
        self.armor_panel.select_plate(key)
        self._report_backend_unsupported()

    def _update_sel_label(self, key):
        sc = self._armor_scene
        if key is None or sc is None:
            self.sel_label.setText("未选中（点击装甲板块选中）")
            return
        tris = sc.tris_for_plate(key)
        info = sc.tri_info[tris[0]] if tris else None
        zone, part, tenths = key
        mm = tenths / 10.0
        txt = f"板块：{zone_display(zone)} / {part}\n厚度：{mm:g} mm　三角形：{len(tris):,}"
        if info is not None and len(info.layers) > 1:
            txt += f"\n层堆叠：{'、'.join(f'{l:g}' for l in info.layers)} mm"
        self.sel_label.setText(txt)

    # ── 舰船列表 ─────────────────────────────────────────

    def _get_service(self):
        if self._service is None:
            from services.geometry_service import GeometryService
            self._service = GeometryService.instance()
        return self._service

    def _start_ships_load(self):
        """后台加载舰船列表（幂等：已有结果/已在加载则跳过；保存句柄可取消）。"""
        if self._ships or self._loading_ships:
            return
        self._loading_ships = True
        self.ship_status.setText("正在加载舰船列表...")
        self._ships_task = run_async(self._load_ships_task,
                                     on_finished=self._on_ships_loaded,
                                     on_error=self._on_ships_error)

    def _load_ships_task(self):
        return self._get_service().list_ships()

    def _on_ships_loaded(self, ships):
        self._loading_ships = False
        if self._closed:
            return  # 窗口已关闭：丢弃过期列表结果
        if self._skin_mode:
            return  # 独立皮肤模式：保持合成舰船，不被真实列表冲掉
        self._ships = ships or []
        self.ship_combo.clear()
        for s in self._ships:
            label = f"{s.display_name}  ({s.game_key})" if s.display_name != s.game_key else s.game_key
            # 徽章图标：与游戏内一致（[舰种标][等级] 船名）
            icon = ship_badge.build_badge_icon(
                getattr(s, "ship_type", ""), getattr(s, "tier", 0),
                getattr(s, "group", ""), icon_size=SHIP_BADGE_SIZE)
            self.ship_combo.addItem(icon, label, s)
        if self._ships:
            completer = QCompleter([self.ship_combo.itemText(i) for i in range(self.ship_combo.count())], self)
            completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setFilterMode(Qt.MatchContains)
            self.ship_combo.setCompleter(completer)
            # completer popup 是独立顶层窗口，必须自己补主题底色（否则黑底深字不可读）
            theme.style_popup_view(completer.popup())
            self.ship_status.setText(f"共 {len(self._ships)} 艘舰船（可搜索）")
            # 默认不选中任何舰船：由用户搜索/选择后手动点「加载」
            self.ship_combo.setCurrentIndex(-1)
        else:
            err = getattr(self._get_service(), "_ships_error", None)
            self.ship_status.setText(f"舰船列表为空：{err or '请先加载数据'}")
        # 列表就绪后兑现详情面板挂起的自动载入请求
        self._try_load_pending()

    def _on_theme_changed_badges(self, _mode: str = "") -> None:
        """主题切换：徽章需按新主题重新着色，重建下拉条目（保持当前选中项）。"""
        try:
            ship_badge.clear_cache()
            if not self._ships or self._closed:
                return
            cur = self.ship_combo.currentData()
            self._on_ships_loaded(self._ships)
            if cur is not None:
                idx = self.ship_combo.findData(cur)
                if idx >= 0:
                    self.ship_combo.blockSignals(True)
                    self.ship_combo.setCurrentIndex(idx)
                    self.ship_combo.blockSignals(False)
        except (RuntimeError, AttributeError):
            pass

    def open_ship(self, ship_id: str) -> None:
        """外部入口（详情面板「基础属性」卡片按钮）：载入指定舰船。

        舰船列表尚在后台加载时挂起请求，列表就绪后自动载入。
        """
        if not ship_id:
            return
        # 这艘船已经在解析/已经显示：不要再从头来一遍。
        # 解析一艘船要几十秒（实测 ~2 分钟），重复点「查看」会取消当前任务、
        # 把进度条重新推到 0 再来一遍，用户会以为程序卡死。
        if (not self._skin_mode and not self._closed
                and self._active_ship_key == ship_id):
            self._pending_ship_id = None
            return
        if self._skin_mode:
            # 退出「独立皮肤」模式：丢弃合成舰船，重新拉取真实舰船列表
            self._skin_mode = False
            self._ships = []
            self._loading_ships = False
            self._reset_viewer_data()
            self.ship_combo.clear()
            self._start_ships_load()
        self._pending_ship_id = ship_id
        self._try_load_pending()

    def open_skin(self, key: str, display_name: str, model_folder: str,
                  skin: dict, nation: str = "",
                  model_replace: dict | None = None) -> None:
        """外部入口（独立涂装工具）：以「无归属皮肤的合成舰船」直接加载。

        这类皮肤在客户端里没有被任何舰船的 permoflages 引用（故正常切换器不显示），
        这里用皮肤自带 hullConfig 合成一个临时 ShipInfo，把皮肤塞进涂装下拉后加载。
        因无真实舰船快照，只能按 skin.nodesConfig 过滤携带的挂载；通常只出船体。
        """
        if not model_folder:
            bus.log_message.emit("⚠️ 该独立涂装未自带 hullConfig 模型，无法 3D 预览")
            return
        from services.geometry_service import ShipInfo
        from services.camo_service import CamoSchemeInfo
        if model_replace is None:
            model_replace = (skin or {}).get("peculiarity_models") or {}
        ship = ShipInfo(game_key=key, display_name=display_name or key,
                        model_folder=model_folder, model_path="",
                        nation=nation, ship_type="Skin", tier=0)
        scheme = CamoSchemeInfo(
            id=1, display_name=display_name or key, raw_name=key, origin="model",
            model_folder=model_folder, model_replace=dict(model_replace or {}),
            skin=dict(skin or {}))
        self._skin_mode = True
        self._pending_ship_id = None
        # 用合成舰船占位 _ships（_selected_ship 依赖它；也避免真实列表回来后覆盖）
        self._ships = [ship]
        self.ship_combo.blockSignals(True)
        self.ship_combo.clear()
        self.ship_combo.addItem(display_name or key, ship)
        self.ship_combo.setCurrentIndex(0)
        self.ship_combo.blockSignals(False)
        self.ship_status.setText(f"独立涂装（无舰船归属）：{key}")
        self._reset_viewer_data()
        self.camo_combo.blockSignals(True)
        self.camo_combo.clear()
        self.camo_combo.addItem(scheme.display_name, scheme)
        self.camo_combo.setCurrentIndex(0)
        self.camo_combo.blockSignals(False)
        self._camo_infos = [scheme]
        if not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()
        self._on_load()

    def open_aircraft(self, ship_id: str, plane_id: str = "",
                      display_name: str = "") -> None:
        """外部入口（详情面板「舰载机」卡片的 3D 按钮）：只看飞机模型。

        plane_id 为空 → 载入该舰「完全体」全部机型；否则只载入指定机型。
        飞机模型不进船体（独立横排），无需舰船列表就绪。
        """
        if not ship_id and not plane_id:
            return
        self._aircraft_request = {
            "ship_id": ship_id,
            "plane_id": plane_id,
            "display_name": display_name,
        }
        if not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()
        self._on_load_aircraft()

    def _on_load_aircraft(self) -> None:
        """载入舰载机（只含飞机网格）：与舰船加载共用进度/错误/显示流程。"""
        req = self._aircraft_request
        if not req:
            return
        self._aircraft_only = True
        self._current_geom = None
        self._armor_scene = None
        self.armor_panel.clear()
        self._set_loading_overlay(False)
        if self._load_task is not None:
            self._load_task.cancel()
        self._load_generation += 1
        gen = self._load_generation
        self._loading = True
        self._active_ship_key = f"aircraft:{req['ship_id']}:{req['plane_id']}"
        self.btn_load.setEnabled(False)
        self.camo_combo.setEnabled(False)
        self.cb_aircraft.setVisible(False)
        self.cb_aircraft.setChecked(False)
        self.cb_armor.setChecked(False)
        self.cb_armor.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        label = req["display_name"] or req["plane_id"] or req["ship_id"]
        self.stats_label.setText(f"正在加载舰载机 {label} ...")
        self._set_loading_overlay(True, f"正在加载舰载机 {label} ...")

        def _work(cancel_event):
            geom = self._get_service().load_aircraft(
                req["ship_id"],
                plane_ids=[req["plane_id"]] if req["plane_id"] else None,
                display_name=label,
                progress_cb=lambda p, m: self._on_progress(p, m, gen),
                cancel_event=cancel_event,
            )
            from models.armor_scene import ArmorScene
            return geom, ArmorScene.build(geom.armor_meshes, cancel_event=cancel_event)

        self._load_task = run_async(
            _work,
            on_finished=lambda r: self._on_ship_loaded(r, gen),
            on_error=lambda e: self._on_ship_error(e, gen),
            cancel_event=threading.Event(),
        )

    def _try_load_pending(self):
        """舰船列表就绪后，定位到挂起的舰船并准备载入。"""
        if self._closed:
            return
        if not self._pending_ship_id or not self._ships:
            return
        ship = next((s for s in self._ships if s.game_key == self._pending_ship_id), None)
        if ship is None:
            bus.log_message.emit(f"⚠️ 3D: 未找到舰船 {self._pending_ship_id} 的模型数据")
            self._pending_ship_id = None
            return
        self._pending_ship_id = None
        self._open_ship_prepare(ship)

    def _open_ship_prepare(self, ship):
        """定位指定舰船到组合框并自动加载（涂装可在加载后即时切换）。"""
        if self._closed:
            return
        idx = self._ships.index(ship)
        self.ship_combo.blockSignals(True)
        self.ship_combo.setCurrentIndex(idx)
        self.ship_combo.blockSignals(False)
        self._reset_viewer_data()
        self._populate_camos(ship)
        self._update_aircraft_option(ship)
        self.stats_label.setText(f"已选择 {ship.display_name}（{ship.game_key}）")
        self._on_load()

    def _update_aircraft_option(self, ship) -> None:
        """有舰载机数据的舰船才显示「载入舰载机」开关（完全体：每种机队最高型号）。"""
        n = 0
        try:
            n = len(self._get_service().aircraft_for_ship(ship.game_key, elite=True))
        except Exception as exc:  # noqa: BLE001 - 查询失败只是不显示开关
            bus.log_message.emit(f"⚠️ 3D: 舰载机数据查询失败: {exc}")
        self.cb_aircraft.blockSignals(True)
        self._ship_aircraft_n = n
        self.cb_aircraft.setText(
            f"载入舰载机（完全体 {n} 型）" if n else "载入舰载机（完全体）")
        self.cb_aircraft.setVisible(n > 0)
        # 有舰载机数据的舰船默认勾选（完全体：每种机队最高型号）
        self.cb_aircraft.setChecked(n > 0)
        self.cb_aircraft.blockSignals(False)

    def _reset_viewer_data(self):
        """清空当前查看数据（涂装 + 装甲 + 状态），切船/关闭时调用。

        ⚠️ **不清空 3D 场景**：解析一艘船要几十秒，把画面留在上一帧模型上，
        等新场景上传时一次换掉。之前先 ``clear_scene()`` 会让渲染区整段时间全黑，
        看起来就像卡死（用户实测反馈）。
        """
        if self._load_task is not None:
            self._load_task.cancel()
            self._load_task = None
        if self._camo_task is not None:
            self._camo_task.cancel()
            self._camo_task = None
        self._camo_generation += 1
        self._load_generation += 1
        self._loading = False
        self._active_ship_key = ""
        self.btn_load.setEnabled(True)
        self.camo_combo.setEnabled(True)
        # 退出舰载机模式（切船/关闭时应回到普通舰船查看）
        self._aircraft_only = False
        self._aircraft_request = None
        self._ship_aircraft_n = 0
        self.cb_armor.setEnabled(True)
        self._current_geom = None
        self._armor_scene = None
        self.armor_panel.clear()
        self._camo_infos = []
        self.camo_combo.blockSignals(True)
        self.camo_combo.clear()
        self.camo_combo.blockSignals(False)
        self.parts_panel.set_entries([])
        self.progress.setVisible(False)
        self.stats_label.setText("未加载模型")
        self.sel_label.setText("未选中（点击装甲板块选中）")

    def _on_ship_changed(self):
        """用户在组合框手动切换舰船：清空旧查看数据并重新准备（发布版自动加载默认模型）。"""
        if not self._ships:
            return
        ship = self._selected_ship()
        if ship is not None:
            self._open_ship_prepare(ship)

    def _on_ships_error(self, err):
        self._loading_ships = False
        if self._closed:
            return
        self.ship_status.setText(f"加载舰船列表失败: {err}")

    # ── 加载舰船 ─────────────────────────────────────────

    def _selected_ship(self):
        idx = self.ship_combo.currentIndex()
        if 0 <= idx < len(self._ships):
            return self._ships[idx]
        # 按文本反查
        text = self.ship_combo.currentText().strip()
        for s in self._ships:
            if text == s.game_key or text == s.display_name or text in f"{s.display_name} ({s.game_key})":
                return s
        return None

    def _set_loading_overlay(self, show: bool, text: str = ""):
        """显示/隐藏渲染区之上的转圈加载覆盖层。

        ⚠️ D3D 后端做不到这件事：视口是 ``WA_PaintOnScreen`` 原生子窗口，Qt 的
        非原生控件叠在上面不会被可靠合成 —— 实测进度文字会留下鬼影，上传早在
        0.1s 内结束、屏幕上却永远停在「上传到 GPU 172/215（80%）」，看起来像卡死。
        所以 D3D 后端只把文字写进右侧面板状态区，进度由
        :meth:`_on_scene_upload` 驱动进度条；遮罩只给 OpenGL 后端用。
        """
        if not getattr(self, "_overlay_usable", True):
            if text:
                self.stats_label.setText(text)
            if not show and not self._loading:
                self.progress.setVisible(False)
            return
        if text:
            self.loading_label.setText(text)
        if show:
            self.spinner.start()
        else:
            self.spinner.stop()
        self.loading_overlay.setVisible(show)
        self.loading_overlay.raise_()

    def _on_load(self):
        if self._loading:
            return
        ship = self._selected_ship()
        if ship is None:
            self.stats_label.setText("未找到匹配的舰船")
            return
        it = self.camo_combo.currentData()
        scheme = it if it is not None else None
        model_replace = skin = None
        if scheme is not None and scheme.needs_model_reload:
            model_replace = scheme.model_replace or None
            skin = scheme.skin or None
            if scheme.model_folder:
                from dataclasses import replace as dc_replace
                ship = dc_replace(ship, model_folder=scheme.model_folder)
        # 重新加载：清空上一次的查看记录（涂装/装甲/部件树），但**保留当前画面**：
        # 解析要几十秒，渲染区先留着上一帧模型，新场景上传时一次换掉（见 _reset_viewer_data）。
        self._current_geom = None
        self._armor_scene = None
        self.armor_panel.clear()
        self._set_loading_overlay(False)
        # 取消旧的涂装合成（几何马上要换掉，旧覆盖表已无意义）
        if self._camo_task is not None:
            self._camo_task.cancel()
            self._camo_task = None
        self._camo_generation += 1
        # 取消旧加载任务（若仍在运行），并让旧回调因代数不匹配而失效
        if self._load_task is not None:
            self._load_task.cancel()
        self._load_generation += 1
        gen = self._load_generation
        self._loading = True
        self._active_ship_key = ship.game_key
        self.btn_load.setEnabled(False)
        self.camo_combo.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        label = scheme.display_name if scheme is not None else "无涂装"
        # 主线程读取控件状态（后台线程不得触碰 Qt）
        with_aircraft = bool(self.cb_aircraft.isChecked()
                             and getattr(self, "_ship_aircraft_n", 0) > 0)
        self.stats_label.setText(f"正在加载 {ship.display_name}（{label}）...")
        self._set_loading_overlay(True, f"正在加载 {ship.display_name}（{label}）...")

        def _work(cancel_event):
            geom = self._get_service().load_ship(
                ship,
                progress_cb=lambda p, m: self._on_progress(p, m, gen),
                cancel_event=cancel_event,
                model_replace=model_replace,
                skin=skin,
                # 船体/装甲解析完就先丢给主线程显示（挂载继续解析）
                partial_cb=lambda g: self.partial_ready.emit((g, gen)),
                # 完全体舰载机（每种机队取最高型号）排在船体左舷外侧
                aircraft=with_aircraft,
            )
            # 涂装不再在解析时套用：贴图层涂装由 _on_ship_loaded 走覆盖表（只换贴图），
            # 这样切换涂装不需要重新解析几何。
            # 后台构建装甲聚合场景（拾取/描边/层级数据源）
            from models.armor_scene import ArmorScene
            scene = ArmorScene.build(geom.armor_meshes, cancel_event=cancel_event)
            return geom, scene

        self._load_task = run_async(
            _work,
            on_finished=lambda r: self._on_ship_loaded(r, gen),
            on_error=lambda e: self._on_ship_error(e, gen),
            cancel_event=threading.Event(),
        )

    def _on_progress(self, pct, msg, gen):
        # 后台线程调用：经信号投递到主线程更新进度条；关闭或旧任务不再刷
        if self._closed or gen != self._load_generation:
            return
        self.progress_changed.emit(float(pct), msg, gen)
        bus.log_message.emit(f"🔧 3D: {msg} ({pct:.0f}%)")

    def _on_progress_changed(self, pct: float, msg: str, gen: int) -> None:
        """主线程更新进度条（由后台线程经信号投递，带代数防过期覆盖）。"""
        if self._closed or gen != self._load_generation:
            return
        pct = max(0.0, min(100.0, float(pct)))
        self.progress.setValue(int(pct))
        self.progress.setFormat(f"{msg}  {pct:.0f}%")

    def _on_partial_geometry(self, payload) -> None:
        """分阶段交付：船体（+装甲）先到 —— 先出图，不遮罩，挂载继续解析。

        快照是后台线程做的浅拷贝，不会再被修改；后续完整几何到了会走
        :meth:`_on_ship_loaded` 重建场景（上传只要零点几秒）。
        """
        try:
            geom, gen = payload
        except Exception:  # noqa: BLE001
            return
        if self._closed or gen != self._load_generation:
            return
        try:
            hidden = self._refresh_parts(geom)
            self.viewport.set_scene(geom, show_hull=self.cb_hull.isChecked(),
                                    show_armor=False, armor_scene=None,
                                    hidden_meshes=hidden)
            self._set_loading_overlay(False)
            self.stats_label.setText(
                f"{geom.display_name}（{geom.game_key}）\n船体已就绪，挂载/装甲解析中...")
            bus.log_message.emit("ℹ️ 3D: 船体已就绪，先显示；挂载/装甲继续解析")
        except Exception as exc:  # noqa: BLE001 - 预览失败不影响后续完整加载
            bus.log_message.emit(f"⚠️ 3D: 船体预览失败（不影响完整加载）: {exc}")

    # ── 左侧部件树（逐网格显隐）────────────────────────────

    def _refresh_parts(self, geom) -> set[str]:
        """按当前几何重建左侧纵列，返回默认隐藏的网格 key 集合。

        key 与视口 ``set_scene`` 生成顺序一致（``hull:i`` / ``mount:i``）：
        损坏 / 残骸（crack）网格照常列出但默认不勾选；LOD 低模在服务层
        就已过滤，不会进列表；wire 线框网格按普通部件默认勾选。
        舰载机分组括号里显示**架数 / 弹药数**（网格行数会让人误以为只有一架）。
        """
        return self.parts_panel.set_entries(self._parts_entries(geom),
                                            group_texts=self._aircraft_group_texts(geom))

    @staticmethod
    def _aircraft_group_texts(geom) -> dict[str, str]:
        """舰载机分组路径 → 括号文字（``N 架`` / ``N 枚``）。"""
        planes: dict[str, int] = {}
        ammo: dict[str, int] = {}
        for mm in geom.mounts:
            group = getattr(mm, "part_group", "")
            if not group:
                continue
            depth = len([p for p in group.split("/") if p])
            n = len(mm.instance_matrices) or 1
            bucket = planes if depth == 2 else ammo if depth >= 3 else None
            if bucket is not None:
                bucket[group] = max(bucket.get(group, 0), n)
        texts = {g: f"{n} 架" for g, n in planes.items()}
        texts.update({g: f"{n} 枚" for g, n in ammo.items()})
        total = sum(planes.values())
        if total:
            from services.geometry_service import COMPONENT_AIRCRAFT
            texts[COMPONENT_AIRCRAFT] = f"{total} 架"
        return texts

    def _parts_entries(self, geom) -> list[PartEntry]:
        """ShipGeometry 的每个渲染网格 → 一行（标题用**形状名**，不用材质名）。

        key 与视口 ``set_scene`` 生成顺序一致（``hull:i`` / ``mount:i``）；
        损坏 / 残骸网格照常列出但默认不勾选，wire 线框网格按普通部件默认勾选。
        """
        from services.geometry_service import (COMPONENT_AIRCRAFT, COMPONENT_HULL,
                                               COMPONENT_OTHER)

        out: list[PartEntry] = []
        stem_prefix = f"{geom.model_folder}_" if geom.model_folder else ""
        for i, hm in enumerate(geom.hull_meshes):
            tris = int(hm.indices.size // 3)
            part, _, mat = hm.name.partition("#")
            if stem_prefix and part.startswith(stem_prefix):
                part = part[len(stem_prefix):]
            shapes = _sorted_shapes(hm.shape_names)
            # 形状名优先；crack 等无渲染集记录的分片回退到「分段 · Crack(材质族)」
            mat_tail = mat.replace("__crack__#", "").replace("__wire__#", "")
            mat_tail = mat_tail.rsplit("_", 1)[-1] if mat_tail else ""
            if shapes:
                label = shapes[0]
            elif getattr(hm, "is_crack", False):
                label = f"{part} · Crack" + (f" · {mat_tail}" if mat_tail else "")
            elif part:
                label = part
            else:
                label = mat or f"网格 #{i}"
            detail = [f"网格：{hm.name}",
                      f"形状：{', '.join(shapes) or '—'}",
                      f"顶点格式：{hm.format_name or '—'}",
                      f"材质：{hm.material or '（默认舰体贴图）'}",
                      f"三角形：{tris:,}",
                      f"贴图：{hm.texture_path or '—'}"]
            if len(shapes) > 1:
                detail.append(f"合并：同材质的 {len(shapes)} 个形状被合成一个网格")
            if getattr(hm, "is_crack", False):
                detail.append("类型：损坏 / 残骸变体（默认不显示）")
            if getattr(hm, "is_wire", False):
                detail.append("类型：wire 线框网格")
            out.append(PartEntry(
                key=f"hull:{i}",
                label=label,
                group=COMPONENT_HULL,
                checked=not getattr(hm, "is_crack", False),
                badge=f"{tris:,} 面",
                detail="\n".join(detail),
                format_name=hm.format_name or "",
                crack=bool(getattr(hm, "is_crack", False)),
            ))
        name_counts: dict[str, int] = {}
        for mm in geom.mounts:
            name_counts[mm.name] = name_counts.get(mm.name, 0) + 1
        for i, mm in enumerate(geom.mounts):
            tris = int(mm.indices.size // 3)
            shapes = _sorted_shapes(mm.shape_names)
            part_group = getattr(mm, "part_group", "")
            if part_group:
                # 分组路径已表明机型 / 弹药 ⇒ 行标题直接用形状名，不再重复机型
                label = shapes[0] if shapes else (
                    getattr(mm, "material", "") or "机体（默认材质）")
            else:
                label = mm.name
                # 同一模型被拆成多个网格（按材质/形状拆分）时才追加形状名区分
                if shapes and name_counts.get(mm.name, 0) > 1:
                    label += f" · {shapes[0]}"
            if getattr(mm, "is_crack", False):
                label += " · Crack"
            detail = [f"挂载节点：{mm.name}",
                      f"形状：{', '.join(shapes) or '—'}",
                      f"顶点格式：{mm.format_name or '—'}",
                      f"归属：{getattr(mm, 'component', '') or COMPONENT_OTHER}",
                      f"模型目录：{mm.model_folder or '—'}",
                      f"三角形：{tris:,}",
                      f"贴图：{mm.texture_path or '—'}"]
            if part_group:
                detail.append(f"分组：{' / '.join(part_group.split('/'))}")
            if getattr(mm, "is_crack", False):
                detail.append("类型：损坏 / 残骸变体（默认不显示）")
            if getattr(mm, "is_wire", False):
                detail.append("类型：wire 线框网格")
            if len(mm.instance_matrices) > 1:
                detail.append(f"实例：{len(mm.instance_matrices)} 处"
                              f"（同一份几何多位置绘制）")
            # 分组路径（"/" 多级）：舰载机 → 机型 → 弹药；其余按归属单级分组
            group = part_group or getattr(mm, "component", "") or COMPONENT_OTHER
            out.append(PartEntry(
                key=f"mount:{i}",
                label=label,
                group=group,
                checked=not getattr(mm, "is_crack", False),
                badge=f"{tris:,} 面",
                detail="\n".join(detail),
                format_name=mm.format_name or "",
                crack=bool(getattr(mm, "is_crack", False)),
            ))
        return out

    def _on_ship_loaded(self, result, gen):
        if self._closed or gen != self._load_generation:
            return  # 窗口已关闭或已被新任务取代：丢弃过期结果
        geom, scene = result
        self._loading = False
        self.btn_load.setEnabled(True)
        self.camo_combo.setEnabled(True)
        self.progress.setVisible(False)
        self._set_loading_overlay(False)
        self._current_geom = geom
        self._armor_scene = scene if scene.tri_count else None
        # 内存打点：geom.texture_dds（原始 DDS 字节，导出用）与场景描述是两块大头
        try:
            dds_bytes = sum(len(v) for v in (geom.texture_dds or {}).values())
            bus.log_message.emit(
                f"ℹ️ 3D: 内存打点（几何就绪）—— 原始贴图 {dds_bytes / 1e6:.0f}MB"
                f"（{len(geom.texture_dds or {})} 张）" + memory_suffix())
        except Exception:  # noqa: BLE001 - 诊断失败不影响加载
            pass
        # 船体/装甲互斥：装甲开启时取消船体勾选（保持 UI 与渲染一致）
        if self.cb_armor.isChecked() and self.cb_hull.isChecked():
            self.cb_hull.setChecked(False)
        hidden = self._refresh_parts(geom)
        self.viewport.set_scene(geom, show_hull=self.cb_hull.isChecked(),
                                show_armor=self.cb_armor.isChecked(),
                                armor_scene=self._armor_scene,
                                hidden_meshes=hidden)
        # 同步显示选项到新场景
        self.viewport.set_armor_display(
            opacity=self.opacity_slider.value() / 100.0,
            show_edges=self.cb_edges.isChecked())
        # 涂装下拉框在切船/打开时已按该舰填充，这里不再重建（保持用户当前选择）
        # 构建三级结构树（hidden 板默认不勾选）
        n_hidden = self.armor_panel.set_scene(self._armor_scene)
        self.sel_label.setText("未选中（点击装甲板块选中）")
        if not self._aircraft_only:
            self.cb_armor.setEnabled(True)
        st = geom.stats or {}
        total_v = sum(h.vertex_count for h in geom.hull_meshes)
        total_t = sum(h.indices.size // 3 for h in geom.hull_meshes)
        armor_t = sum(len(a.triangles) for a in geom.armor_meshes)
        known_t = sum(sum(1 for t in a.triangles if t.thickness_mm > 0) for a in geom.armor_meshes)
        mounts_n = len(geom.mounts)
        mounts_v = sum(m.vertex_count for m in geom.mounts)
        aircraft_n = int(st.get("aircraft", 0) or 0)
        aircraft_inst = int(st.get("aircraft_instances", 0) or 0)
        aircraft_ammo = int(st.get("aircraft_ammo", 0) or 0)
        aircraft_names = st.get("aircraft_names") or []
        deck_n = st.get("deck_equipment", 0)
        sub_n = st.get("sub_equipment", 0)
        hp_n = mounts_n - deck_n - sub_n
        if aircraft_n:
            hp_n = max(0, hp_n - len([m for m in geom.mounts
                                      if getattr(m, "component", "") == "舰载机"]))
        warns = len(st.get("warnings", []))
        tex_info = "贴图：已加载" if geom.texture_dds else "贴图：未找到"
        # 装甲结构统计（板块/部件/zone 数）
        if self._armor_scene is not None:
            sc = self._armor_scene
            n_zones = len(sc.zones)
            n_parts = sum(len(parts) for parts in sc.zones.values())
            n_plates = len(sc.plate_keys_by_id)
            struct_info = f"结构：{n_zones} 装甲区 / {n_parts} 部件 / {n_plates} 板块（边界线 {sc.edge_positions.shape[0] // 2:,}）"
        else:
            struct_info = "结构：无装甲数据"
        if self._aircraft_only:
            self.stats_label.setText(
                f"舰载机：{geom.display_name}\n"
                f"机型：{aircraft_n} 型（{'、'.join(aircraft_names) or '—'}）\n"
                f"弹药：{aircraft_ammo} 种挂载\n"
                f"网格：{mounts_n} 个 / {mounts_v:,} 顶点\n"
                f"包围盒：{geom.bounds_size[0]:.2f} × {geom.bounds_size[1]:.2f}"
                f" × {geom.bounds_size[2]:.2f}（模型单位）\n"
                + (f"⚠️ 警告 {warns} 条（见日志）" if warns else "")
            )
        else:
            self.stats_label.setText(
                f"舰船：{geom.display_name}（{geom.game_key}）\n"
                f"模型：{geom.model_folder}\n"
                f"船体：{total_v:,} 顶点 / {total_t:,} 三角形\n"
                f"挂载：{mounts_n} 个（HP {hp_n} + 甲板设备 {deck_n} + 部件子设备 {sub_n}，{mounts_v:,} 顶点）\n"
                + (f"舰载机：{aircraft_n} 型 / {aircraft_inst} 架"
                   + (f"（含弹药 {aircraft_ammo} 种）" if aircraft_ammo else "")
                   + f"：{'、'.join(aircraft_names)}\n"
                   if aircraft_n else "")
                + f"装甲：{armor_t:,} 三角形（厚度已知 {known_t:,}，隐藏板 {n_hidden:,}）\n"
                f"{struct_info}\n"
                f"{tex_info}\n"
                f"包围盒：{geom.bounds_size[0]:.1f} × {geom.bounds_size[1]:.1f} × {geom.bounds_size[2]:.1f}\n"
                + (f"⚠️ 警告 {warns} 条（见日志）" if warns else "")
            )
        # 把加载警告逐条写入日志区（此前只显示"警告 N 条（见日志）"但日志区从未收到内容）
        for w in st.get("warnings", []):
            bus.log_message.emit(f"⚠️ 3D 加载警告: {w}")
        bus.log_message.emit(
            f"✅ 3D: {geom.display_name} 加载完成（船体 {total_t:,} 三角形 / "
            f"挂载 {mounts_n} 个（HP {hp_n} + 甲板设备 {deck_n} + 部件子设备 {sub_n}） / "
            f"装甲 {armor_t:,}"
            + (f" / 舰载机 {aircraft_n} 型 {aircraft_inst} 架"
               + (f"（弹药 {aircraft_ammo} 种）" if aircraft_ammo else "")
               if aircraft_n else "") + "）")
        self.ship_loaded.emit(geom.game_key)
        # 换船/重载后：把下拉里当前选中的贴图层涂装套上（独立建模皮肤已在解析时替换模型）
        it = self.camo_combo.currentData()
        if it is not None and getattr(it, "is_texture_camo", False):
            self._apply_camo(it)
        # 加载期间又收到新的 open_ship 请求 → 现在兑现
        self._try_load_pending()

    def _on_ship_error(self, err, gen):
        if self._closed or gen != self._load_generation:
            return  # 窗口已关闭或已被新任务取代：丢弃过期结果
        self._loading = False
        self.btn_load.setEnabled(True)
        self.camo_combo.setEnabled(True)
        self.progress.setVisible(False)
        self._set_loading_overlay(False)
        self.stats_label.setText(f"加载失败: {err}")
        # 失败时不能留上一艘船的画面呆在这（部件树已清空、状态写着失败）
        self.viewport.clear_scene()
        self._active_ship_key = ""
        bus.log_message.emit(f"❌ 3D 加载失败: {err}")
        # 加载失败也要兑现挂起请求，避免按钮点击被吞掉
        self._try_load_pending()

    # ── 涂装切换（DB 优先列表 + 预览图 + 应用）─────────────

    def _camo_service(self):
        from services.camo_service import CamoService
        svc = self._get_service()
        cache = None
        try:
            cache = svc._get_assets_cache()
        except Exception:  # noqa: BLE001
            cache = None
        bin_folder = ""
        try:
            from app.application import app as app_ctx
            bin_folder = app_ctx.ctx.bin_folder or ""
        except Exception:  # noqa: BLE001
            pass
        return CamoService(extractor=svc._get_extractor(), cache=cache, bin_folder=bin_folder)

    def _populate_camos(self, ship=None):
        if ship is None:
            ship = self._selected_ship()
        if ship is None:
            return
        from services.camo_service import (ORIGIN_EXPENDABLE, ORIGIN_MODEL,
                                           ORIGIN_NONE, ORIGIN_SHIP, ORIGIN_UNIVERSAL)

        self._camo_infos: list = []
        self.camo_combo.clear()
        # 归属权威来源：Vehicle.permoflages()（含 nativePermoflage）
        permo: set[str] = set()
        service = self._camo_service()
        try:
            permo = service.permoflages_for_ship(ship.game_key)
        except Exception as exc:  # noqa: BLE001
            bus.log_message.emit(f"⚠️ 涂装归属查询失败({ship.game_key}): {exc}")
        try:
            infos = service.list_camos(
                {ship.game_key, ship.model_folder}, ship_permoflages=permo)
        except Exception as exc:  # noqa: BLE001
            infos = []
            bus.log_message.emit(f"⚠️ 涂装列表加载失败: {exc}")
        self._camo_infos = infos
        # 按来源分组：无涂装 → 限定 → 独立建模皮肤 → 通用 → 消耗型
        groups = ((ORIGIN_NONE, ""), (ORIGIN_SHIP, "限定涂装"), (ORIGIN_MODEL, "独立建模皮肤"),
                  (ORIGIN_UNIVERSAL, "通用涂装"), (ORIGIN_EXPENDABLE, "消耗型涂装"))
        self.camo_combo.blockSignals(True)
        from collections import Counter

        for origin, title in groups:
            items = [it for it in infos if it.origin == origin]
            if not items:
                continue
            if title:
                self._add_camo_group_header(title)
            # 同组同名（不同 camo 材质/皮肤索引）在下拉里补注来源，避免选中错的那个
            dup = Counter(it.display_name for it in items)
            for it in items:
                label = it.display_name
                if dup[it.display_name] > 1 and it.raw_name and it.raw_name != it.display_name:
                    label = f"{it.display_name}（{it.raw_name}）"
                self.camo_combo.addItem(self._camo_icon(it), label, it)
        # 默认选中「无涂装」
        if self.camo_combo.count():
            self.camo_combo.setCurrentIndex(0)
        self.camo_combo.blockSignals(False)
        self._update_camo_icon()

    def _add_camo_group_header(self, title: str) -> None:
        """下拉里的分组标题：文本由 `_CamoGroupHeaderDelegate` 画成分隔条，不可选。"""
        self.camo_combo.addItem(title, None)
        model = self.camo_combo.model()
        idx = self.camo_combo.count() - 1
        item = model.item(idx) if model is not None else None
        if item is not None:
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled
                          & ~Qt.ItemFlag.ItemIsSelectable)

    def _camo_icon(self, it) -> QIcon:
        path = getattr(it, "icon_path", "") if it is not None else ""
        if not path:
            return QIcon()
        p = get_data_dir() / path
        if not p.exists():
            return QIcon()
        pix = QPixmap(str(p))
        if pix.isNull():
            return QIcon()
        return QIcon(pix)

    def _on_camo_changed(self):
        self._update_camo_icon()
        it = self.camo_combo.currentData()
        if it is None:
            return
        if it.needs_model_reload:
            self.stats_label.setText(
                f"已选择皮肤：{it.display_name}\n点击「加载」重新载入模型")
            return
        if self._loading:
            self.stats_label.setText(f"已选择涂装：{it.display_name}\n（模型解析中，完成后自动应用）")
            return
        self._apply_camo(it)

    def _update_camo_icon(self):
        idx = self.camo_combo.currentIndex()
        it = self.camo_combo.currentData()
        if idx < 0:
            return
        self.camo_combo.setItemIcon(idx, self._camo_icon(it))

    def _show_geom(self, geom) -> None:
        """按当前显示选项把几何送给视口（保留部件树勾选状态）。"""
        self.viewport.set_scene(geom, show_hull=self.cb_hull.isChecked(),
                                show_armor=self.cb_armor.isChecked(),
                                armor_scene=self._armor_scene,
                                hidden_meshes=self.parts_panel.hidden_keys())
        self.viewport.set_armor_display(opacity=self.opacity_slider.value() / 100.0,
                                        show_edges=self.cb_edges.isChecked())

    def _apply_camo(self, scheme):
        """切换涂装：贴图层只换贴图（后台合成 → 主线程换场景），独立建模皮肤重载模型。"""
        geom = self._current_geom
        if geom is None:
            return
        if scheme.needs_model_reload:
            self._reload_model_variant(scheme)
            return
        if scheme.origin == "none" or scheme.entry is None:
            self._camo_generation += 1          # 作废还在解码的旧涂装
            self._show_geom(geom)
            self.stats_label.setText("已恢复无涂装")
            bus.log_message.emit("🎨 恢复默认模型")
            return

        self._camo_generation += 1
        gen = self._camo_generation
        svc = self._get_service()
        entry = scheme.entry
        self.stats_label.setText(f"正在生成涂装贴图：{scheme.display_name} ...")

        def _work(cancel_event):
            overrides = svc.build_camo_overrides(geom, entry, svc._get_extractor())
            return svc.apply_camo_overrides(geom, overrides), len(overrides)

        if self._camo_task is not None:
            self._camo_task.cancel()
        self._camo_task = run_async(
            _work,
            on_finished=lambda r: self._on_camo_applied(r, scheme, gen),
            on_error=lambda e: self._on_camo_error(e, gen),
            cancel_event=threading.Event(),
        )

    def _on_camo_applied(self, result, scheme, gen) -> None:
        if self._closed or gen != self._camo_generation:
            return  # 已被新涂装/新舰船取代
        self._camo_task = None
        geom, n = result
        if not n:
            # 没有任何部件可覆盖（例如整船手绘涂装只列了飞机）→ 保持原样并复位下拉
            self._reset_camo_selection()
            self.stats_label.setText(f"涂装 {scheme.display_name} 无可套用部件（已保持原样）")
            bus.log_message.emit(
                f"⚠️ 涂装 {scheme.display_name} 未命中任何可覆盖部件（玻璃/网格/未列出的部件保持原样）")
            return
        self._show_geom(geom)
        self.stats_label.setText(f"已应用涂装：{scheme.display_name}")
        bus.log_message.emit(f"🎨 应用涂装 {scheme.display_name}：覆盖 {n} 处材质（仅换贴图）")

    def _on_camo_error(self, err, gen) -> None:
        if self._closed or gen != self._camo_generation:
            return
        self._camo_task = None
        self._reset_camo_selection()
        self.stats_label.setText(f"涂装应用失败（已恢复无涂装）: {err}")
        bus.log_message.emit(f"⚠️ 涂装应用失败（已恢复无涂装）: {err}")

    def _reset_camo_selection(self) -> None:
        """把下拉复位到「无涂装」（失败/无命中时避免高亮一个没显示的涂装）。"""
        if self.camo_combo.count() <= 0:
            return
        self.camo_combo.blockSignals(True)
        self.camo_combo.setCurrentIndex(0)
        self.camo_combo.blockSignals(False)
        self._update_camo_icon()

    def _reload_model_variant(self, scheme):
        """origin="model"：把船体/挂载模型替换成皮肤变体并异步重载。"""
        if self._loading:
            return
        ship = self._selected_ship()
        if ship is None:
            return
        from dataclasses import replace as dc_replace
        if scheme.model_folder:
            ship = dc_replace(ship, model_folder=scheme.model_folder)
        if self._load_task is not None:
            self._load_task.cancel()
        self._load_generation += 1
        gen = self._load_generation
        self._loading = True
        self.btn_load.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.stats_label.setText(f"应用皮肤 {scheme.display_name}...")
        self._set_loading_overlay(True, f"应用皮肤 {scheme.display_name}...")

        def _work(ce):
            geom = self._get_service().load_ship(
                ship, progress_cb=lambda p, m: self._on_progress(p, m, gen),
                cancel_event=ce, model_replace=scheme.model_replace or None,
                skin=scheme.skin or None)
            from models.armor_scene import ArmorScene
            scene = ArmorScene.build(geom.armor_meshes, cancel_event=ce)
            return geom, scene

        self._load_task = run_async(
            _work,
            on_finished=lambda r: self._on_ship_loaded(r, gen),
            on_error=lambda e: self._on_ship_error(e, gen),
            cancel_event=threading.Event(),
        )

    # ── 模型导出（渲染 / 装甲 分开）─────────────────────

    def _start_export(self, armor: bool):
        """导出入口：选路径 → 后台导出（只读 ShipGeometry/ArmorScene）。"""
        if self._loading or self._exporting:
            return
        geom = self._current_geom
        if geom is None:
            self.export_status.setText("请先加载舰船模型")
            bus.log_message.emit("⚠️ 导出: 请先加载舰船模型")
            return
        if armor and (self._armor_scene is None or not self._armor_scene.tri_count):
            self.export_status.setText("当前舰船没有装甲数据")
            bus.log_message.emit("⚠️ 导出: 当前舰船没有装甲数据")
            return
        base = (geom.display_name or geom.game_key).replace(" ", "_")
        base = base.replace("/", "_").replace("\\", "_").replace(":", "_")
        default_name = f"{base}_armor.glb" if armor else f"{base}_render.glb"
        title = "导出装甲模型 (GLB)" if armor else "导出渲染模型 (GLB)"
        path, _ = QFileDialog.getSaveFileName(self, title, default_name,
                                              "glTF 2.0 Binary (*.glb)")
        if not path:
            return
        if not path.lower().endswith(".glb"):
            path += ".glb"
        self._begin_export(path, armor)

    def _begin_export(self, path: str, armor: bool):
        """启动后台导出任务（后台线程只读几何对象，不触碰 Qt/OpenGL）。"""
        import numpy as np
        self._exporting = True
        self._export_task = None
        for b in (self.btn_export_render, self.btn_export_armor):
            b.setEnabled(False)
        self.export_progress.setVisible(True)
        self.export_progress.setValue(0)
        self.export_status.setText("导出中，请稍候...")
        geom = self._current_geom
        armor_scene = self._armor_scene
        # 主线程读取控件状态（后台线程不得触碰 Qt）
        export_skins = bool(self.chk_export_skins.isChecked())
        # 冻结当前查看器的装甲显隐掩码（后台线程读取快照）
        visible = None
        if armor and armor_scene is not None and self.viewport._visible_tris is not None:
            visible = np.asarray(self.viewport._visible_tris, dtype=bool).copy()

        def _work(cancel_event):
            from services.export_service import (
                GlbRenderOptions, export_armor_glb, export_render_glb)
            if armor:
                return export_armor_glb(
                    geom, armor_scene, path, visible_tris=visible,
                    cancel_event=cancel_event,
                    progress_cb=lambda p, m: self.export_progress_changed.emit(float(p), m))
            return export_render_glb(
                geom, path, cancel_event=cancel_event,
                options=GlbRenderOptions(export_skins=export_skins),
                progress_cb=lambda p, m: self.export_progress_changed.emit(float(p), m))

        self._export_task = run_async(
            _work,
            on_finished=self._on_export_done,
            on_error=self._on_export_error,
            cancel_event=threading.Event(),
        )

    def _on_export_progress(self, pct: float, msg: str) -> None:
        """主线程更新导出进度条（由后台线程经信号投递）。"""
        if self._closed or not self._exporting:
            return
        pct = max(0.0, min(100.0, float(pct)))
        self.export_progress.setValue(int(pct))
        self.export_progress.setFormat(f"{msg}  {pct:.0f}%")

    def _on_export_done(self, report):
        if self._closed:
            return
        self._exporting = False
        for b in (self.btn_export_render, self.btn_export_armor):
            b.setEnabled(True)
        self.export_progress.setVisible(False)
        self.export_status.setText("")
        for w in report.warnings:
            bus.log_message.emit(f"⚠️ 导出警告: {w}")
        bus.log_message.emit(report.summary())
        QMessageBox.information(self, "导出完成", report.summary())

    def _on_export_error(self, err):
        if self._closed:
            return
        self._exporting = False
        for b in (self.btn_export_render, self.btn_export_armor):
            b.setEnabled(True)
        self.export_progress.setVisible(False)
        self.export_status.setText("导出失败")
        bus.log_message.emit(f"❌ 导出失败: {err}")
        QMessageBox.warning(self, "导出失败", f"导出失败：{err}")

    # ── 生命周期 ─────────────────────────────────────────

    def _on_log(self, msg: str):
        # 后台线程进度消息走日志面板，这里无需额外处理
        pass

    def center_on_screen(self, relative_to=None):
        from utils.window_utils import center_on_screen
        center_on_screen(self, relative_to)

    def showEvent(self, event):
        # 重新显示：清除关闭状态，按需重载舰船列表/兑现挂起请求
        self._closed = False
        self._init_split_sizes()
        self._start_ships_load()
        self._try_load_pending()
        super().showEvent(event)

    def _init_split_sizes(self) -> None:
        """首次显示时把左侧纵列设成偏好宽度（后续拖动由用户自己决定）。"""
        if getattr(self, "_split_ready", False):
            return
        self._split_ready = True
        w = self.parts_panel.preferred_width
        total = self.body_split.width()
        if total > w + 240:
            self.body_split.setSizes([w, total - w])

    def closeEvent(self, event):
        self._closed = True
        # 后台任务收尾：舰船列表快速查询用协作式取消；模型加载是只读/内存型，
        # 用 kill() 强制终止（无论进度如何立即结束），避免关闭后仍在后台解析。
        if self._ships_task is not None:
            self._ships_task.cancel()
        if self._load_task is not None:
            self._load_task.kill(timeout=1.0)
        self._load_task = None
        if self._camo_task is not None:
            self._camo_task.cancel()
            self._camo_task = None
        self._camo_generation += 1
        self._ships_task = None
        # 导出任务：只读几何/内存型，取消并强制收尾（写入外部路径，不阻塞关闭）
        if self._export_task is not None:
            self._export_task.cancel()
            self._export_task.kill(timeout=1.0)
        self._export_task = None
        self._exporting = False
        # 释放服务层缓存的本次加载重内存（挂载几何/贴图/材质/快照等），
        # 否则关闭后内存仍被单例 GeometryService 占用
        if self._service is not None:
            self._service.release_load_caches()
        # 舰船列表尚未就绪时允许重新打开后重载；模型加载状态复位
        self._loading_ships = False
        self._loading = False
        # 清空涂装/挂起/查看状态，避免关闭后再打开残留上一次加载数据
        self._pending_ship_id = None
        self._camo_infos = []
        self.camo_combo.blockSignals(True)
        self.camo_combo.clear()
        self.camo_combo.blockSignals(False)
        self.progress.setVisible(False)
        self.stats_label.setText("未加载模型（请选择涂装后点击「加载」）")
        self.sel_label.setText("未选中（点击装甲板块选中）")
        # 停止转圈并隐藏加载覆盖层（窗口仍在，控件可安全访问）
        self._set_loading_overlay(False)
        self._save_geometry()
        self.viewport.clear_scene()
        self._current_geom = None
        self._armor_scene = None
        self.armor_panel.clear()
        super().closeEvent(event)

    def _save_geometry(self):
        try:
            self._settings.setValue("geom_win_geometry", self.saveGeometry())
        except Exception:  # noqa: BLE001
            pass

    def _restore_geometry(self) -> bool:
        try:
            geo = self._settings.value("geom_win_geometry")
            if geo:
                self.restoreGeometry(geo)
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _ensure_default_width(self) -> None:
        """默认宽度兜底：旧配置里存的窗口比 :attr:`DEFAULT_WIDTH` 窄时自动加宽。

        只改宽度（保持位置与高度），并夹到当前屏幕可用区域内；
        用户自己调得比默认更宽时不做任何改动。
        """
        from PySide6.QtWidgets import QApplication

        if self.width() >= self.DEFAULT_WIDTH:
            return
        screen = (QApplication.screenAt(self.frameGeometry().center())
                  or self.screen() or QApplication.primaryScreen())
        avail = screen.availableGeometry() if screen is not None else None
        width = self.DEFAULT_WIDTH if avail is None else min(self.DEFAULT_WIDTH, avail.width())
        if width <= self.width():
            return
        x = self.x()
        if avail is not None and x + width > avail.right() + 1:
            x = max(avail.left(), avail.right() + 1 - width)
        self.setGeometry(x, self.y(), width, self.height())
