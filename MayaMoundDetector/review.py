# -*- coding: utf-8 -*-
"""
Review of detections: the user clicks a polygon (or jumps to the next one)
and marks it as mound / not a mound / unsure. The label is written straight
into the detections layer (field "review" + "reviewed_at"), so it is saved
with the run's results.gpkg.
"""

import os
import tempfile
import time

from qgis.core import (
    NULL,
    QgsFeatureRequest,
    QgsField,
    QgsMapLayerProxyModel,
)
from qgis.gui import QgsCollapsibleGroupBox, QgsMapLayerComboBox
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from .core import styles
from .map_tool import ReviewTool

REVIEW_FIELD = "review"
TIME_FIELD = "reviewed_at"
MIN_SCALE = 2000          # zoom at least to 1:2000 when showing a detection


def _text(value):
    """Attribute value as str, or None for NULL / empty."""
    if value is None or value == NULL or str(value) in ("", "NULL"):
        return None
    return str(value)


class ReviewBox(QgsCollapsibleGroupBox):

    def __init__(self, iface, log):
        super().__init__("Review detections")
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.log = log
        self.tool = None
        self.current = None          # feature id under review
        self._build_ui()

    # ============================================================
    # UI
    # ============================================================

    def _build_ui(self):
        layout = QVBoxLayout(self)

        row = QHBoxLayout()
        row.addWidget(QLabel("Layer"))
        self.cb_layer = QgsMapLayerComboBox()
        self.cb_layer.setFilters(QgsMapLayerProxyModel.PolygonLayer)
        self.cb_layer.layerChanged.connect(self._layer_changed)
        row.addWidget(self.cb_layer, 1)
        layout.addLayout(row)

        self.btn_pick = QPushButton("Pick on map")
        self.btn_pick.setCheckable(True)
        self.btn_pick.setToolTip("Click a detection on the map. Keys: 1 mound, "
                                 "2 not a mound, 3 unsure, 0 clear, N next, P previous")
        self.btn_pick.toggled.connect(self._toggle_tool)
        layout.addWidget(self.btn_pick)

        grid = QGridLayout()
        buttons = (
            ("✓ Mound (1)", "true"), ("✗ Not a mound (2)", "false"),
            ("? Unsure (3)", "unknown"), ("Clear (0)", "clear"),
        )
        for index, (text, value) in enumerate(buttons):
            button = QPushButton(text)
            button.clicked.connect(lambda _, v=value: self.mark(v))
            grid.addWidget(button, index // 2, index % 2)
        layout.addLayout(grid)

        nav = QHBoxLayout()
        self.btn_prev = QPushButton("◀ Previous (P)")
        self.btn_prev.clicked.connect(lambda: self.step(-1))
        self.btn_next = QPushButton("Next unreviewed (N) ▶")
        self.btn_next.clicked.connect(self.next_unreviewed)
        nav.addWidget(self.btn_prev)
        nav.addWidget(self.btn_next)
        layout.addLayout(nav)

        self.chk_auto = QCheckBox("Go to the next unreviewed after marking")
        self.chk_auto.setChecked(True)
        layout.addWidget(self.chk_auto)

        self.lbl_current = QLabel()
        self.lbl_current.setWordWrap(True)
        layout.addWidget(self.lbl_current)
        self.lbl_stats = QLabel()
        self.lbl_stats.setWordWrap(True)
        layout.addWidget(self.lbl_stats)

    # ============================================================
    # LAYER
    # ============================================================

    def set_layer(self, layer):
        """Called after a run: review its detections."""
        self.cb_layer.setLayer(layer)
        self.setCollapsed(False)

    def layer(self):
        return self.cb_layer.currentLayer()

    def _layer_changed(self, layer):
        self.current = None
        if self.tool is not None:
            self.btn_pick.setChecked(False)
        if layer is None:
            self.lbl_current.setText("")
            self.lbl_stats.setText("")
            return
        self._ensure_fields(layer)
        # Validation layers keep their TP/FP colours until reviewing starts
        if "status" not in layer.fields().names():
            styles.style_review(layer)
        if os.path.abspath(layer.source()).startswith(
                os.path.abspath(tempfile.gettempdir())):
            self.log("Note: this run is in a temporary folder, so its reviews "
                     "are lost when the folder is cleaned. Use a checked "
                     "Output folder for runs you want to review.")
        self._update_stats()

    @staticmethod
    def _ensure_fields(layer):
        names = layer.fields().names()
        missing = [QgsField(name, QVariant.String)
                   for name in (REVIEW_FIELD, TIME_FIELD) if name not in names]
        if missing:
            layer.dataProvider().addAttributes(missing)
            layer.updateFields()

    # ============================================================
    # PICK / NAVIGATE
    # ============================================================

    def _toggle_tool(self, on):
        layer = self.layer()
        if on and layer is not None:
            styles.style_review(layer)
            self.tool = ReviewTool(self.canvas, layer, self._picked,
                                   self._key)
            self.canvas.setMapTool(self.tool)
            self.canvas.setFocus()
        else:
            if self.tool is not None and self.canvas.mapTool() is self.tool:
                self.canvas.unsetMapTool(self.tool)
            self.tool = None
            if on:
                self.btn_pick.setChecked(False)

    def _picked(self, feature):
        self.show(feature.id(), zoom=False)

    def _key(self, action):
        if action == "next":
            self.next_unreviewed()
        elif action == "previous":
            self.step(-1)
        else:
            self.mark(action)

    def _ordered_ids(self, layer):
        # Detections in a stable order: by object id if present
        request = QgsFeatureRequest().setNoAttributes() \
            .setFlags(QgsFeatureRequest.NoGeometry)
        if "id" in layer.fields().names():
            request = QgsFeatureRequest().setSubsetOfAttributes(["id"], layer.fields()) \
                .setFlags(QgsFeatureRequest.NoGeometry)
            return [f.id() for f in sorted(layer.getFeatures(request),
                                           key=lambda f: f["id"] or 0)]
        return sorted(f.id() for f in layer.getFeatures(request))

    def show(self, fid, zoom=True):
        layer = self.layer()
        if layer is None:
            return
        self.current = fid
        layer.selectByIds([fid])
        if zoom:
            self.canvas.zoomToFeatureIds(layer, [fid])
            if self.canvas.scale() < MIN_SCALE:
                self.canvas.zoomScale(MIN_SCALE)
            self.canvas.refresh()
        self._describe_current()

    def next_unreviewed(self):
        layer = self.layer()
        if layer is None:
            return
        ids = self._ordered_ids(layer)
        if not ids:
            return
        start = ids.index(self.current) + 1 if self.current in ids else 0
        index = layer.fields().indexOf(REVIEW_FIELD)
        for fid in ids[start:] + ids[:start]:
            if _text(layer.getFeature(fid).attribute(index)) is None:
                self.show(fid)
                return
        self.log("All detections are reviewed.")
        self._update_stats()

    def step(self, direction):
        layer = self.layer()
        if layer is None:
            return
        ids = self._ordered_ids(layer)
        if not ids:
            return
        if self.current not in ids:
            self.show(ids[0])
            return
        self.show(ids[(ids.index(self.current) + direction) % len(ids)])

    # ============================================================
    # MARK
    # ============================================================

    def mark(self, value):
        layer = self.layer()
        if layer is None or self.current is None:
            self.log("Pick a detection first (Pick on map, or Next).")
            return
        self._ensure_fields(layer)
        fields = layer.fields()
        changes = {
            fields.indexOf(REVIEW_FIELD): None if value == "clear" else value,
            fields.indexOf(TIME_FIELD): (None if value == "clear" else
                                         time.strftime("%Y-%m-%d %H:%M:%S")),
        }
        # Written straight to the file (no edit session needed)
        if not layer.dataProvider().changeAttributeValues({self.current: changes}):
            self.log("Could not save the review (is the layer read-only "
                     "or in edit mode?).")
            return
        layer.triggerRepaint()
        self._update_stats()
        if value != "clear" and self.chk_auto.isChecked():
            self.next_unreviewed()
        else:
            self._describe_current()

    # ============================================================
    # TEXT
    # ============================================================

    def _describe_current(self):
        layer = self.layer()
        if layer is None or self.current is None:
            self.lbl_current.setText("")
            return
        feature = layer.getFeature(self.current)
        names = feature.fields().names()

        def get(name, fmt="{}"):
            if name not in names or _text(feature[name]) is None:
                return None
            return fmt.format(feature[name])

        parts = [p for p in (
            get("id", "#{}"),
            get("area_m2", "{:.0f} m²"),
            get("max_prob", "max prob {:.2f}"),
            get("layers", "seen in: {}"),
        ) if p]
        review = get(REVIEW_FIELD)
        parts.append(styles.REVIEW_LABELS.get(review, "not reviewed"))
        self.lbl_current.setText("Current: " + " · ".join(parts))

    def _update_stats(self):
        layer = self.layer()
        if layer is None or REVIEW_FIELD not in layer.fields().names():
            self.lbl_stats.setText("")
            return
        counts = {"true": 0, "false": 0, "unknown": 0}
        total = 0
        request = QgsFeatureRequest().setSubsetOfAttributes(
            [REVIEW_FIELD], layer.fields()
        ).setFlags(QgsFeatureRequest.NoGeometry)
        for feature in layer.getFeatures(request):
            total += 1
            value = _text(feature[REVIEW_FIELD])
            if value in counts:
                counts[value] += 1
        reviewed = sum(counts.values())
        text = (f"Reviewed {reviewed}/{total}: ✓ {counts['true']}  "
                f"✗ {counts['false']}  ? {counts['unknown']}")
        decided = counts["true"] + counts["false"]
        if decided:
            text += f" · precision {counts['true'] / decided:.2f}"
        self.lbl_stats.setText(text)

    # ============================================================

    def cleanup(self):
        if self.tool is not None and self.canvas.mapTool() is self.tool:
            self.canvas.unsetMapTool(self.tool)
        self.tool = None
