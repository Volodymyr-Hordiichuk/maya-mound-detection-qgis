# -*- coding: utf-8 -*-
"""
Model worker of the segment pipeline. Runs in the Python that has PyTorch,
started by pipeline.py (one process per "Model processes" entry) and
kept running, so the model is loaded once:

    python predict_worker.py <model_dir> <device: auto|cuda|cuda:1|cpu> <batch> <cpu threads>

Reads jobs from stdin, one JSON line each:
    {"id": "...", "tiles": [[image.jpg, output.npy], ...]}
writes the mound probability of every image (uint8 0..255, image size) to
its output and prints "DONE<tab>id" (or "ERROR<tab>id<tab>message").
The model code (network, preprocessing) is Maya Mound Detector's.
"""

import json
import os
import sys
import traceback

import numpy as np
import torch
import torch.nn.functional as F

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "MayaMoundDetector", "worker"))
from infer_worker import build_model, preprocess      # noqa: E402


def say(*parts):
    print("\t".join(str(p) for p in parts), flush=True)


def predict(tiles, model, card, device, batch_size):
    start = 0
    while start < len(tiles):
        batch = tiles[start:start + batch_size]
        tensors, sizes = zip(*(preprocess(image, card) for image, _ in batch))
        try:
            with torch.no_grad():
                logits = model(torch.stack(tensors).to(device))["out"]
                probabilities = torch.sigmoid(logits[:, :1])
        except torch.cuda.OutOfMemoryError:
            torch.cuda.empty_cache()
            if batch_size == 1:
                raise
            batch_size = max(1, batch_size // 2)     # smaller batch, same tiles
            say("INFO", f"GPU memory full, batch -> {batch_size}")
            continue
        for (_, output), probability, (width, height) in zip(batch, probabilities, sizes):
            probability = F.interpolate(probability[None], size=(height, width),
                                        mode="bilinear", align_corners=False)[0, 0]
            os.makedirs(os.path.dirname(output), exist_ok=True)
            # write + rename: a file that exists is complete (a restart skips it)
            temporary = output[:-4] + ".tmp.npy"
            np.save(temporary, torch.round(probability * 255).to(torch.uint8).cpu().numpy())
            os.replace(temporary, output)
        start += len(batch)
    return batch_size


def main():
    model_dir, device = sys.argv[1], sys.argv[2]
    batch_size, threads = int(sys.argv[3]), int(sys.argv[4])
    torch.set_num_threads(threads)
    with open(os.path.join(model_dir, "model_card.json"), encoding="utf-8") as file:
        card = json.load(file)
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    model = build_model(card, model_dir, device)
    name = torch.cuda.get_device_name(device) if device.startswith("cuda") else "CPU"
    say("INFO", f"model {card['name']} on {device} ({name})")

    for line in sys.stdin:
        if not line.strip():
            continue
        job = json.loads(line)
        try:
            batch_size = predict(job["tiles"], model, card, device, batch_size)
            say("DONE", job["id"])
        except Exception as error:                   # this job only
            traceback.print_exc()                    # full traceback -> worker_N.log
            say("ERROR", job["id"], f"{type(error).__name__}: {error}".replace("\n", " "))


if __name__ == "__main__":
    main()
