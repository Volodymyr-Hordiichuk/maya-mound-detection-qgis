# -*- coding: utf-8 -*-
"""
Panel of the Segment Pipeline plugin: settings, Run / Stop and the progress
bars. The work itself is pipeline.py (SegmentTask).
"""

import json
import os

from qgis.PyQt.QtCore import QTimer
from qgis.core import (QgsApplication, QgsMapLayerProxyModel, QgsMapLayerType,
                       QgsProject, QgsSettings)
from qgis.gui import (QgsCheckableComboBox, QgsCollapsibleGroupBox, QgsFileWidget,
                      QgsMapLayerComboBox)
from qgis.PyQt.QtWidgets import (QDockWidget, QDoubleSpinBox, QFormLayout, QHBoxLayout,
                                 QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea,
                                 QSpinBox, QVBoxLayout, QWidget)

from . import pipeline as P
from .segment_layer import SegmentLayer

KEY = "SegmentPipeline/settings"                 # all settings as one JSON string


def load_settings():
    saved = QgsSettings().value(KEY, "{}")
    try:
        saved = json.loads(saved)
    except ValueError:
        saved = {}
    # only known settings (a removed setting from an older version is ignored)
    return dict(P.DEFAULTS, **{k: v for k, v in saved.items() if k in P.DEFAULTS})


class PipelineDock(QDockWidget):

    def __init__(self, iface):
        super().__init__("Segment Pipeline")
        self.iface = iface
        self.task = None
        self.segment_layer = None                    # the "Segments" map layer
        self.aoi_layer = None                        # the layer whose selection we watch
        self.area_timer = QTimer(self)               # describe the area shortly after changes
        self.area_timer.setSingleShot(True)
        self.area_timer.setInterval(400)
        self.area_timer.timeout.connect(self._describe_area)
        self._build_ui(load_settings())
        project = QgsProject.instance()
        project.layersAdded.connect(self._fill_imagery)
        project.layersRemoved.connect(self._fill_imagery)
        self.cb_aoi.layerChanged.connect(self._aoi_changed)
        for signal in (self.sp_segment.valueChanged, self.sp_overlap.valueChanged,
                       self.fw_model.fileChanged):
            signal.connect(self.area_timer.start)
        self._aoi_changed(self.cb_aoi.currentLayer())

    # ------------------------------------------------------------ UI

    def _build_ui(self, s):
        root = QWidget()
        layout = QVBoxLayout(root)
        form = QFormLayout()

        self.cb_aoi = QgsMapLayerComboBox()
        self.cb_aoi.setFilters(QgsMapLayerProxyModel.PolygonLayer)
        found = QgsProject.instance().mapLayersByName(s["aoi_layer"])
        if found:
            self.cb_aoi.setLayer(found[0])
        form.addRow("AOI polygon layer", self.cb_aoi)
        self.lb_area = QLabel()
        self.lb_area.setWordWrap(True)
        form.addRow("", self.lb_area)

        self.cb_imagery = QgsCheckableComboBox()
        self.cb_imagery.setDefaultText("Choose imagery layers")
        self.checked_imagery = list(s["imagery_layers"])
        self._fill_imagery()
        self.cb_imagery.checkedItemsChanged.connect(
            lambda items: setattr(self, "checked_imagery", list(items)))
        form.addRow("Imagery layers", self.cb_imagery)

        self.fw_out = QgsFileWidget()
        self.fw_out.setStorageMode(QgsFileWidget.GetDirectory)
        self.fw_out.setFilePath(s["out_dir"])
        form.addRow("Output folder", self.fw_out)

        self.sp_segment = self._double(s["segment_km2"], 0.01, 10000, " km²", 2)
        form.addRow("Segment size", self.sp_segment)

        self.sp_threshold = self._double(s["threshold"] or 0.0, 0.0, 1.0, "", 3, 0.01)
        self.sp_threshold.setSpecialValueText("model default")   # 0 = the card's threshold
        form.addRow("Threshold", self.sp_threshold)


        self.fw_model = QgsFileWidget()
        self.fw_model.setStorageMode(QgsFileWidget.GetDirectory)
        self.fw_model.setFilePath(s["model_dir"])
        form.addRow("Model folder", self.fw_model)

        self.fw_python = QgsFileWidget()
        self.fw_python.setStorageMode(QgsFileWidget.GetFile)
        self.fw_python.setFilePath(s["python"])
        form.addRow("Python with PyTorch", self.fw_python)

        self.le_devices = QLineEdit(", ".join(s["devices"]))
        self.le_devices.setToolTip("One model process per entry, e.g. auto | cuda:0, cuda:1 | "
                                   "cuda:0, cuda:0 (2 on one big GPU) | cpu, cpu, cpu, cpu")
        form.addRow("Model processes", self.le_devices)
        layout.addLayout(form)

        advanced = QgsCollapsibleGroupBox("Advanced")
        advanced.setCollapsed(True)
        more = QFormLayout(advanced)
        self.sp_on_disk = self._int(s["max_segments_on_disk"], 1, 64)
        more.addRow("Segments on disk (max)", self.sp_on_disk)
        self.sp_halo = self._double(s["halo_m"], 0, 1000, " m", 0)
        more.addRow("Segment halo", self.sp_halo)
        self.sp_overlap = self._double(s["overlap"], 0, 0.75, "", 2, 0.05)
        more.addRow("Tile overlap", self.sp_overlap)
        self.sp_render = self._int(s["render_jobs"], 1, 64)
        self.sp_render.setToolTip("Tiles rendered at the same time - helps only with a fast "
                                  "internet connection")
        more.addRow("Render jobs", self.sp_render)
        self.sp_batch = self._int(s["batch"], 1, 256)
        more.addRow("Batch (tiles per pass)", self.sp_batch)
        layout.addWidget(advanced)

        buttons = QHBoxLayout()
        self.bt_run = QPushButton("▶  Run / continue")
        self.bt_run.clicked.connect(self.run)
        self.bt_stop = QPushButton("Stop")
        self.bt_stop.clicked.connect(self.stop)
        self.bt_stop.setEnabled(False)
        buttons.addWidget(self.bt_run)
        buttons.addWidget(self.bt_stop)
        layout.addLayout(buttons)
        self.bt_show = QPushButton("Show segments on the map")
        self.bt_show.setToolTip("The run in the output folder (with its statuses), or the "
                                "planned split if there is no run there yet")
        self.bt_show.clicked.connect(self.show_segments)
        layout.addWidget(self.bt_show)
        hint = QLabel("The same output folder continues a stopped run. Log: pipeline.log "
                      "in the output folder.")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.progress = P.ProgressView(s["max_segments_on_disk"])
        layout.addWidget(self.progress)
        layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(root)
        self.setWidget(scroll)

    @staticmethod
    def _double(value, low, high, suffix, decimals, step=1.0):
        spin = QDoubleSpinBox()
        spin.setRange(low, high)
        spin.setDecimals(decimals)
        spin.setSingleStep(step)
        spin.setSuffix(suffix)
        spin.setValue(float(value))
        return spin

    @staticmethod
    def _int(value, low, high):
        spin = QSpinBox()
        spin.setRange(low, high)
        spin.setValue(int(value))
        return spin

    def _fill_imagery(self, *args):
        names = sorted({layer.name() for layer in QgsProject.instance().mapLayers().values()
                        if layer.type() == QgsMapLayerType.RasterLayer})
        checked = [n for n in self.checked_imagery if n in names] or self.checked_imagery
        self.cb_imagery.blockSignals(True)
        self.cb_imagery.clear()
        self.cb_imagery.addItems(names)
        self.cb_imagery.setCheckedItems([n for n in checked if n in names])
        self.cb_imagery.blockSignals(False)

    def _aoi_changed(self, layer):
        """Watch the selection of the chosen AOI layer (selected polygons = the AOI)."""
        if self.aoi_layer is not None:
            try:
                self.aoi_layer.selectionChanged.disconnect(self.area_timer.start)
            except (TypeError, RuntimeError):
                pass
        self.aoi_layer = layer
        if layer is not None:
            layer.selectionChanged.connect(self.area_timer.start)
        self.area_timer.start()

    def _describe_area(self):
        layer = self.cb_aoi.currentLayer()
        if layer is None:
            self.lb_area.setText("Choose the AOI polygon layer.")
            return
        self.lb_area.setText("computing...")
        self.lb_area.repaint()
        try:
            self.lb_area.setText(P.describe_area(layer, self.fw_model.filePath(),
                                                 self.sp_overlap.value(),
                                                 self.sp_segment.value()))
        except Exception as error:                   # e.g. no model card in the folder
            self.lb_area.setText(f"Cannot describe the area: {error}")

    def settings(self):
        aoi = self.cb_aoi.currentLayer()
        return dict(
            P.DEFAULTS,
            aoi_layer=aoi.name() if aoi else "",
            imagery_layers=self.cb_imagery.checkedItems(),
            out_dir=self.fw_out.filePath(),
            segment_km2=self.sp_segment.value(),
            threshold=self.sp_threshold.value() or None,
            model_dir=self.fw_model.filePath(),
            python=self.fw_python.filePath(),
            devices=[d.strip() for d in self.le_devices.text().split(",") if d.strip()] or ["auto"],
            max_segments_on_disk=self.sp_on_disk.value(),
            halo_m=self.sp_halo.value(),
            overlap=self.sp_overlap.value(),
            render_jobs=self.sp_render.value(),
            batch=self.sp_batch.value(),
        )

    # ------------------------------------------------------------ run / stop

    def run(self):
        s = self.settings()
        QgsSettings().setValue(KEY, json.dumps(s))
        if not s["aoi_layer"] or not s["imagery_layers"] or not s["out_dir"]:
            QMessageBox.warning(self, "Segment Pipeline",
                                "Choose the AOI layer, imagery layer(s) and an output folder.")
            return
        try:
            task = P.prepare(s)                      # checks layers, model, settings changes
        except Exception as error:
            QMessageBox.warning(self, "Segment Pipeline", str(error))
            return
        self.progress.set_rows(s["max_segments_on_disk"])
        task.progress_info.connect(self.progress.show_status)   # queued: task runs in a thread
        self._segment_layer(task.rows, "Segments (running)")
        task.segments_changed.connect(self.segment_layer.update)
        task.taskCompleted.connect(self._ended)
        task.taskTerminated.connect(self._ended)
        self.task = task
        self.bt_run.setEnabled(False)
        self.bt_stop.setEnabled(True)
        QgsApplication.taskManager().addTask(task)

    def show_segments(self):
        s = self.settings()
        if not s["out_dir"] or (not s["aoi_layer"] and not self._run_exists(s)):
            QMessageBox.warning(self, "Segment Pipeline", "Choose the AOI layer or an output "
                                "folder with a run.")
            return
        try:
            rows, what = P.segment_rows(s)
        except Exception as error:
            QMessageBox.warning(self, "Segment Pipeline", str(error))
            return
        self._segment_layer(rows, f"Segments ({what})")
        self.iface.setActiveLayer(self.segment_layer.layer)
        self.iface.zoomToActiveLayer()

    @staticmethod
    def _run_exists(s):
        return os.path.exists(os.path.join(s["out_dir"], "segments.csv"))

    def _segment_layer(self, rows, title):
        """Replace the "Segments" layer of this panel by a new one."""
        if self.segment_layer is not None:
            self.segment_layer.remove()
        self.segment_layer = SegmentLayer(rows, title)

    def stop(self):
        if self.task is not None:
            self.bt_stop.setEnabled(False)
            self.task.cancel()                       # the run ends after the current tile

    def _ended(self):
        self.task = None                             # QGIS deletes the finished task
        self.bt_run.setEnabled(True)
        self.bt_stop.setEnabled(False)

    def cleanup(self):
        self.stop()
        self._aoi_changed(None)
        self.area_timer.stop()
        project = QgsProject.instance()
        project.layersAdded.disconnect(self._fill_imagery)
        project.layersRemoved.disconnect(self._fill_imagery)
