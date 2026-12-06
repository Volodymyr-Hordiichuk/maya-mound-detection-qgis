# -*- coding: utf-8 -*-


def classFactory(iface):
    from .plugin import MayaMoundDetectorPlugin
    return MayaMoundDetectorPlugin(iface)
