# -*- coding: utf-8 -*-
"""
Background task: area -> tiles of every chosen imagery layer -> NN (external
Python) -> one probability map per layer -> combined -> polygons
(-> evaluation in validation mode).

Runs in a QGIS worker thread (QgsTask). Everything that touches the QGIS
project (reading the GT layer, adding result layers) happens in the main
thread: GT geometries are prepared before the task starts, result layers
are added by the dock in finished().
"""

import csv
import json
import os
import shutil
import subprocess
import time
import traceback

import numpy as np
from osgeo import gdal
from PIL import Image

from qgis.core import (
    QgsTask,
    QgsMapSettings,
    QgsMapRendererParallelJob,
    QgsRectangle,
    QgsCoordinateReferenceSystem,
)
from qgis.PyQt.QtCore import QSize, Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor

from . import evaluation, raster
from .settings import WORKER_SCRIPT
from .tiling import TileGrid


FUSION_NAMES = {
    "max": "any layer (maximum)",
    "vote": "at least 2 layers",
    "mean": "average",
}


class SegmentationTask(QgsTask):

    message = pyqtSignal(str)

    def __init__(self, params, on_done):
        """
        params:
            mode: "segmentation" | "validation"
            extent: (xmin, ymin, xmax, ymax) EPSG:3857
            centre_lat: latitude of the area centre
            layers: [{"layer": clone, "name": str, "slug": str}] imagery
                    layers (clones created in the main thread)
            card, settings: model card, plugin settings
            run_dir: output folder of this run
            gt_wkbs: GT polygons (WKB, EPSG:3857, clipped), validation only
            gt_name: name of the GT layer
        """
        super().__init__("Maya Mound Detector", QgsTask.CanCancel)
        self.params = params
        self.on_done = on_done
        self.result = {}
        self.error = None
        self.process = None

    # ------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------

    def log(self, text):
        self.message.emit(text)

    def cancel(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
        super().cancel()

    # ------------------------------------------------------------
    # main
    # ------------------------------------------------------------

    def run(self):
        try:
            return self._run()
        except Exception:
            self.error = traceback.format_exc()
            return False

    def _run(self):
        p = self.params
        card, settings = p["card"], p["settings"]
        run_dir = p["run_dir"]
        layers = p["layers"]
        names = [entry["name"] for entry in layers]
        tiles_dir = os.path.join(run_dir, "tiles")
        os.makedirs(os.path.join(tiles_dir, "probs"), exist_ok=True)
        started = time.time()

        grid = TileGrid(p["extent"], p["centre_lat"], card, settings["overlap"])
        # Polygon area of interest: only the tiles whose centre is inside
        grid.select(p.get("tile_indices"))
        if grid.selected is None:
            self.area_km2 = grid.area_km2()
        else:
            self.area_km2 = grid.processed_area_km2()
            self.log(f"Polygon: {len(grid)} of {grid.total} tiles have their "
                     f"centre inside, processed area {self.area_km2:.3f} km²")
        self.log(f"Area {self.area_km2:.3f} km², {grid.width} x "
                 f"{grid.height} px ({grid.pixel_text()}), "
                 f"{len(grid)} tiles x {len(layers)} layer(s)")

        # 1. Render tiles from every imagery layer ------------------------
        tiles_per_layer = []
        blank = 0
        for number, entry in enumerate(layers):
            tiles = self._render_tiles(grid, tiles_dir, entry, number,
                                       len(layers))
            if tiles is None:
                return False
            empty = sum(t["blank"] for t in tiles)
            if empty:
                self.log(f"{entry['name']}: {empty} tile(s) blank (no imagery)")
            blank += empty
            tiles_per_layer.append(tiles)
        valid = [t for tiles in tiles_per_layer for t in tiles
                 if not t["blank"]]
        if not valid:
            raise RuntimeError("All tiles are blank - is the imagery visible here?")

        # 2. Inference in the external Python (all layers at once) --------
        if not self._run_worker(valid, run_dir, settings):
            return False

        # 3. Stitch every layer, combine -> probability + mask GeoTIFF ----
        self.log("Stitching tiles...")
        transform = grid.geotransform()
        probabilities, coverages, layer_files = [], [], []
        for entry, tiles in zip(layers, tiles_per_layer):
            mosaic = raster.Mosaic(grid)
            for tile in tiles:
                if not tile["blank"]:
                    mosaic.add(np.load(tile["output"]).astype(np.float32),
                               tile["x0"], tile["y0"])
            probability = mosaic.result()
            probabilities.append(probability.astype(np.float16))
            coverages.append(mosaic.coverage())
            if len(layers) > 1:
                path = os.path.join(run_dir, f"probability_{entry['slug']}.tif")
                raster.write_geotiff(path, probability, transform,
                                     gdal.GDT_Float32)
                layer_files.append((entry["name"], path))

        # Threshold from the panel (defaults to the model card value)
        threshold = float(settings.get("threshold", card["output"]["threshold"]))
        method = settings.get("fusion", "max") if len(layers) > 1 else "max"
        self.log(f"Threshold: probability > {threshold:.2f}"
                 + (f", combine: {FUSION_NAMES[method]}" if len(layers) > 1 else ""))
        probability, mask = raster.fuse(probabilities, coverages, threshold,
                                        method)
        min_pixels = max(1, int(round(
            settings["min_area_m2"] / grid.pixel_area_m2()
        )))
        labels, count = raster.clean_mask(mask, min_pixels)
        mask = (labels > 0).astype(np.uint8)

        probability_path = os.path.join(run_dir, "probability.tif")
        mask_path = os.path.join(run_dir, "prediction_mask.tif")
        raster.write_geotiff(probability_path, probability, transform,
                             gdal.GDT_Float32)
        raster.write_geotiff(mask_path, mask, transform, gdal.GDT_Byte)
        if len(layers) == 1:
            # One layer: its own probability map is the result itself
            layer_files = [(names[0], probability_path)]
        self.setProgress(88)

        # 4. Polygons ------------------------------------------------------
        self.log(f"Vectorising {count} object(s)...")
        gpkg_path = os.path.join(run_dir, "results.gpkg")
        predictions = raster.polygonize(
            labels, count, probability, transform, p["centre_lat"],
            gpkg_path, "detections"
        )
        # Which imagery layers saw each detection
        support = raster.layer_support(labels, count, probabilities, threshold)
        raster.add_layer_fields(gpkg_path, "detections", support, names)
        del probabilities
        self.setProgress(93)

        self.result = {
            "mode": p["mode"],
            "run_dir": run_dir,
            "probability": probability_path,
            "mask": mask_path,
            "gpkg": gpkg_path,
            "detections": len(predictions),
            "area_km2": self.area_km2,
            "blank_tiles": blank,
            "layer_probabilities": layer_files,
        }

        # 5. Evaluation ----------------------------------------------------
        gt_mask = None
        if p["mode"] == "validation":
            gt_mask = self._evaluate(p, grid, mask, predictions, gpkg_path,
                                     run_dir)

        # 6. Separate tiles: images + prediction mask (+ GT mask) ---------
        shutil.rmtree(os.path.join(tiles_dir, "probs"), ignore_errors=True)
        if settings["save_output"]:
            self.log("Saving separate tiles...")
            _save_tile_masks(tiles_per_layer, layers, grid, tiles_dir, mask,
                             gt_mask)
            self.result["tiles_dir"] = tiles_dir
        else:
            shutil.rmtree(tiles_dir, ignore_errors=True)

        self.result["seconds"] = round(time.time() - started, 1)
        self._write_run_info(run_dir, grid)
        self.setProgress(100)
        return True

    # ------------------------------------------------------------
    # steps
    # ------------------------------------------------------------

    def _render_tiles(self, grid, tiles_dir, entry, number, layer_count):
        images_dir = os.path.join(tiles_dir, "images", entry["slug"])
        os.makedirs(images_dir, exist_ok=True)
        settings = QgsMapSettings()
        settings.setLayers([entry["layer"]])
        settings.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        # QGIS renders square pixels only. Non-square tiles (e.g. 500 x 300 m
        # into 1024 x 768 px) are rendered at the finer of the two pixel
        # sizes and then resized to the tile size.
        if grid.square_pixels:
            render_size = QSize(grid.tile_w, grid.tile_h)
        else:
            fine = min(grid.pixel_x, grid.pixel_y)
            render_size = QSize(
                int(round(grid.tile_w * grid.pixel_x / fine)),
                int(round(grid.tile_h * grid.pixel_y / fine)),
            )
            if number == 0:
                self.log(f"Tiles rendered at {render_size.width()} x "
                         f"{render_size.height()} px (square pixels), resized "
                         f"to {grid.tile_w} x {grid.tile_h} px")
        settings.setOutputSize(render_size)
        settings.setBackgroundColor(QColor(255, 255, 255))

        tiles = []
        total = len(grid)
        self.log(f"Rendering {total} tile(s) from {entry['name']}...")
        for index, x0, y0, extent in grid.tiles():
            if self.isCanceled():
                return None
            settings.setExtent(QgsRectangle(*extent))
            row, col = y0 // grid.stride_y, x0 // grid.stride_x
            name = f"tile_{index + 1:04d}_r{row:02d}_c{col:02d}"

            image = None
            for _ in range(2):  # one retry for tiles that did not load
                job = QgsMapRendererParallelJob(settings)
                job.start()
                job.waitForFinished()
                image = job.renderedImage()
                if not _is_blank(image):
                    break
            if not grid.square_pixels:
                image = image.scaled(grid.tile_w, grid.tile_h,
                                     Qt.IgnoreAspectRatio,
                                     Qt.SmoothTransformation)

            path = os.path.join(images_dir, name + ".png")
            image.save(path, "PNG")
            _write_world_file(path, extent, grid.tile_w, grid.tile_h)
            tiles.append({
                "name": name,
                "image": path,
                "output": os.path.join(tiles_dir, "probs",
                                       f"{entry['slug']}_{name}.npy"),
                "x0": x0, "y0": y0, "row": row, "col": col,
                "extent": extent,
                "blank": _is_blank(image),
            })
            self.setProgress(35.0 * (number * total + index + 1)
                             / (total * layer_count))
        return tiles

    def _run_worker(self, tiles, run_dir, settings):
        manifest = os.path.join(run_dir, "manifest.json")
        with open(manifest, "w", encoding="utf-8") as file:
            json.dump({
                "model_dir": settings["model_dir"],
                "device": settings["device"],
                "batch_size": settings["batch_size"],
                "tiles": [{"image": t["image"], "output": t["output"]}
                          for t in tiles],
            }, file, indent=1)

        python = settings["python_path"]
        if not os.path.exists(python):
            raise RuntimeError(
                f"Python with PyTorch not found: {python}\n"
                "Set it in the plugin settings."
            )

        self.log("Running the neural network...")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # stderr goes to a file: an unread pipe could fill up and block
        error_log = os.path.join(run_dir, "worker_errors.log")
        with open(error_log, "w", encoding="utf-8") as errors:
            self.process = subprocess.Popen(
                [python, "-u", WORKER_SCRIPT, manifest],
                stdout=subprocess.PIPE, stderr=errors,
                text=True, creationflags=flags,
                env=_worker_environment(python),
            )
            for line in self.process.stdout:
                line = line.strip()
                if line.startswith("PROGRESS"):
                    done, total = (int(v) for v in line.split()[1:3])
                    self.setProgress(35 + 45.0 * done / max(total, 1))
                elif line.startswith("INFO"):
                    self.log(line[5:])
                if self.isCanceled():
                    self.process.kill()
                    return False
            code = self.process.wait()

        if self.isCanceled():
            return False
        if code != 0:
            with open(error_log, encoding="utf-8") as errors:
                raise RuntimeError(
                    "The inference worker failed:\n" + errors.read()[-3000:]
                )
        return True

    def _evaluate(self, p, grid, mask, predictions, gpkg_path, run_dir):
        self.log("Evaluating against ground truth...")
        gt_wkbs = p["gt_wkbs"]

        # Pixel level: rasterise GT on the prediction grid
        gt_mask = raster.rasterize(gt_wkbs, grid.width, grid.height,
                                   grid.geotransform())
        gt_path = os.path.join(run_dir, "gt_mask.tif")
        raster.write_geotiff(gt_path, gt_mask, grid.geotransform(),
                             gdal.GDT_Byte)
        valid = grid.footprint() if grid.selected is not None else None
        pixels, _ = evaluation.pixel_statistics(mask, gt_mask, valid)

        # Object level: polygons
        gt_detected, status = evaluation.match_objects(gt_wkbs, predictions)
        objects = evaluation.object_statistics(
            gt_detected, status, self.area_km2
        )

        _write_evaluation_layers(gpkg_path, gt_wkbs, gt_detected, status)

        info = {
            "Ground truth": p.get("gt_name", ""),
            "Area": f"{self.area_km2:.3f} km²"
                    + (f" (polygon, {len(grid)} of {grid.total} tiles)"
                       if grid.selected is not None else ""),
            "Pixel size": grid.pixel_text(),
            "Model": p["card"]["name"],
            "Imagery": ", ".join(entry["name"] for entry in p["layers"]),
            "Combine": (FUSION_NAMES[p["settings"].get("fusion", "max")]
                        if len(p["layers"]) > 1 else "-"),
            "Threshold": p["settings"].get(
                "threshold", p["card"]["output"]["threshold"]
            ),
        }
        report = evaluation.format_report(objects, pixels, info)
        with open(os.path.join(run_dir, "report.txt"), "w",
                  encoding="utf-8") as file:
            file.write(report)
        with open(os.path.join(run_dir, "report.json"), "w",
                  encoding="utf-8") as file:
            json.dump({"objects": objects, "pixels": pixels, "info": info},
                      file, indent=1, default=str)

        self.result.update({
            "gt_mask": gt_path,
            "report": report,
            "objects": objects,
        })
        return gt_mask

    def _write_run_info(self, run_dir, grid):
        p = self.params
        info = {
            "mode": p["mode"],
            "extent_3857": list(p["extent"]),
            "centre_lat": p["centre_lat"],
            "imagery": [entry["name"] for entry in p["layers"]],
            "combine": p["settings"].get("fusion", "max"),
            "model": p["card"]["name"],
            "pixel_m": [grid.ground_px_x, grid.ground_px_y],
            "tiles": len(grid),
            "tiles_in_grid": grid.total,
            "area_polygon": grid.selected is not None,
            "settings": {k: v for k, v in p["settings"].items()
                         if k != "python_path"},
            "result": {k: v for k, v in self.result.items()
                       if k != "report"},
        }
        with open(os.path.join(run_dir, "run.json"), "w",
                  encoding="utf-8") as file:
            json.dump(info, file, indent=1, default=str)

    # ------------------------------------------------------------
    # back in the main thread
    # ------------------------------------------------------------

    def finished(self, success):
        self.on_done(success, self)


def _write_world_file(image_path, extent, width, height):
    # World file (.pgw): pixel size + centre of the top-left pixel, EPSG:3857
    pixel_x = (extent[2] - extent[0]) / width
    pixel_y = (extent[3] - extent[1]) / height
    with open(os.path.splitext(image_path)[0] + ".pgw", "w",
              encoding="utf-8") as file:
        file.write(f"{pixel_x:.10f}\n0.0\n0.0\n{-pixel_y:.10f}\n")
        file.write(f"{extent[0] + pixel_x / 2:.10f}\n")
        file.write(f"{extent[3] - pixel_y / 2:.10f}\n")


def _cut(array, x0, y0, width, height):
    # Tile window of an area raster; tiles can reach past the area -> 0
    out = np.zeros((height, width), np.uint8)
    part = array[y0:y0 + height, x0:x0 + width]
    out[:part.shape[0], :part.shape[1]] = part
    return out


def _save_tile_masks(tiles_per_layer, layers, grid, tiles_dir, mask,
                     gt_mask):
    """Per tile: prediction mask (and GT mask) as 0/255 PNG + .pgw, with the
    same pixels as the images in tiles/images/<layer>, and tiles.csv with an
    overview. All layers share the same tile grid."""
    tiles = tiles_per_layer[0]
    folders = ["masks"] + (["gt"] if gt_mask is not None else [])
    for folder in folders:
        os.makedirs(os.path.join(tiles_dir, folder), exist_ok=True)

    rows = []
    for tile_index, tile in enumerate(tiles):
        pieces = {"masks": _cut(mask, tile["x0"], tile["y0"],
                                grid.tile_w, grid.tile_h)}
        if gt_mask is not None:
            pieces["gt"] = _cut(gt_mask, tile["x0"], tile["y0"],
                                grid.tile_w, grid.tile_h)
        for folder, piece in pieces.items():
            path = os.path.join(tiles_dir, folder, tile["name"] + ".png")
            Image.fromarray(piece * 255).save(path)
            _write_world_file(path, tile["extent"], grid.tile_w, grid.tile_h)

        xmin, ymin, xmax, ymax = tile["extent"]
        rows.append({
            "tile": tile["name"], "row": tile["row"], "col": tile["col"],
            "xmin_3857": f"{xmin:.3f}", "ymin_3857": f"{ymin:.3f}",
            "xmax_3857": f"{xmax:.3f}", "ymax_3857": f"{ymax:.3f}",
            "blank_layers": "; ".join(
                entry["name"] for entry, layer_tiles in zip(layers, tiles_per_layer)
                if layer_tiles[tile_index]["blank"]
            ),
            "mound_pixels": int(pieces["masks"].sum()),
            "gt_pixels": int(pieces["gt"].sum()) if "gt" in pieces else "",
        })

    with open(os.path.join(tiles_dir, "tiles.csv"), "w", newline="",
              encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _worker_environment(python):
    """
    Environment for the external Python. QGIS sets PYTHONHOME / PYTHONPATH
    to its own Python, which would make another Python load QGIS's standard
    library and fail; QGIS's DLL folders on PATH can clash with PyTorch's.
    """
    from qgis.core import QgsApplication

    env = os.environ.copy()
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP",
                 "PYTHONEXECUTABLE", "PYTHONUSERBASE"):
        env.pop(name, None)

    # QGIS install root, e.g. X:/Programs/QGIS (prefixPath = .../apps/qgis-ltr)
    qgis_root = os.path.normcase(os.path.abspath(
        os.path.join(QgsApplication.prefixPath(), os.pardir, os.pardir)
    ))
    python_dir = os.path.dirname(os.path.abspath(python))
    paths = [python_dir, os.path.join(python_dir, "Scripts")]
    for entry in env.get("PATH", "").split(os.pathsep):
        if entry and not os.path.normcase(
                os.path.abspath(entry)).startswith(qgis_root):
            paths.append(entry)
    env["PATH"] = os.pathsep.join(paths)
    return env


def _is_blank(image):
    # Uniform image (white background only) = imagery did not load
    small = image.scaled(32, 24)
    first = small.pixel(0, 0)
    return all(small.pixel(x, y) == first
               for x in range(32) for y in range(24))


def _write_evaluation_layers(gpkg_path, gt_wkbs, gt_detected, status):
    from osgeo import ogr

    source = ogr.Open(gpkg_path, 1)

    # Status of every detection: TP (green) / FP (red)
    detections = source.GetLayerByName("detections")
    detections.CreateField(ogr.FieldDefn("status", ogr.OFTString))
    detections.StartTransaction()
    for feature in detections:
        feature.SetField("status", status.get(feature.GetField("id"), "FP"))
        detections.SetFeature(feature)
    detections.CommitTransaction()

    # Ground truth (blue) with detected / missed
    if source.GetLayerByName("ground_truth") is not None:
        source.DeleteLayer("ground_truth")
    layer = source.CreateLayer(
        "ground_truth", raster.web_mercator(), ogr.wkbMultiPolygon
    )
    layer.CreateField(ogr.FieldDefn("gt_id", ogr.OFTInteger))
    layer.CreateField(ogr.FieldDefn("detected", ogr.OFTInteger))
    layer.StartTransaction()
    for index, (wkb, hit) in enumerate(zip(gt_wkbs, gt_detected), start=1):
        feature = ogr.Feature(layer.GetLayerDefn())
        geometry = ogr.ForceToMultiPolygon(
            ogr.CreateGeometryFromWkb(bytes(wkb))
        )
        feature.SetGeometry(geometry)
        feature.SetField("gt_id", index)
        feature.SetField("detected", int(hit))
        layer.CreateFeature(feature)
    layer.CommitTransaction()
    source = None
