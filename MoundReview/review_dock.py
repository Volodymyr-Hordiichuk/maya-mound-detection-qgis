# -*- coding: utf-8 -*-
"""
Mound Review panel: mark polygons as mound / not a mound / unsure.

The label is stored in the reviewed layer itself: field "review"
("true" / "false" / "unknown", empty = not reviewed) and "reviewed_at".
The same fields are used by the Maya Mound Detector plugin, so both can
work on the same detections.
"""

import os
import tempfile
import time

from qgis.core import (
    NULL,
    QgsFeatureRequest,
    QgsField,
    QgsFillSymbol,
    QgsMapLayerProxyModel,
    QgsRuleBasedRenderer,
)
from qgis.gui import QgsMapLayerComboBox
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDockWidget,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .map_tool import ReviewTool

REVIEW_FIELD = "review"
TIME_FIELD = "reviewed_at"
LABELS = {"true": "Mound", "false": "Not a mound", "unknown": "Unsure"}
MIN_SCALE = 2000          # zoom at least to 1:2000 when showing a polygon


def _text(value):
    """Attribute value as str, or None for NULL / empty."""
    if value is None or value == NULL or str(value) in ("", "NULL"):
        return None
    return str(value)


def _fill(fill, outline, width, style="solid"):
    return QgsFillSymbol.createSimple({
        "color": fill, "outline_color": outline,
        "outline_width": str(width), "outline_width_unit": "MM",
        "outline_style": style,
    })


def style_review(layer):
    """Green mound, red not a mound, orange unsure, dashed yellow open."""
    root = QgsRuleBasedRenderer.Rule(None)
    for value, fill, outline in (
        ("true", "0,200,0,80", "0,160,0,255"),
        ("false", "230,0,0,80", "210,0,0,255"),
        ("unknown", "255,150,0,80", "235,120,0,255"),
    ):
        root.appendChild(QgsRuleBasedRenderer.Rule(
            _fill(fill, outline, 0.7), 0, 0,
            f"\"{REVIEW_FIELD}\" = '{value}'", LABELS[value]
        ))
    root.appendChild(QgsRuleBasedRenderer.Rule(
        _fill("255,215,0,30", "255,215,0,255", 0.6, "dash"), 0, 0,
        f"\"{REVIEW_FIELD}\" IS NULL OR \"{REVIEW_FIELD}\" = ''",
        "Not reviewed"
    ))
    layer.setRenderer(QgsRuleBasedRenderer(root))
    layer.triggerRepaint()


class ReviewDock(QDockWidget):

    def __init__(self, iface):
        super().__init__("Mound Review")
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.tool = None
        self.current = None          # feature id under review
        self._build_ui()
        self._layer_changed(self.cb_layer.currentLayer())

    # ============================================================
    # UI
    # ============================================================

    def _build_ui(self):
        root = QWidget()
        layout = QVBoxLayout(root)

        row = QHBoxLayout()
        row.addWidget(QLabel("Layer"))
        self.cb_layer = QgsMapLayerComboBox()
        self.cb_layer.setFilters(QgsMapLayerProxyModel.PolygonLayer)
        self.cb_layer.layerChanged.connect(self._layer_changed)
        row.addWidget(self.cb_layer, 1)
        layout.addLayout(row)

        self.btn_pick = QPushButton("Pick on map")
        self.btn_pick.setCheckable(True)
        self.btn_pick.setToolTip("Click a polygon on the map. Keys: 1 mound, "
                                 "2 not a mound, 3 unsure, 0 clear, "
                                 "N next, P previous")
        self.btn_pick.toggled.connect(self._toggle_tool)
        layout.addWidget(self.btn_pick)

        grid = QGridLayout()
        for index, (text, value) in enumerate((
            ("✓ Mound (1)", "true"), ("✗ Not a mound (2)", "false"),
            ("? Unsure (3)", "unknown"), ("Clear (0)", "clear"),
        )):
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
        self.lbl_message = QLabel()
        self.lbl_message.setWordWrap(True)
        layout.addWidget(self.lbl_message)

        layout.addStretch(1)
        self.setWidget(root)

    def message(self, text):
        self.lbl_message.setText(text)

    # ============================================================
    # LAYER
    # ============================================================

    def layer(self):
        return self.cb_layer.currentLayer()

    def _layer_changed(self, layer):
        self.current = None
        self.message("")
        if self.tool is not None:
            self.btn_pick.setChecked(False)
        if layer is None:
            self.lbl_current.setText("")
            self.lbl_stats.setText("")
            return
        if not self._ensure_fields(layer):
            return
        style_review(layer)
        if os.path.abspath(layer.source().split("|")[0]).startswith(
                os.path.abspath(tempfile.gettempdir())):
            self.message("Note: this layer is in a temporary folder, so its "
                         "reviews are lost when the folder is cleaned.")
        self._describe_current()
        self._update_stats()

    def _ensure_fields(self, layer):
        names = layer.fields().names()
        missing = [QgsField(name, QVariant.String)
                   for name in (REVIEW_FIELD, TIME_FIELD) if name not in names]
        if not missing:
            return True
        if layer.isEditable():
            ok = all(layer.addAttribute(field) for field in missing)
        else:
            ok = layer.dataProvider().addAttributes(missing)
            layer.updateFields()
        if not ok:
            self.message("Could not add the review fields to this layer "
                         "(read-only format?).")
        return ok

    # ============================================================
    # PICK / NAVIGATE
    # ============================================================

    def _toggle_tool(self, on):
        layer = self.layer()
        if on and layer is not None:
            self.tool = ReviewTool(self.canvas, layer, self._picked, self._key)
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
        # Stable order: by an "id" field if the layer has one, else by fid
        if "id" in layer.fields().names():
            request = QgsFeatureRequest().setSubsetOfAttributes(
                ["id"], layer.fields()
            ).setFlags(QgsFeatureRequest.NoGeometry)
            return [f.id() for f in sorted(
                layer.getFeatures(request),
                key=lambda f: f["id"] if _text(f["id"]) is not None else 0
            )]
        request = QgsFeatureRequest().setNoAttributes() \
            .setFlags(QgsFeatureRequest.NoGeometry)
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
        self.message("All polygons are reviewed.")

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
            self.message("Pick a polygon first (Pick on map, or Next).")
            return
        if not self._ensure_fields(layer):
            return
        fields = layer.fields()
        review_index = fields.indexOf(REVIEW_FIELD)
        time_index = fields.indexOf(TIME_FIELD)
        review = None if value == "clear" else value
        stamp = None if value == "clear" else time.strftime("%Y-%m-%d %H:%M:%S")

        if layer.isEditable():
            # Layer in edit mode: write into the edit session (saved with it)
            ok = (layer.changeAttributeValue(self.current, review_index, review)
                  and layer.changeAttributeValue(self.current, time_index, stamp))
        else:
            # Otherwise straight to the file, nothing has to be saved
            ok = layer.dataProvider().changeAttributeValues(
                {self.current: {review_index: review, time_index: stamp}}
            )
        if not ok:
            self.message("Could not save the label (read-only layer?).")
            return

        self.message("")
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
            get("id", "#{}") or f"feature {self.current}",
            get("area_m2", "{:.0f} m²"),
            get("max_prob", "max prob {:.2f}"),
            get("layers", "seen in: {}"),
        ) if p]
        parts.append(LABELS.get(get(REVIEW_FIELD), "not reviewed"))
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

    def closeEvent(self, event):
        self.cleanup()
        super().closeEvent(event)

    def cleanup(self):
        if self.tool is not None and self.canvas.mapTool() is self.tool:
            self.canvas.unsetMapTool(self.tool)
        self.tool = None
