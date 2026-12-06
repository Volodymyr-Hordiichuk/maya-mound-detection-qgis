# -*- coding: utf-8 -*-
"""
Evaluation of a prediction against ground-truth (GT) polygons.

Pixel level: the same measures as SemanticSegEval / analysis_core.py
(Bundzel et al. 2020, Remote Sensing 12(22):3685, section 4.5), computed
with numpy/scipy instead of OpenCV.

Object level: the SemanticSegEval rule on polygons - a GT object is
detected if any predicted object overlaps it, a predicted object is
correct (TP) if it overlaps any GT object, otherwise it is wrong (FP).
"""

import math

import numpy as np
from scipy import ndimage
from shapely import wkb as shapely_wkb
from shapely.strtree import STRtree


# ============================================================
# PIXEL LEVEL (port of SemanticSegEval analysis_core.py)
# ============================================================

def classification_errors(prediction, ground_truth):
    """0 = TN, 2 = TP, -1 = FN, 1 = FP (int16)."""
    p = prediction.astype(np.int16)
    g = ground_truth.astype(np.int16)
    return (((p + g) > 1).astype(np.int16) * 2 + (p - g)).astype(np.int16)


def misclassified_out_of_radius(errors, radius, valid=None):
    # Square dilation of the TP pixels by `radius` (3x3 kernel, radius
    # iterations = (2r+1) x (2r+1) window), as in the fixed analysis_core
    tp_near = ndimage.maximum_filter(
        (errors == 2).astype(np.uint8), size=2 * radius + 1
    ).astype(bool)
    wrong = (errors == -1) | (errors == 1)
    if valid is not None:
        wrong &= valid
    return int(wrong.sum() - (wrong & tp_near).sum())


def pixel_statistics(prediction, ground_truth, valid=None):
    """valid: optional boolean mask of the pixels to evaluate (e.g. only the
    processed tiles of a polygon area); other pixels are ignored."""
    errors = classification_errors(prediction, ground_truth)
    inside = np.ones(errors.shape, bool) if valid is None else valid
    tn = int(((errors == 0) & inside).sum())
    tp = int(((errors == 2) & inside).sum())
    fn = int(((errors == -1) & inside).sum())
    fp = int(((errors == 1) & inside).sum())
    total = tp + tn + fp + fn

    def safe(a, b):
        return a / b if b > 0 else float("nan")

    tpr = safe(tp, tp + fn)
    tnr = safe(tn, tn + fp)
    denominator = math.sqrt(float((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn)))
    iou_fore = safe(tp, tp + fp + fn)
    iou_back = safe(tn, tn + fp + fn)
    return {
        "TP": tp, "TN": tn, "FP": fp, "FN": fn,
        "Accuracy": safe(tp + tn, total),
        "BalancedAccuracy": (tpr + tnr) / 2,
        "TPR": tpr, "TNR": tnr,
        "PPV": safe(tp, tp + fp), "NPV": safe(tn, tn + fn),
        "F1": safe(2 * tp, 2 * tp + fp + fn),
        "MCC": (tp * tn - fp * fn) / denominator if denominator > 0
        else float("nan"),
        "IoU_fore": iou_fore, "IoU_bgr": iou_back,
        "IoU_ave": (iou_fore + iou_back) / 2,
        "MOR10R": safe(misclassified_out_of_radius(errors, 10, valid), total),
    }, errors


# ============================================================
# OBJECT LEVEL (polygons)
# ============================================================

def match_objects(gt_wkbs, prediction_wkbs):
    """
    gt_wkbs: list of WKB polygons, prediction_wkbs: list of (id, WKB).
    Returns (gt_detected: list[bool], prediction_status: {id: "TP"/"FP"}).
    """
    gt = [shapely_wkb.loads(bytes(w)) for w in gt_wkbs]
    predictions = [(i, shapely_wkb.loads(bytes(w))) for i, w in prediction_wkbs]

    gt_detected = [False] * len(gt)
    status = {}
    tree = STRtree(gt) if gt else None

    for object_id, polygon in predictions:
        hit = False
        if tree is not None:
            for index in tree.query(polygon):
                # Overlap with area > 0 (touching edges don't count)
                if polygon.intersection(gt[index]).area > 0:
                    gt_detected[index] = True
                    hit = True
        status[object_id] = "TP" if hit else "FP"

    return gt_detected, status


def object_statistics(gt_detected, status, area_km2):
    n_gt = len(gt_detected)
    n_detected = sum(gt_detected)
    n_pred = len(status)
    n_tp = sum(1 for s in status.values() if s == "TP")
    n_fp = n_pred - n_tp

    recall = n_detected / n_gt if n_gt else float("nan")
    precision = n_tp / n_pred if n_pred else float("nan")
    f1 = (2 * precision * recall / (precision + recall)
          if n_gt and n_pred and precision + recall > 0 else float("nan"))
    return {
        "GT_objects": n_gt,
        "GT_detected": n_detected,
        "GT_missed": n_gt - n_detected,
        "Predicted_objects": n_pred,
        "Predicted_TP": n_tp,
        "Predicted_FP": n_fp,
        "Object_recall": recall,
        "Object_precision": precision,
        "Object_F1": f1,
        "FP_per_km2": n_fp / area_km2 if area_km2 > 0 else float("nan"),
    }


def format_report(objects, pixels, info):
    def number(value):
        if isinstance(value, float):
            return "nan" if math.isnan(value) else f"{value:.4f}"
        return str(value)

    lines = ["=" * 46, "EVALUATION", "=" * 46]
    for key, value in info.items():
        lines.append(f"{key}: {value}")
    lines += ["", "OBJECT LEVEL (any overlap = match)", "-" * 46]
    lines += [f"{k:<20} {number(v)}" for k, v in objects.items()]
    lines += ["", "PIXEL LEVEL (as SemanticSegEval)", "-" * 46]
    lines += [f"{k:<20} {number(v)}" for k, v in pixels.items()]
    return "\n".join(lines)
