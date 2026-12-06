# -*- coding: utf-8 -*-
"""
Map layer "Segments": every segment of a run as a rectangle, coloured by its
status, updated live during a run. Built from segments.csv (or from the
planned split before a run) and kept in memory only - segments.csv stays the
record, so the layer can be rebuilt at any time.
"""

from qgis.core import (QgsCategorizedSymbolRenderer, QgsFeature, QgsFillSymbol, QgsGeometry,
                       QgsPalLayerSettings, QgsProject, QgsRectangle, QgsRendererCategory,
                       QgsTextFormat, QgsVectorLayer, QgsVectorLayerSimpleLabeling)
from qgis.PyQt.QtGui import QColor

# status: (fill RGBA, outline RGB, fill style)
STYLE = {
    "pending":   ("0,0,0,0",         "130,130,130", "solid"),
    "rendering": ("60,120,255,90",   "30,80,220",   "solid"),
    "model":     ("255,150,30,100",  "220,110,0",   "solid"),
    "stitching": ("170,70,210,100",  "120,30,160",  "solid"),
    "rendered":  ("255,220,0,80",    "200,170,0",   "solid"),
    "done":      ("60,190,80,70",    "40,140,60",   "solid"),
    "empty":     ("150,150,150,140", "150,150,150", "b_diagonal"),
    "failed":    ("230,40,40,110",   "200,0,0",     "solid"),
}


def label(row):
    """Map label of a segment from its segments.csv row."""
    status = row["status"]
    if status == "done":
        count = int(row["mounds"] or 0)
        return f"{row['id']} · {count} mound{'' if count == 1 else 's'}"
    if status == "failed":
        return f"{row['id']} · failed"
    return "" if status == "empty" else str(row["id"])


class SegmentLayer:

    def __init__(self, rows, title):
        self.layer = QgsVectorLayer(
            "Polygon?crs=EPSG:3857&field=id:integer&field=status:string(20)"
            "&field=tiles:integer&field=blank:integer&field=mounds:integer"
            "&field=label:string(80)", title, "memory")
        fields = self.layer.fields()
        self.index = {name: fields.indexOf(name) for name in ("status", "mounds", "label")}
        features = []
        for row in rows:
            feature = QgsFeature(fields)
            feature.setGeometry(QgsGeometry.fromRect(QgsRectangle(
                float(row["xmin"]), float(row["ymin"]), float(row["xmax"]), float(row["ymax"]))))
            feature.setAttributes([int(row["id"]), row["status"], number(row["tiles"]),
                                   number(row["blank"]), number(row["mounds"]), label(row)])
            features.append(feature)
        _, added = self.layer.dataProvider().addFeatures(features)
        self.fid = {f["id"]: f.id() for f in added}           # segment id -> feature id
        self.layer.updateExtents()
        self._style()
        QgsProject.instance().addMapLayer(self.layer)
        self.layer_id = self.layer.id()

    def _style(self):
        categories = []
        for status, (fill, outline, style) in STYLE.items():
            symbol = QgsFillSymbol.createSimple({"color": fill, "outline_color": outline,
                                                 "outline_width": "0.4", "style": style})
            categories.append(QgsRendererCategory(status, symbol, status))
        self.layer.setRenderer(QgsCategorizedSymbolRenderer("status", categories))

        labels = QgsPalLayerSettings()
        labels.fieldName = "label"
        text = QgsTextFormat()
        text.setSize(9)
        text.setColor(QColor(20, 20, 20))
        buffer = text.buffer()
        buffer.setEnabled(True)
        buffer.setColor(QColor(255, 255, 255))
        text.setBuffer(buffer)
        labels.setFormat(text)
        labels.scaleVisibility = True                 # thousands of segments: labels only
        labels.minimumScale = 2000000                 # when zoomed in beyond 1:2 000 000
        self.layer.setLabeling(QgsVectorLayerSimpleLabeling(labels))
        self.layer.setLabelsEnabled(True)

    def update(self, changes):
        """changes: {segment id: (status, mounds, label)} - from the running task."""
        if QgsProject.instance().mapLayer(self.layer_id) is None:
            return                                    # the user removed the layer
        values = {}
        for segment, (status, mounds, text) in changes.items():
            if segment in self.fid:
                values[self.fid[segment]] = {self.index["status"]: status,
                                             self.index["mounds"]: number(mounds),
                                             self.index["label"]: text}
        if values:
            self.layer.dataProvider().changeAttributeValues(values)
            self.layer.triggerRepaint()

    def remove(self):
        if QgsProject.instance().mapLayer(self.layer_id) is not None:
            QgsProject.instance().removeMapLayer(self.layer_id)


def number(value):
    return int(value) if str(value).strip() not in ("", "None") else None
