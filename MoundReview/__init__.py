# -*- coding: utf-8 -*-


def classFactory(iface):
    from .plugin import MoundReviewPlugin
    return MoundReviewPlugin(iface)
