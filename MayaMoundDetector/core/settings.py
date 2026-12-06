# -*- coding: utf-8 -*-
# Plugin settings stored in the QGIS user profile (QgsSettings)

import json
import os

from qgis.core import QgsSettings

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER_SCRIPT = os.path.join(PLUGIN_DIR, "worker", "infer_worker.py")
MODELS_DIR = os.path.join(PLUGIN_DIR, "models")

PREFIX = "MayaMoundDetector/"

DEFAULTS = {
    "python_path": r"X:\ProgramingEnv\Python\python.exe",
    "model_dir": os.path.join(MODELS_DIR, "fcn_resnet50_full_20261025"),
    "output_dir": os.path.join(os.path.expanduser("~"), "MayaMoundDetector_runs"),
    "device": "auto",
    "overlap": 0.25,
    "min_area_m2": 30.0,
    "batch_size": 4,
    "save_output": True,
    "fusion": "max",
}


def load():
    settings = QgsSettings()
    values = {}
    for key, default in DEFAULTS.items():
        value = settings.value(PREFIX + key, default)
        # QgsSettings returns strings for some types
        if isinstance(default, bool):
            value = str(value).lower() in ("true", "1")
        elif isinstance(default, int):
            value = int(value)
        elif isinstance(default, float):
            value = float(value)
        values[key] = value
    return values


def save(values):
    settings = QgsSettings()
    for key in DEFAULTS:
        if key in values:
            settings.setValue(PREFIX + key, values[key])


def load_model_card(model_dir):
    path = os.path.join(model_dir, "model_card.json")
    if not os.path.exists(path):
        raise FileNotFoundError(f"model_card.json not found in {model_dir}")
    with open(path, encoding="utf-8") as file:
        return json.load(file)


def list_models():
    """Model folders under models/ that have a model_card.json and weights:
    list of (name from the card, folder), sorted by name."""
    models = []
    if not os.path.isdir(MODELS_DIR):
        return models
    for entry in sorted(os.listdir(MODELS_DIR)):
        folder = os.path.join(MODELS_DIR, entry)
        try:
            card = load_model_card(folder)
        except (OSError, ValueError):
            continue
        if os.path.exists(os.path.join(folder, card.get("weights", ""))):
            models.append((card.get("name", entry), folder))
    return sorted(models)


def _threshold_key(model_dir):
    # One remembered threshold per model (by folder name)
    return PREFIX + "threshold/" + os.path.basename(os.path.normpath(model_dir))


def load_threshold(model_dir, card):
    """Threshold chosen in the panel for this model, else the card default."""
    value = QgsSettings().value(_threshold_key(model_dir), None)
    if value is None:
        return float(card["output"]["threshold"])
    return float(value)


def save_threshold(model_dir, value):
    QgsSettings().setValue(_threshold_key(model_dir), float(value))


def reset_threshold(model_dir):
    QgsSettings().remove(_threshold_key(model_dir))
