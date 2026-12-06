# -*- coding: utf-8 -*-


def classFactory(iface):
    from .plugin import SegmentPipelinePlugin
    return SegmentPipelinePlugin(iface)
