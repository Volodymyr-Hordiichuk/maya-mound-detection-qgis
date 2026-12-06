# -*- coding: utf-8 -*-
"""
Layer styles.

Validation: GT blue (missed GT: thick dashed blue outline + light fill),
correct detections (TP) green, wrong detections (FP) red.
Segmentation: detections yellow outline; probability as a heat map.
Review: mound green, not a mound red, unsure orange, not reviewed yellow.
"""

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsColorRampShader,
    QgsFillSymbol,
    QgsRasterShader,
    QgsRendererCategory,
    QgsRuleBasedRenderer,
    QgsSingleBandPseudoColorRenderer,
    QgsSingleSymbolRenderer,
)
from qgis.PyQt.QtGui import QColor


def _fill(fill, outline, width, style="solid"):
    return QgsFillSymbol.createSimple({
        "color": fill,
        "outline_color": outline,
        "outline_width": str(width),
        "outline_width_unit": "MM",
        "outline_style": style,
    })


def style_detections(layer):
    layer.setRenderer(QgsSingleSymbolRenderer(
        _fill("255,215,0,40", "255,215,0,255", 0.6)
    ))
    layer.triggerRepaint()


def style_validation_detections(layer):
    categories = [
        QgsRendererCategory(
            "TP", _fill("0,200,0,70", "0,170,0,255", 0.6), "Correct (TP)"),
        QgsRendererCategory(
            "FP", _fill("230,0,0,70", "220,0,0,255", 0.6), "Wrong (FP)"),
    ]
    layer.setRenderer(QgsCategorizedSymbolRenderer("status", categories))
    layer.triggerRepaint()


def style_ground_truth(layer):
    categories = [
        QgsRendererCategory(
            1, _fill("0,0,0,0", "30,90,255,255", 0.6), "Ground truth (detected)"),
        QgsRendererCategory(
            0, _fill("30,90,255,60", "30,90,255,255", 1.2, "dash"),
            "Ground truth (missed)"),
    ]
    layer.setRenderer(QgsCategorizedSymbolRenderer("detected", categories))
    layer.triggerRepaint()


def style_probability(layer):
    ramp = QgsColorRampShader(0.0, 1.0)
    ramp.setColorRampType(QgsColorRampShader.Interpolated)
    ramp.setColorRampItemList([
        QgsColorRampShader.ColorRampItem(0.0, QColor(255, 255, 255, 0), "0"),
        QgsColorRampShader.ColorRampItem(0.3, QColor(255, 255, 0, 90), "0.3"),
        QgsColorRampShader.ColorRampItem(0.5, QColor(255, 140, 0, 160), "0.5"),
        QgsColorRampShader.ColorRampItem(1.0, QColor(200, 0, 0, 220), "1"),
    ])
    shader = QgsRasterShader()
    shader.setRasterShaderFunction(ramp)
    renderer = QgsSingleBandPseudoColorRenderer(
        layer.dataProvider(), 1, shader
    )
    renderer.setClassificationMin(0.0)
    renderer.setClassificationMax(1.0)
    layer.setRenderer(renderer)
    layer.triggerRepaint()


# Review labels stored in the "review" field
REVIEW_LABELS = {
    "true": "Mound",
    "false": "Not a mound",
    "unknown": "Unsure",
}


def style_review(layer):
    root = QgsRuleBasedRenderer.Rule(None)
    for value, fill, outline, label in (
        ("true", "0,200,0,80", "0,160,0,255", "Mound"),
        ("false", "230,0,0,80", "210,0,0,255", "Not a mound"),
        ("unknown", "255,150,0,80", "235,120,0,255", "Unsure"),
    ):
        root.appendChild(QgsRuleBasedRenderer.Rule(
            _fill(fill, outline, 0.7), 0, 0, f"\"review\" = '{value}'", label
        ))
    root.appendChild(QgsRuleBasedRenderer.Rule(
        _fill("255,215,0,30", "255,215,0,255", 0.6, "dash"), 0, 0,
        "\"review\" IS NULL OR \"review\" = ''", "Not reviewed"
    ))
    layer.setRenderer(QgsRuleBasedRenderer(root))
    layer.triggerRepaint()

