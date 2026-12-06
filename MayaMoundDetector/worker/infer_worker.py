# -*- coding: utf-8 -*-
"""
Inference worker of the Maya Mound Detector plugin.

Runs in a separate Python that has PyTorch (QGIS's own Python does not),
started by the plugin as:

    python infer_worker.py <manifest.json>

manifest.json:
    {
      "model_dir": ".../models/fcn_resnet50_20260509",   # holds model_card.json
      "device": "auto" | "cuda" | "cpu",
      "batch_size": 4,
      "tiles": [{"image": ".../t0001.png", "output": ".../t0001.npy"}, ...]
    }

For every tile it writes the mound probability (float16, same size as the
tile image) to "output". Progress goes to stdout, one message per line:
    INFO <text>
    PROGRESS <done> <total>
    DONE
Errors end the process with a non-zero exit code and the traceback on stderr.
"""

import json
import os
import sys

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from PIL import Image
from torchvision.models import segmentation


def say(message):
    print(message, flush=True)


def build_model(card, model_dir, device):
    builders = {
        "fcn_resnet50": segmentation.fcn_resnet50,
        "fcn_resnet101": segmentation.fcn_resnet101,
        "deeplabv3_resnet50": segmentation.deeplabv3_resnet50,
        "deeplabv3_resnet101": segmentation.deeplabv3_resnet101,
    }
    architecture = card["architecture"]
    if architecture not in builders:
        raise ValueError(f"Unsupported architecture: {architecture}")

    # Same network as PROJECT/segmentation/model.py: torchvision model with
    # the last classifier layer replaced by num_classes outputs, no aux head
    model = builders[architecture](
        weights=None, weights_backbone=None, aux_loss=False
    )
    in_channels = model.classifier[4].in_channels
    model.classifier[4] = nn.Conv2d(
        in_channels, card["num_classes"], kernel_size=1
    )

    weights = os.path.join(model_dir, card["weights"])
    state = torch.load(weights, map_location="cpu", weights_only=True)
    model.load_state_dict(state)
    return model.to(device).eval()


def preprocess(path, card):
    # Exactly the training preprocessing (PROJECT/segmentation/data.py):
    # RGB -> bilinear resize to the model size -> 0..1 (ToTensor)
    spec = card["input"]
    image = Image.open(path).convert("RGB")
    size = image.size
    image = image.resize(
        (spec["model_width_px"], spec["model_height_px"]), Image.BILINEAR
    )
    array = np.asarray(image, dtype=np.float32) / 255.0
    if spec.get("normalize_mean"):
        array = (array - np.array(spec["normalize_mean"], np.float32)) / \
            np.array(spec["normalize_std"], np.float32)
    return torch.from_numpy(array.transpose(2, 0, 1)), size


def main():
    with open(sys.argv[1], encoding="utf-8") as file:
        manifest = json.load(file)

    model_dir = manifest["model_dir"]
    with open(os.path.join(model_dir, "model_card.json"), encoding="utf-8") as file:
        card = json.load(file)

    device = manifest.get("device", "auto")
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    say(f"INFO device: {device}"
        + (f" ({torch.cuda.get_device_name(0)})" if device == "cuda" else ""))

    model = build_model(card, model_dir, device)
    say(f"INFO model: {card['name']}")

    tiles = manifest["tiles"]
    batch_size = int(manifest.get("batch_size", 4))
    total = len(tiles)
    say(f"PROGRESS 0 {total}")

    def predict(tensors):
        logits = model(torch.stack(tensors).to(device))["out"]
        return torch.sigmoid(logits[:, :1])

    with torch.no_grad():
        start = 0
        while start < total:
            batch = tiles[start:start + batch_size]
            tensors, sizes = zip(*(preprocess(t["image"], card) for t in batch))
            try:
                probabilities = predict(tensors)
            except torch.cuda.OutOfMemoryError:
                # Full-resolution models need more GPU memory: retry with
                # smaller batches (finally 1 tile) instead of failing
                torch.cuda.empty_cache()
                if batch_size == 1:
                    raise
                batch_size = max(1, batch_size // 2)
                say(f"INFO GPU memory full, batch size -> {batch_size}")
                continue

            for tile, probability, (width, height) in zip(
                batch, probabilities, sizes
            ):
                # Back to the tile size so the plugin can place it directly
                probability = F.interpolate(
                    probability[None], size=(height, width),
                    mode="bilinear", align_corners=False
                )[0, 0]
                np.save(tile["output"],
                        probability.cpu().numpy().astype(np.float16))

            start += len(batch)
            say(f"PROGRESS {start} {total}")

    say("DONE")


if __name__ == "__main__":
    main()
