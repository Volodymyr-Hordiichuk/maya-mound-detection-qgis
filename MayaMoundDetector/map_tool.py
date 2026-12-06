# -*- coding: utf-8 -*-
# Map tools: rectangle selection, polygon drawing, review clicks

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.gui import QgsMapTool, QgsMapToolIdentifyFeature, QgsRubberBand
from qgis.core import (
    QgsFeature, QgsGeometry, QgsPointXY, QgsRectangle, QgsWkbTypes,
)


def rectangle_geometry(rect):
    ring = [
        QgsPointXY(rect.xMinimum(), rect.yMinimum()),
        QgsPointXY(rect.xMaximum(), rect.yMinimum()),
        QgsPointXY(rect.xMaximum(), rect.yMaximum()),
        QgsPointXY(rect.xMinimum(), rect.yMaximum()),
        QgsPointXY(rect.xMinimum(), rect.yMinimum()),
    ]
    return QgsGeometry.fromPolygonXY([ring])


class RectangleSelectTool(QgsMapTool):
    def __init__(self, canvas, callback):
        super().__init__(canvas)
        self.canvas = canvas
        self.callback = callback
        self.start_point = None

        self.rubber_band = QgsRubberBand(
            canvas, QgsWkbTypes.PolygonGeometry
        )
        self.rubber_band.setColor(QColor(255, 80, 30, 220))
        self.rubber_band.setFillColor(QColor(255, 80, 30, 40))
        self.rubber_band.setWidth(2)

    def canvasPressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return

        self.start_point = self.toMapCoordinates(event.pos())
        self._draw(self.start_point, self.start_point)

    def canvasMoveEvent(self, event):
        if self.start_point is not None:
            current = self.toMapCoordinates(event.pos())
            self._draw(self.start_point, current)

    def canvasReleaseEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        if self.start_point is None:
            return

        end_point = self.toMapCoordinates(event.pos())
        rect = QgsRectangle(self.start_point, end_point)

        self.start_point = None
        self.rubber_band.reset(QgsWkbTypes.PolygonGeometry)
        self.canvas.unsetMapTool(self)

        if rect.width() > 0 and rect.height() > 0:
            self.callback(rect)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.start_point = None
            self.rubber_band.reset(QgsWkbTypes.PolygonGeometry)
            self.canvas.unsetMapTool(self)

    def deactivate(self):
        self.start_point = None
        self.rubber_band.reset(QgsWkbTypes.PolygonGeometry)
        super().deactivate()

    def _draw(self, p1, p2):
        self.rubber_band.setToGeometry(
            rectangle_geometry(QgsRectangle(p1, p2)), None
        )


class ReviewTool(QgsMapToolIdentifyFeature):
    """Click a detection to select it for review. Keys while the map has
    focus: 1 mound, 2 not a mound, 3 unsure, 0 clear, N next, P previous."""

    KEYS = {
        Qt.Key_1: "true", Qt.Key_2: "false", Qt.Key_3: "unknown",
        Qt.Key_0: "clear", Qt.Key_N: "next", Qt.Key_P: "previous",
    }

    def __init__(self, canvas, layer, on_pick, on_key):
        super().__init__(canvas, layer)
        self.on_key = on_key
        self.featureIdentified[QgsFeature].connect(on_pick)

    def keyPressEvent(self, event):
        action = self.KEYS.get(event.key())
        if action is None:
            super().keyPressEvent(event)
            return
        event.accept()
        self.on_key(action)


class PolygonDrawTool(QgsMapTool):
    """Draw a polygon: left click adds a corner, right click (or double
    click) finishes, Backspace removes the last corner, Esc cancels.
    The callback gets a QgsGeometry polygon in the canvas CRS."""

    def __init__(self, canvas, callback):
        super().__init__(canvas)
        self.canvas = canvas
        self.callback = callback
        self.points = []
        self.rubber_band = QgsRubberBand(canvas, QgsWkbTypes.PolygonGeometry)
        self.rubber_band.setColor(QColor(255, 80, 30, 220))
        self.rubber_band.setFillColor(QColor(255, 80, 30, 40))
        self.rubber_band.setWidth(2)

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.points.append(self.toMapCoordinates(event.pos()))
            self._draw()
        elif event.button() == Qt.RightButton:
            self._finish()

    def canvasDoubleClickEvent(self, event):
        self._finish()

    def canvasMoveEvent(self, event):
        if self.points:
            self._draw(self.toMapCoordinates(event.pos()))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self._reset()
            self.canvas.unsetMapTool(self)
        elif event.key() == Qt.Key_Backspace and self.points:
            self.points.pop()
            self._draw()
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._finish()

    def deactivate(self):
        self._reset()
        super().deactivate()

    def _draw(self, moving=None):
        points = self.points + ([moving] if moving is not None else [])
        if len(points) >= 3:
            self.rubber_band.setToGeometry(
                QgsGeometry.fromPolygonXY([points + [points[0]]]), None
            )
        elif points:
            self.rubber_band.setToGeometry(
                QgsGeometry.fromPolylineXY(points), None
            )

    def _finish(self):
        points = list(self.points)
        self._reset()
        self.canvas.unsetMapTool(self)
        if len(points) >= 3:
            polygon = QgsGeometry.fromPolygonXY([points + [points[0]]])
            if polygon.area() > 0:
                self.callback(polygon.makeValid())

    def _reset(self):
        self.points = []
        self.rubber_band.reset(QgsWkbTypes.PolygonGeometry)

