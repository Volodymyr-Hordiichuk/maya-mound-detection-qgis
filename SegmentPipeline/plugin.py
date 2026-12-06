# -*- coding: utf-8 -*-

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QAction


class SegmentPipelinePlugin:

    MENU = "&Segment Pipeline"

    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dock = None

    def initGui(self):
        self.action = QAction("Segment Pipeline", self.iface.mainWindow())
        self.action.setCheckable(True)
        self.action.triggered.connect(self.toggle_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToRasterMenu(self.MENU, self.action)

    def unload(self):
        if self.dock is not None:
            self.dock.cleanup()                      # stops a running pipeline
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        self.iface.removePluginRasterMenu(self.MENU, self.action)
        self.iface.removeToolBarIcon(self.action)

    def toggle_dock(self, checked):
        if self.dock is None:
            from .dock import PipelineDock
            self.dock = PipelineDock(self.iface)
            self.dock.visibilityChanged.connect(self.action.setChecked)
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self.dock)
        self.dock.setVisible(checked)
