# -*- coding: utf-8 -*-

from qgis.core import QgsFeature
from qgis.gui import QgsMapToolIdentifyFeature
from qgis.PyQt.QtCore import Qt


class ReviewTool(QgsMapToolIdentifyFeature):
    """Click a polygon to select it for review. Keys while the map has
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
