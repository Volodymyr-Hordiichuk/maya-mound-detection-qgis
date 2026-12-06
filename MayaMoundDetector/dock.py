# -*- coding: utf-8 -*-
"""
Dock panel: settings, mode, imagery / GT layers, area selection, run,
progress and report. Prepares a run in the main thread and starts the
background SegmentationTask.
"""

import os
import re
import tempfile
import time

from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeatureRequest,
    QgsGeometry,
    QgsPointXY,
    QgsRectangle,
    QgsMapLayerProxyModel,
    QgsMapLayerType,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.gui import (
    QgsCheckableComboBox,
    QgsCollapsibleGroupBox,
    QgsFileWidget,
    QgsMapLayerComboBox,
    QgsRubberBand,
)
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .core import settings as plugin_settings
from .core import styles
from .core.task import FUSION_NAMES, SegmentationTask
from .core.tiling import TileGrid
from .map_tool import (
    PolygonDrawTool,
    RectangleSelectTool,
    rectangle_geometry,
)
from .review import ReviewBox

WEB_MERCATOR = QgsCoordinateReferenceSystem("EPSG:3857")
# Custom property marking layers created by this plugin (results)
RESULT_PROPERTY = "maya_mound_detector/result"
WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")


class MoundDock(QDockWidget):

    def __init__(self, iface):
        super().__init__("Maya Mound Detector")
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.settings = plugin_settings.load()
        self.area = None          # QgsRectangle in EPSG:3857
        self.polygon = None       # QgsGeometry in EPSG:3857 (polygon area)
        self.task = None
        self.map_tool = None

        self.rubber_band = QgsRubberBand(
            self.canvas, QgsWkbTypes.PolygonGeometry
        )
        self.rubber_band.setColor(QColor(255, 80, 30, 220))
        self.rubber_band.setFillColor(QColor(255, 80, 30, 25))
        self.rubber_band.setWidth(2)

        self._build_ui()
        self._fill_layers()
        project = QgsProject.instance()
        project.layersAdded.connect(self._fill_layers)
        project.layersRemoved.connect(self._fill_layers)
        self._fill_models(self.settings["model_dir"])
        self.cb_model.currentIndexChanged.connect(self._on_model_changed)
        self._on_model_changed()
        self._update_mode()

    # ============================================================
    # UI
    # ============================================================

    def _build_ui(self):
        root = QWidget()
        layout = QVBoxLayout(root)

        # Mode -------------------------------------------------------
        mode_box = QHBoxLayout()
        self.rb_segment = QRadioButton("Segmentation")
        self.rb_validate = QRadioButton("Validation (GT polygons)")
        self.rb_segment.setChecked(True)
        group = QButtonGroup(self)
        group.addButton(self.rb_segment)
        group.addButton(self.rb_validate)
        self.rb_segment.toggled.connect(self._update_mode)
        mode_box.addWidget(self.rb_segment)
        mode_box.addWidget(self.rb_validate)
        layout.addLayout(mode_box)

        # Layers -----------------------------------------------------
        form = QFormLayout()
        self.cb_layers = QgsCheckableComboBox()
        self.cb_layers.setDefaultText("Choose imagery layers")
        self.cb_layers.checkedItemsChanged.connect(self._update_fusion)
        # Also when a check state is set from code (checkedItemsChanged
        # only fires for clicks in the list)
        self.cb_layers.model().itemChanged.connect(self._update_fusion)
        form.addRow("Imagery layers", self.cb_layers)

        self.cb_fusion = QComboBox()
        for key in ("max", "vote", "mean"):
            self.cb_fusion.addItem(FUSION_NAMES[key].capitalize(), key)
        self.cb_fusion.setCurrentIndex(
            max(0, self.cb_fusion.findData(self.settings["fusion"]))
        )
        form.addRow("Combine", self.cb_fusion)

        model_box = QHBoxLayout()
        self.cb_model = QComboBox()
        self.cb_model.setToolTip("Models found in the plugin's models/ folder")
        model_box.addWidget(self.cb_model, 1)
        self.btn_model = QToolButton()
        self.btn_model.setText("…")
        self.btn_model.setToolTip("Use a model folder from somewhere else")
        self.btn_model.clicked.connect(self._browse_model)
        model_box.addWidget(self.btn_model)
        form.addRow("Model", model_box)
        threshold_box = QHBoxLayout()
        self.sp_threshold = QDoubleSpinBox()
        self.sp_threshold.setRange(0.01, 0.99)
        self.sp_threshold.setSingleStep(0.01)
        self.sp_threshold.setDecimals(2)
        self.sp_threshold.setToolTip(
            "A pixel is a mound if its probability is above this value.\n"
            "Higher = fewer, more certain detections. Remembered per model."
        )
        self.sp_threshold.valueChanged.connect(self._on_threshold_changed)
        threshold_box.addWidget(self.sp_threshold, 1)
        self.btn_threshold_reset = QToolButton()
        self.btn_threshold_reset.setText("↺")
        self.btn_threshold_reset.setToolTip("Back to the model card value")
        self.btn_threshold_reset.clicked.connect(self._reset_threshold)
        threshold_box.addWidget(self.btn_threshold_reset)
        form.addRow("Threshold", threshold_box)

        self.cb_gt = QgsMapLayerComboBox()
        self.cb_gt.setFilters(QgsMapLayerProxyModel.PolygonLayer)
        self.chk_gt_selected = QCheckBox("Selected features only")
        self.lbl_gt = QLabel("Ground truth")
        form.addRow(self.lbl_gt, self.cb_gt)
        form.addRow("", self.chk_gt_selected)

        output_box = QHBoxLayout()
        self.chk_save = QCheckBox()
        self.chk_save.setChecked(self.settings["save_output"])
        self.chk_save.setToolTip("Checked: keep all results and tile images "
                                 "in this folder")
        output_box.addWidget(self.chk_save)
        self.fw_output = QgsFileWidget()
        self.fw_output.setStorageMode(QgsFileWidget.GetDirectory)
        self.fw_output.setFilePath(self.settings["output_dir"])
        self.fw_output.setEnabled(self.chk_save.isChecked())
        self.chk_save.toggled.connect(self.fw_output.setEnabled)
        output_box.addWidget(self.fw_output, 1)
        form.addRow("Output folder", output_box)
        layout.addLayout(form)

        # Area -------------------------------------------------------
        area_box = QGridLayout()
        self.btn_draw = QPushButton("Draw rectangle")
        self.btn_draw.clicked.connect(self._start_selection)
        self.btn_polygon = QPushButton("Draw polygon")
        self.btn_polygon.setToolTip("Click the corners, right-click to finish "
                                    "(Backspace removes the last corner, Esc "
                                    "cancels)")
        self.btn_polygon.clicked.connect(self._start_polygon)
        self.btn_selected = QPushButton("From polygon layer")
        self.btn_selected.setToolTip("The active polygon layer: its selected "
                                     "features, or all features if none is "
                                     "selected")
        self.btn_selected.clicked.connect(self._use_selected_polygons)
        self.btn_extent = QPushButton("Use map extent")
        self.btn_extent.clicked.connect(
            lambda: self._set_area(self.canvas.extent())
        )
        area_box.addWidget(self.btn_draw, 0, 0)
        area_box.addWidget(self.btn_polygon, 0, 1)
        area_box.addWidget(self.btn_selected, 1, 0)
        area_box.addWidget(self.btn_extent, 1, 1)
        layout.addLayout(area_box)
        self.lbl_area = QLabel("No area selected.")
        self.lbl_area.setWordWrap(True)
        layout.addWidget(self.lbl_area)

        # Run --------------------------------------------------------
        run_box = QHBoxLayout()
        self.btn_run = QPushButton("▶  Run")
        self.btn_run.clicked.connect(self._run)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel)
        run_box.addWidget(self.btn_run)
        run_box.addWidget(self.btn_cancel)
        layout.addLayout(run_box)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        layout.addWidget(self.progress)

        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMinimumHeight(180)
        layout.addWidget(self.txt_log, 1)

        # Review -----------------------------------------------------
        self.review = ReviewBox(self.iface, self.log)
        self.review.setCollapsed(True)
        layout.addWidget(self.review)

        # Settings ---------------------------------------------------
        box = QgsCollapsibleGroupBox("Settings")
        box.setCollapsed(True)
        settings_form = QFormLayout(box)

        self.fw_python = QgsFileWidget()
        self.fw_python.setFilePath(self.settings["python_path"])
        self.fw_python.setFilter("Python (python.exe python python3)")
        settings_form.addRow("Python with PyTorch", self.fw_python)

        self.cb_device = QComboBox()
        self.cb_device.addItems(["auto", "cuda", "cpu"])
        self.cb_device.setCurrentText(self.settings["device"])
        settings_form.addRow("Device", self.cb_device)

        self.sp_overlap = QDoubleSpinBox()
        self.sp_overlap.setRange(0.0, 0.75)
        self.sp_overlap.setSingleStep(0.05)
        self.sp_overlap.setValue(self.settings["overlap"])
        settings_form.addRow("Tile overlap", self.sp_overlap)

        self.sp_min_area = QDoubleSpinBox()
        self.sp_min_area.setRange(0.0, 10000.0)
        self.sp_min_area.setSuffix(" m²")
        self.sp_min_area.setValue(self.settings["min_area_m2"])
        settings_form.addRow("Min. object area", self.sp_min_area)

        layout.addWidget(box)
        self.setWidget(root)

    def _update_mode(self):
        validation = self.rb_validate.isChecked()
        for widget in (self.lbl_gt, self.cb_gt, self.chk_gt_selected):
            widget.setVisible(validation)

    def _read_settings(self):
        self.settings.update({
            "python_path": self.fw_python.filePath(),
            "model_dir": self.cb_model.currentData() or "",
            "output_dir": self.fw_output.filePath(),
            "device": self.cb_device.currentText(),
            "overlap": self.sp_overlap.value(),
            "min_area_m2": self.sp_min_area.value(),
            "save_output": self.chk_save.isChecked(),
            "fusion": self.cb_fusion.currentData(),
            "threshold": round(self.sp_threshold.value(), 2),
        })
        plugin_settings.save(self.settings)
        return self.settings

    def log(self, text):
        self.txt_log.appendPlainText(text)

    # ============================================================
    # IMAGERY LAYERS
    # ============================================================

    def _fill_layers(self, *args):
        """All raster layers of the project; keeps the checked ones."""
        checked = set(self.cb_layers.checkedItemsData())
        self.cb_layers.blockSignals(True)
        self.cb_layers.clear()
        layers = [layer for layer in QgsProject.instance().mapLayers().values()
                  if layer.type() == QgsMapLayerType.RasterLayer]
        for layer in sorted(layers, key=lambda l: l.name().lower()):
            self.cb_layers.addItem(layer.name(), layer.id())
            if layer.id() in checked:
                self.cb_layers.setItemCheckState(
                    self.cb_layers.count() - 1, Qt.Checked
                )
        self.cb_layers.blockSignals(False)
        self._update_fusion()

    def _update_fusion(self, *args):
        # Combining only matters with two or more layers
        self.cb_fusion.setEnabled(len(self.cb_layers.checkedItemsData()) > 1)

    # ============================================================
    # MODEL
    # ============================================================

    def _fill_models(self, select=None):
        """List the models in models/ (+ the selected folder if it lives
        elsewhere) and select `select`."""
        models = plugin_settings.list_models()
        folders = [folder for _, folder in models]
        if select and select not in folders:
            try:
                card = plugin_settings.load_model_card(select)
                models.append((card.get("name", select), select))
            except (OSError, ValueError):
                pass

        self.cb_model.blockSignals(True)
        self.cb_model.clear()
        for name, folder in models:
            self.cb_model.addItem(name, folder)
            self.cb_model.setItemData(self.cb_model.count() - 1, folder,
                                      Qt.ToolTipRole)
        index = self.cb_model.findData(select) if select else -1
        self.cb_model.setCurrentIndex(index if index >= 0 else 0)
        self.cb_model.blockSignals(False)

    def _on_model_changed(self, *args):
        folder = self.cb_model.currentData()
        if not folder:
            return
        try:
            card = plugin_settings.load_model_card(folder)
        except Exception as error:
            self.log(f"Model: {error}")
            return
        self.card_threshold = float(card["output"]["threshold"])
        self.sp_threshold.blockSignals(True)
        self.sp_threshold.setValue(plugin_settings.load_threshold(folder, card))
        self.sp_threshold.blockSignals(False)
        self.settings["model_dir"] = folder
        plugin_settings.save({"model_dir": folder})
        if self.area is not None:
            self._describe_area()

    def _on_threshold_changed(self, value):
        folder = self.cb_model.currentData()
        if folder:
            plugin_settings.save_threshold(folder, value)

    def _reset_threshold(self):
        folder = self.cb_model.currentData()
        if folder:
            plugin_settings.reset_threshold(folder)
            self.sp_threshold.blockSignals(True)
            self.sp_threshold.setValue(getattr(self, "card_threshold", 0.5))
            self.sp_threshold.blockSignals(False)

    def _browse_model(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Model folder (with model_card.json)",
            self.cb_model.currentData() or plugin_settings.MODELS_DIR
        )
        if not folder:
            return
        try:
            plugin_settings.load_model_card(folder)
        except Exception as error:
            self.log(f"Not a model folder: {error}")
            return
        self._fill_models(folder)
        self._on_model_changed()

    # ============================================================
    # AREA
    # ============================================================

    def _start_selection(self):
        self.map_tool = RectangleSelectTool(self.canvas, self._set_area)
        self.canvas.setMapTool(self.map_tool)

    def _start_polygon(self):
        self.map_tool = PolygonDrawTool(self.canvas, self._set_polygon)
        self.canvas.setMapTool(self.map_tool)

    def _set_area(self, rect):
        canvas_crs = self.canvas.mapSettings().destinationCrs()
        to_mercator = QgsCoordinateTransform(
            canvas_crs, WEB_MERCATOR, QgsProject.instance()
        )
        self.area = to_mercator.transformBoundingBox(rect)
        self.polygon = None

        # Show the area on the map (in canvas CRS)
        self.rubber_band.setToGeometry(rectangle_geometry(rect), None)
        self._describe_area()

    def _set_polygon(self, geometry):
        """Polygon drawn on the map (canvas CRS)."""
        canvas_crs = self.canvas.mapSettings().destinationCrs()
        polygon = QgsGeometry(geometry)
        polygon.transform(QgsCoordinateTransform(
            canvas_crs, WEB_MERCATOR, QgsProject.instance()
        ))
        self._apply_polygon(polygon)

    def _use_selected_polygons(self):
        """Area from a polygon layer:
        1. active polygon layer with a selection -> its selected features
        2. active polygon layer without a selection -> all its features
        3. otherwise the selected features of any other polygon layer
        Layers created by this plugin (detections, GT) are never used."""
        def usable(layer):
            return (isinstance(layer, QgsVectorLayer)
                    and layer.geometryType() == QgsWkbTypes.PolygonGeometry
                    and not layer.customProperty(RESULT_PROPERTY, False))

        active = self.iface.activeLayer()
        if usable(active):
            layers = [active]
            use_all = active.selectedFeatureCount() == 0
        else:
            layers = [layer for layer in QgsProject.instance().mapLayers().values()
                      if usable(layer) and layer.selectedFeatureCount() > 0]
            use_all = False
        if not layers:
            self.log("Make the polygon layer with the area active in the Layers "
                     "panel (or select polygons in it), then press From polygon "
                     "layer again.")
            return

        parts = []
        for layer in layers:
            to_mercator = QgsCoordinateTransform(
                layer.crs(), WEB_MERCATOR, QgsProject.instance()
            )
            features = (layer.getFeatures() if use_all
                        else layer.getSelectedFeatures())
            for feature in features:
                geometry = QgsGeometry(feature.geometry())
                if not geometry.isEmpty():
                    geometry.transform(to_mercator)
                    parts.append(geometry.makeValid())
        if not parts:
            self.log("The selected features have no geometry.")
            return
        names = ", ".join(f"'{layer.name()}'" for layer in layers)
        what = "all" if use_all else "selected"
        self.log(f"Area: {what} {len(parts)} polygon(s) of {names}.")
        self._apply_polygon(QgsGeometry.unaryUnion(parts))

    def _apply_polygon(self, polygon):
        """Polygon area of interest in EPSG:3857."""
        if polygon.isEmpty() or polygon.area() <= 0:
            self.log("The polygon is empty.")
            return
        self.polygon = polygon
        self.area = polygon.boundingBox()
        shown = QgsGeometry(polygon)
        shown.transform(QgsCoordinateTransform(
            WEB_MERCATOR, self.canvas.mapSettings().destinationCrs(),
            QgsProject.instance()
        ))
        self.rubber_band.setToGeometry(shown, None)
        self._describe_area()

    def _grid(self, settings, card):
        """Tile grid of the area; for a polygon only the tiles whose centre
        lies inside it."""
        grid = TileGrid(self._extent_tuple(), self._area_lat(), card,
                        settings["overlap"])
        if self.polygon is not None:
            # Same tiles, but the outputs cover them whole (not cut at the
            # polygon's bounding box)
            grid = TileGrid(grid.full_extent(), self._area_lat(), card,
                            settings["overlap"])
            grid.select(self._polygon_tiles(grid))
        return grid

    def _polygon_tiles(self, grid):
        """Indices of the tiles whose centre lies inside the polygon
        (one vectorised test for all tiles, fast also for 100 000+ tiles)."""
        import numpy as np
        import shapely
        from shapely import wkb

        polygon = wkb.loads(bytes(self.polygon.asWkb()))
        shapely.prepare(polygon)
        x, y = grid.centres()
        selected = np.flatnonzero(shapely.contains_xy(polygon, x, y)).tolist()
        if not selected:
            # Small polygon: no tile centre inside -> the tile that contains
            # a point of the polygon
            point = self.polygon.pointOnSurface().asPoint()
            for index, _, _, (xmin, ymin, xmax, ymax) in grid.all_tiles():
                if xmin <= point.x() <= xmax and ymin <= point.y() <= ymax:
                    selected.append(index)
                    break
        return selected
    def _tiles_geometry(self, grid):
        """Union of the tiles in use (EPSG:3857)."""
        return QgsGeometry.unaryUnion([
            QgsGeometry.fromRect(QgsRectangle(*extent))
            for _, _, _, extent in grid.tiles()
        ])

    def _area_lat(self):
        to_wgs84 = QgsCoordinateTransform(
            WEB_MERCATOR, WGS84, QgsProject.instance()
        )
        return to_wgs84.transform(self.area.center()).y()

    def _describe_area(self):
        settings = self._read_settings()
        try:
            card = plugin_settings.load_model_card(settings["model_dir"])
        except Exception as error:
            self.lbl_area.setText(f"Model: {error}")
            return
        grid = self._grid(settings, card)
        if self.polygon is None:
            self.lbl_area.setText(
                f"Area: {grid.area_km2():.3f} km² "
                f"({grid.ground_size_m()[0]:.0f} x "
                f"{grid.ground_size_m()[1]:.0f} m), {len(grid)} tile(s)"
            )
            return
        self.lbl_area.setText(
            f"Polygon: {len(grid)} of {grid.total} tiles (centre inside), "
            f"{grid.processed_area_km2():.3f} km² processed"
        )

    def _extent_tuple(self):
        return (self.area.xMinimum(), self.area.yMinimum(),
                self.area.xMaximum(), self.area.yMaximum())

    # ============================================================
    # RUN
    # ============================================================

    def _run(self):
        if self.task is not None:
            return
        if self.area is None:
            self.log("Select an area first.")
            return
        imagery = [QgsProject.instance().mapLayer(layer_id)
                   for layer_id in self.cb_layers.checkedItemsData()]
        imagery = [layer for layer in imagery if layer is not None]
        if not imagery:
            self.log("Choose at least one imagery layer.")
            return

        settings = dict(self._read_settings())
        try:
            card = plugin_settings.load_model_card(settings["model_dir"])
        except Exception as error:
            self.log(str(error))
            return

        mode = "validation" if self.rb_validate.isChecked() else "segmentation"
        grid = self._grid(settings, card)

        # The plugin keeps the whole area in RAM (mosaic, probabilities, mask,
        # labels: roughly 32 bytes + 3 bytes per imagery layer per pixel).
        # Refuse areas that cannot fit instead of freezing QGIS.
        needed = grid.mosaic_w * grid.mosaic_h * (32 + 3 * len(imagery))
        try:
            import psutil
            available = psutil.virtual_memory().available
        except Exception:
            available = None
        if available is not None and needed > 0.8 * available:
            self.log(f"This area needs about {needed / 1e9:.1f} GB of RAM, but only "
                     f"{available / 1e9:.1f} GB is free. Choose a smaller area.")
            return
        params = {
            "mode": mode,
            "extent": grid.extent,
            # Polygon area: indices of the tiles to process (None = all)
            "tile_indices": (sorted(grid.selected)
                             if grid.selected is not None else None),
            "centre_lat": self._area_lat(),
            # Own copies of the layers for the worker thread
            "layers": _layer_entries(imagery),
            "card": card,
            "settings": settings,
        }

        if mode == "validation":
            gt_layer = self.cb_gt.currentLayer()
            if gt_layer is None:
                self.log("Choose a ground-truth polygon layer.")
                return
            # Evaluated area: the rectangle, or the processed tiles of a
            # polygon area
            region = (self._tiles_geometry(grid) if self.polygon is not None
                      else QgsGeometry.fromRect(self.area))
            params["gt_wkbs"] = self._ground_truth(gt_layer, region)
            params["gt_name"] = gt_layer.name()
            self.log(f"Ground truth: {len(params['gt_wkbs'])} polygon(s) "
                     f"in the area from '{gt_layer.name()}'.")

        stamp = time.strftime("%Y%m%d_%H%M%S")
        # Not saving: results go to a temporary folder (the result layers
        # still need their files), tile images are not kept
        base = (settings["output_dir"] if settings["save_output"] else
                os.path.join(tempfile.gettempdir(), "MayaMoundDetector"))
        params["run_dir"] = os.path.join(base, f"{stamp}_{mode}")
        os.makedirs(params["run_dir"], exist_ok=True)

        self.txt_log.clear()
        self.log(f"Run: {params['run_dir']}")
        self.progress.setValue(0)
        self.btn_run.setEnabled(False)
        self.btn_cancel.setEnabled(True)

        self.task = SegmentationTask(params, self._on_done)
        self.task.message.connect(self.log)
        self.task.progressChanged.connect(
            lambda value: self.progress.setValue(int(value))
        )
        QgsApplication.taskManager().addTask(self.task)

    def _ground_truth(self, layer, area_geometry):
        """GT polygons inside the evaluated area: EPSG:3857, valid, clipped
        (WKB)."""
        to_mercator = QgsCoordinateTransform(
            layer.crs(), WEB_MERCATOR, QgsProject.instance()
        )
        from_mercator = QgsCoordinateTransform(
            WEB_MERCATOR, layer.crs(), QgsProject.instance()
        )
        request = QgsFeatureRequest().setFilterRect(
            from_mercator.transformBoundingBox(self.area)
        )
        features = (layer.getSelectedFeatures(request)
                    if self.chk_gt_selected.isChecked()
                    else layer.getFeatures(request))

        result = []
        for feature in features:
            geometry = QgsGeometry(feature.geometry())
            if geometry.isEmpty():
                continue
            geometry.transform(to_mercator)
            geometry = geometry.makeValid().intersection(area_geometry)
            if geometry.isEmpty() or geometry.area() <= 0:
                continue
            # Keep polygon parts only (intersection can add lines/points)
            parts = [p for p in geometry.asGeometryCollection()
                     if p.type() == QgsWkbTypes.PolygonGeometry]
            if not parts:
                continue
            merged = QgsGeometry.collectGeometry(parts)
            result.append(bytes(merged.asWkb()))
        return result

    def _cancel(self):
        if self.task is not None:
            self.task.cancel()
            self.log("Cancelling...")

    def _on_done(self, success, task):
        self.task = None
        self.btn_run.setEnabled(True)
        self.btn_cancel.setEnabled(False)

        if not success:
            if task.error:
                self.log("ERROR:\n" + task.error)
                self.iface.messageBar().pushCritical(
                    "Maya Mound Detector", "Run failed - see the panel log."
                )
            else:
                self.log("Cancelled.")
            return

        result = task.result
        self.progress.setValue(100)
        self._add_result_layers(result)
        self.log(f"Done in {result['seconds']} s: {result['detections']} "
                 f"detection(s), results in {result['run_dir']}")
        if result.get("tiles_dir"):
            self.log(f"Separate tiles: {result['tiles_dir']}")
        if result.get("report"):
            self.log("")
            self.log(result["report"])

    def _add_result_layers(self, result):
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        name = os.path.basename(result["run_dir"])
        group = root.insertGroup(0, f"Mounds {name}")

        def add(layer, visible=True):
            if not layer.isValid():
                self.log(f"Could not load {layer.name()}")
                return
            layer.setCustomProperty(RESULT_PROPERTY, True)
            project.addMapLayer(layer, False)
            node = group.addLayer(layer)
            node.setItemVisibilityChecked(visible)

        gpkg = result["gpkg"]
        if result["mode"] == "validation":
            gt = QgsVectorLayer(f"{gpkg}|layername=ground_truth",
                                "Ground truth", "ogr")
            styles.style_ground_truth(gt)
            add(gt)
            detections = QgsVectorLayer(f"{gpkg}|layername=detections",
                                        "Detections", "ogr")
            styles.style_validation_detections(detections)
            add(detections)
        else:
            detections = QgsVectorLayer(f"{gpkg}|layername=detections",
                                        "Detections", "ogr")
            styles.style_detections(detections)
            add(detections)

        # Probability maps: one per input imagery layer (+ the combined one
        # with several layers). Added switched off so they don't cover the
        # basemap; tick them in the layer panel to show them.
        per_layer = result.get("layer_probabilities", [])
        if len(per_layer) > 1:
            combined = QgsRasterLayer(result["probability"],
                                      "Probability (combined)")
            styles.style_probability(combined)
            add(combined, visible=False)

            sub = group.addGroup("Probability per layer")
            sub.setExpanded(True)
            for name, path in per_layer:
                layer = QgsRasterLayer(path, f"Probability – {name}")
                if not layer.isValid():
                    self.log(f"Could not load {path}")
                    continue
                styles.style_probability(layer)
                project.addMapLayer(layer, False)
                sub.addLayer(layer).setItemVisibilityChecked(False)
        else:
            name = per_layer[0][0] if per_layer else ""
            probability = QgsRasterLayer(
                result["probability"],
                f"Probability – {name}" if name else "Probability"
            )
            styles.style_probability(probability)
            add(probability, visible=False)

        if detections.isValid():
            self.review.set_layer(detections)

    # ============================================================

    def closeEvent(self, event):
        self.rubber_band.reset(QgsWkbTypes.PolygonGeometry)
        super().closeEvent(event)

    def cleanup(self):
        self.review.cleanup()
        self.rubber_band.reset(QgsWkbTypes.PolygonGeometry)
        project = QgsProject.instance()
        for signal in (project.layersAdded, project.layersRemoved):
            try:
                signal.disconnect(self._fill_layers)
            except TypeError:
                pass
        if self.task is not None:
            self.task.cancel()


def _layer_entries(layers):
    """Clones of the imagery layers + names and file-safe unique slugs."""
    entries, used = [], set()
    for layer in layers:
        slug = re.sub(r"[^A-Za-z0-9]+", "_", layer.name()).strip("_")[:40] or "layer"
        base, n = slug, 2
        while slug in used:
            slug, n = f"{base}_{n}", n + 1
        used.add(slug)
        entries.append({"layer": layer.clone(), "name": layer.name(),
                        "slug": slug})
    return entries
