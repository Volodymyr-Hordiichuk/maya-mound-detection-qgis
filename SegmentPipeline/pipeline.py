# -*- coding: utf-8 -*-
"""
Segment pipeline: mounds for a whole country.

    AOI polygon -> segments (~100 km2, quadtree) -> tiles (500 x 300 m) ->
    model processes (one per GPU, batches of 8) -> probability map of the
    segment -> mound polygons (mounds.gpkg)

The images and probability maps of a segment are deleted as soon as its
mounds are saved; at most `max_segments_on_disk` segments exist at a time.
Tiles go to the model while the segment is still being rendered. A stopped
run continues where it stopped: run it again with the same out_dir.

In QGIS: the "Segment Pipeline" plugin (dock.py) - settings, Run / Stop and
the progress bars in one panel.

Without the QGIS window (e.g. a server with QGIS installed):
    python-qgis-ltr.bat pipeline.py Project.qgz [settings.json]   (Windows)
    python3 pipeline.py Project.qgz [settings.json]               (Linux)
  The project gives the layers; settings.json (written to out_dir by every
  run from the plugin) overrides DEFAULTS. Ctrl+C stops.

out_dir:
  segments.csv   every segment: corners (EPSG:3857), folder, status, tiles,
                 blank, mounds. Status: pending -> rendered (all images on
                 disk, kept on a restart) -> done / empty / failed
  mounds.gpkg    the result: one polygon per mound (segment, area_m2)
  pipeline.log   everything that happened, with errors (kept across runs)
  worker_N.log   output and errors of model process N (kept across runs)
  crash.log      Python traceback if QGIS itself crashes
  run.json       settings the grid was made with (a restart must match)
  settings.json  all settings of the last run (for a headless run)
  work/seg_N/    a segment in progress: tiles.csv, images/, probs/
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULTS = {
    "aoi_layer": "",                             # polygon layer in the project
    "imagery_layers": ["Google Satellite"],      # one or more (combined by max); ESRI at
                                                 # zoom 20 gives "no data" placeholders on the coast
    "out_dir": os.path.join(os.path.expanduser("~"), "SegmentPipeline_run"),
    "segment_km2": 100,
    "max_segments_on_disk": 4,
    "halo_m": 50,             # segment window margin: mounds on a border are seen whole
    "overlap": 0.25,
    # tiles rendered at the same time: helps only with a fast connection (measured here:
    # download-bound, ~2.3 tiles/s with 1 or 8; from cache 5.5 -> 37 tiles/s with 8)
    "render_jobs": 1,
    "model_dir": os.path.normpath(os.path.join(HERE, "..", "MayaMoundDetector", "models",
                                               "fcn_resnet50_full_20261025")),
    "python": r"X:\ProgramingEnv\Python\python.exe",          # Python with PyTorch
    # one model process per entry, e.g. ["cuda:0", "cuda:1", "cuda:2", "cuda:3"],
    # ["cuda:0", "cuda:0"] (2 processes on one big GPU), ["cpu"] * 4
    "devices": ["auto"],
    # tiles per forward pass (halved automatically if GPU memory is full); also the
    # size of a job sent to a model process (each process holds 2 jobs, so the GPU never waits)
    "batch": 8,
    "threshold": None,        # None = the model card's threshold
}

import collections                                # noqa: E402
import faulthandler                               # noqa: E402
import importlib                                  # noqa: E402
import json                                       # noqa: E402
import queue                                      # noqa: E402
import re                                         # noqa: E402
import shutil                                     # noqa: E402
import subprocess                                 # noqa: E402
import threading                                  # noqa: E402
import time                                       # noqa: E402
import traceback                                  # noqa: E402

import shapely                                    # noqa: E402
from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem,  # noqa: E402
                       QgsCoordinateTransform, QgsDistanceArea, QgsGeometry,
                       QgsMapRendererParallelJob,
                       QgsMapSettings, QgsMessageLog, QgsProject, QgsRectangle,
                       QgsTask, QgsVectorLayer)
from qgis.PyQt.QtCore import QSize, Qt, pyqtSignal  # noqa: E402
from qgis.PyQt.QtGui import QColor                # noqa: E402
from qgis.utils import iface                      # noqa: E402

sys.path.insert(0, HERE)
import segments as S                              # noqa: E402
import segment_layer as L                         # noqa: E402
importlib.reload(S)                               # pick up edits without restarting QGIS
importlib.reload(L)

WORKER = os.path.join(HERE, "predict_worker.py")
# Tiles are saved as JPEG: the training images are JPEG too, and the imagery
# itself comes JPEG-compressed. PNG: 22x slower to save (289 vs 13 ms per
# tile, which slows rendering ~65 %) and 4x bigger, for no gain.
JPEG_QUALITY = 95
HEADLESS = iface is None
LOG_FILE = None                                   # out_dir/pipeline.log (set by prepare)
LOG_LOCK = threading.Lock()                       # the task thread and QGIS both log


def log(text, level=Qgis.Info):
    """To pipeline.log (always), and to the QGIS log panel or the console."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}"
    if LOG_FILE:
        with LOG_LOCK, open(LOG_FILE, "a", encoding="utf-8") as file:
            file.write(line + "\n")
    if HEADLESS:
        print(line, flush=True)
    else:
        QgsMessageLog.logMessage(text, "Segment pipeline", level)


# ---------------------------------------------------------------- start (main thread)

def prepare(s):
    global LOG_FILE, CRASH_FILE
    os.makedirs(s["out_dir"], exist_ok=True)
    LOG_FILE = os.path.join(s["out_dir"], "pipeline.log")
    # a hard crash of QGIS (no Python exception) still leaves a traceback
    CRASH_FILE = open(os.path.join(s["out_dir"], "crash.log"), "a", encoding="utf-8")
    faulthandler.enable(CRASH_FILE, all_threads=True)
    with open(os.path.join(s["out_dir"], "settings.json"), "w", encoding="utf-8") as file:
        json.dump(s, file, indent=1)                 # for a headless run with the same settings
    log("=" * 60)
    log("start: " + json.dumps({k: v for k, v in s.items() if k != "python"}))
    aoi = aoi_polygon(layer_by_name(s["aoi_layer"]))
    layers = [(slug(name), layer_by_name(name).clone()) for name in s["imagery_layers"]]
    with open(os.path.join(s["model_dir"], "model_card.json"), encoding="utf-8") as file:
        card = json.load(file)
    grid, rows = open_run(s, aoi, card)
    return SegmentTask(s, aoi, layers, card, grid, rows)


def run_headless(project_path, settings_path=None):
    s = dict(DEFAULTS)
    if settings_path:
        with open(settings_path, encoding="utf-8") as file:
            s.update({k: v for k, v in json.load(file).items() if k in DEFAULTS})
    if sys.platform != "win32":
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QgsApplication([], False)
    app.initQgis()
    if not QgsProject.instance().read(project_path):
        raise SystemExit(f"Cannot read the project {project_path}")
    task = prepare(s)
    try:
        success = task.run()
    except KeyboardInterrupt:
        task.cancel()
        success = False
    task.finished(success)
    app.exitQgis()


def layer_by_name(name):
    found = QgsProject.instance().mapLayersByName(name)
    if not found:
        raise ValueError(f"No layer named {name!r} in the project")
    return found[0]


def aoi_polygon(layer):
    """Union of the layer's (selected) polygons, in EPSG:3857, as shapely."""
    transform = QgsCoordinateTransform(layer.crs(), QgsCoordinateReferenceSystem("EPSG:3857"),
                                       QgsProject.instance())
    features = layer.selectedFeatures() or list(layer.getFeatures())
    parts = []
    for feature in features:
        geometry = feature.geometry()
        geometry.transform(transform)
        parts.append(shapely.from_wkb(bytes(geometry.asWkb())))
    aoi = shapely.union_all(parts)
    shapely.prepare(aoi)
    return aoi


def slug(name):
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").lower() or "layer"


def grid_params(aoi, card, overlap):
    """What defines the tile grid: origin = top-left of the AOI, its centre
    latitude, the model's tile size, the overlap."""
    spec = card["input"]
    xmin, ymin, xmax, ymax = aoi.bounds
    return {"origin": [round(xmin, 3), round(ymax, 3)],
            "centre_lat": round(S.latitude((ymin + ymax) / 2), 6),
            "tile_px": [spec["tile_width_px"], spec["tile_height_px"]],
            "tile_m": [spec["ground_width_m"], spec["ground_height_m"]],
            "overlap": overlap}


def make_grid(params):
    return S.Grid(params["origin"], params["centre_lat"], params["tile_px"],
                  params["tile_m"], params["overlap"])


LAST_COUNT = [None, None]                         # [key, (inside, total)] for describe_area


def describe_area(layer, model_dir, overlap, segment_km2):
    """For the panel: area of the AOI, tiles touching it of all tiles of its
    bounding box, number of segments."""
    aoi = aoi_polygon(layer)
    if aoi.is_empty:
        return "The AOI layer has no polygons."
    with open(os.path.join(model_dir, "model_card.json"), encoding="utf-8") as file:
        card = json.load(file)
    params = grid_params(aoi, card, overlap)
    grid = make_grid(params)
    # counting tiles takes seconds for a country: remember the last count
    # (it does not depend on the segment size)
    key = (aoi.wkb, json.dumps(params))
    if LAST_COUNT[0] != key:
        LAST_COUNT[:] = [key, grid.count_tiles(aoi)]
    inside, total = LAST_COUNT[1]
    segments = len(S.make_segments(aoi, grid, segment_km2))
    measure = QgsDistanceArea()                  # true area on the ellipsoid
    measure.setSourceCrs(QgsCoordinateReferenceSystem("EPSG:3857"),
                         QgsProject.instance().transformContext())
    measure.setEllipsoid("WGS84")
    km2 = measure.measureArea(QgsGeometry.fromWkt(aoi.wkt)) / 1e6
    which = "selected polygons" if layer.selectedFeatureCount() else "all polygons"
    return (f"{km2:,.1f} km² ({which}) · {inside:,} of {total:,} tiles in the polygon "
            f"(bounding box) · {segments:,} segments").replace(",", " ")


def segment_rows(s):
    """Segments to show on the map: from out_dir/segments.csv if that run
    exists (with its statuses), else the planned split (nothing is written)."""
    path = os.path.join(s["out_dir"], "segments.csv")
    if os.path.exists(path):
        return S.load_segments(path), "run in " + os.path.basename(os.path.normpath(s["out_dir"]))
    aoi = aoi_polygon(layer_by_name(s["aoi_layer"]))
    with open(os.path.join(s["model_dir"], "model_card.json"), encoding="utf-8") as file:
        card = json.load(file)
    grid = make_grid(grid_params(aoi, card, s["overlap"]))
    return S.make_segments(aoi, grid, s["segment_km2"]), "planned"


def open_run(s, aoi, card):
    """The grid and segments.csv: made on the first run, loaded on a restart
    (with the same settings, else the done segments would not fit)."""
    os.makedirs(s["out_dir"], exist_ok=True)
    params = json.loads(json.dumps(dict(
        grid_params(aoi, card, s["overlap"]), segment_km2=s["segment_km2"],
        halo_m=s["halo_m"], aoi_area_m2=round(aoi.area))))
    path = os.path.join(s["out_dir"], "run.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as file:
            saved = json.load(file)
        if saved != params:
            changed = [k for k in params if saved.get(k) != params[k]]
            raise ValueError(f"{', '.join(changed)} changed since the first run in "
                             f"{s['out_dir']} - use a new out_dir")
    else:
        with open(path, "w", encoding="utf-8") as file:
            json.dump(params, file, indent=1)

    grid = make_grid(params)
    csv_path = os.path.join(s["out_dir"], "segments.csv")
    if os.path.exists(csv_path):
        return grid, S.load_segments(csv_path)
    rows = S.make_segments(aoi, grid, s["segment_km2"])
    halo = s["halo_m"] * grid.scale
    for row in rows:                         # tile counts: for the ETA
        row["tiles"] = len(S.segment_tiles(grid, row, aoi, halo))
        if row["tiles"] == 0:
            row.update(status="empty", blank=0, mounds=0)
    S.save_segments(csv_path, rows)
    return grid, rows


# ---------------------------------------------------------------- the task (background)

class SegmentTask(QgsTask):

    # progress 0..1, ETA text, note, segments in progress [(id, images, rendered, done by the model, stage)]
    progress_info = pyqtSignal(float, str, str, object)
    # for the "Segments" map layer: {segment id: (status, mounds, label)} changed since the last time
    segments_changed = pyqtSignal(object)

    def __init__(self, s, aoi, layers, card, grid, rows):
        super().__init__("Segment pipeline", QgsTask.CanCancel)
        self.s, self.aoi, self.layers, self.grid, self.rows = s, aoi, layers, grid, rows
        self.threshold = (s["threshold"] if s["threshold"] is not None
                          else card["output"]["threshold"])
        self.halo = s["halo_m"] * grid.scale
        self.csv = os.path.join(s["out_dir"], "segments.csv")
        self.gpkg = os.path.join(s["out_dir"], "mounds.gpkg")
        self.workers, self.replies = [], queue.Queue()
        self.jobs = collections.deque()      # model jobs not sent yet
        self.job_info = {}                   # job id -> (segment folder, number of images)
        self.job_count = 0                   # for unique job ids
        self.segments = {}                   # folder -> segment in progress
        self.note = ""                          # e.g. "rendering paused" (for the panel)
        self.map_changes = {}                   # for segments_changed
        self.failed_in_row = 0                  # 3 failed segments in a row stop the run
        self.error = None

    def run(self):
        try:
            self._run()
            return not self.isCanceled()
        except Exception:
            self.error = traceback.format_exc()
            log("ERROR - the run stopped:\n" + self.error, Qgis.Critical)
            return False
        finally:
            for worker in self.workers:
                worker.kill()
                worker.wait()
                worker.stdin.close()
                worker.stdout.close()
                worker.log_file.close()

    def _run(self):
        # Unfinished segments: "rendered" ones keep their images (only the
        # model's missing results are redone), the others start from scratch.
        for row in self.rows:
            if row["status"] in ("done", "empty"):
                continue
            folder = os.path.join(self.s["out_dir"], row["folder"])
            if row["status"] == "rendered" and os.path.isdir(folder):
                continue
            row["status"] = "pending" if row["status"] == "rendered" else row["status"]
            shutil.rmtree(folder, ignore_errors=True)
        for row in self.rows:                   # statuses after the clean-up, for the map
            self.map_changes[int(row["id"])] = (row["status"], row["mounds"], L.label(row))
        todo = ([r for r in self.rows if r["status"] == "rendered"]
                + [r for r in self.rows if r["status"] in ("pending", "failed")])
        # ETA: a unit = one tile of one basemap (rendered blank, or predicted)
        self.units_total = sum(int(r["tiles"]) for r in todo) * len(self.layers)
        self.units_done, self.started, self.reported, self.logged = 0, time.time(), 0.0, 0.0
        log(f"{len(self.rows)} segments, {len(todo)} to do "
            f"({sum(r['status'] == 'rendered' for r in todo)} already rendered), "
            f"{self.units_total} tile images")
        devices = self.s["devices"]
        threads = max(1, (os.cpu_count() or 1) // len(devices))
        self.workers = [self._start_worker(n, device, threads)
                        for n, device in enumerate(devices)]
        self.busy = [0] * len(self.workers)
        self._report(force=True)

        for row in todo:
            if len(self.segments) >= self.s["max_segments_on_disk"]:
                self.note = (f"rendering paused: {len(self.segments)} segments on disk, "
                             "waiting for the model")
                self._report(force=True)
            while len(self.segments) >= self.s["max_segments_on_disk"]:
                self._wait_reply()            # wait for the model
                if self.isCanceled():
                    return
            if self.isCanceled():
                return
            self.note = ""
            if row["status"] == "rendered":
                self._resume_segment(row)
            else:
                self._render_segment(row)
        self.note = "rendering done, the model finishes the last segments"
        self._report(force=True)
        while self.segments and not self.isCanceled():
            self._wait_reply()

    # -- 1. render the tiles of a segment, send them to the model in batches
    def _render_segment(self, row):
        folder = os.path.join(self.s["out_dir"], row["folder"])
        tiles = S.segment_tiles(self.grid, row, self.aoi, self.halo)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "tiles.csv"), "w", encoding="utf-8") as file:
            file.write("tile,row,col,xmin,ymin,xmax,ymax\n")
            for r, c in tiles:
                corners = ",".join(f"{v:.3f}" for v in self.grid.extent(r, c))
                file.write(f"{S.tile_name(r, c)},{r},{c},{corners}\n")

        segment = {"row": row, "tiles": tiles, "jobs": 0, "images": 0, "blank": 0,
                   "drawn": 0, "predicted": 0, "stage": "rendering",
                   "rendered": False, "error": None}
        self.segments[folder] = segment
        pending = []                          # [image, probability] not sent yet
        step = self.s["render_jobs"]
        for start in range(0, len(tiles), step):
            group = tiles[start:start + step]
            for name, layer in self.layers:
                if self.isCanceled():
                    return
                for (r, c), image in zip(group, self._render_group(layer, group)):
                    segment["drawn"] += 1
                    if image is None:         # sea / no imagery: not saved
                        segment["blank"] += 1
                        self.units_done += 1
                        continue
                    tile = S.tile_name(r, c)
                    path = os.path.join(folder, "images", name, tile + ".jpg")
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    image.save(path, "JPG", JPEG_QUALITY)
                    pending.append([path, os.path.join(folder, "probs", name, tile + ".npy")])
                    segment["images"] += 1
            if len(pending) >= self.s["batch"]:
                self._send(folder, pending)
                pending = []
            self._report()
            self._poll_replies()              # keep the model processes busy
        if pending:
            self._send(folder, pending)
        segment["rendered"] = True
        segment["stage"] = "model"
        # all images are on disk: a restart keeps them instead of rendering again
        row.update(status="rendered", blank=segment["blank"])
        S.save_segments(self.csv, self.rows)
        log(f"segment {row['id']} rendered: {segment['images']} images, "
            f"{segment['blank']} blank")
        self._segment_ready(folder)

    def _resume_segment(self, row):
        """A segment rendered in an earlier run: send the images that have no
        model result yet (results are written atomically, so a file that
        exists is complete)."""
        folder = os.path.join(self.s["out_dir"], row["folder"])
        tiles = S.segment_tiles(self.grid, row, self.aoi, self.halo)
        blank = int(row["blank"] or 0)
        segment = {"row": row, "tiles": tiles, "jobs": 0, "images": 0, "blank": blank,
                   "drawn": len(tiles) * len(self.layers), "predicted": 0, "stage": "model",
                   "rendered": True, "error": None}
        self.segments[folder] = segment
        pending = []
        for name, _ in self.layers:
            for r, c in tiles:
                tile = S.tile_name(r, c)
                image = os.path.join(folder, "images", name, tile + ".jpg")
                if not os.path.exists(image):
                    continue
                segment["images"] += 1
                output = os.path.join(folder, "probs", name, tile + ".npy")
                if os.path.exists(output):
                    segment["predicted"] += 1
                    continue
                pending.append([image, output])
                if len(pending) >= self.s["batch"]:
                    self._send(folder, pending)
                    pending = []
        if pending:
            self._send(folder, pending)
        # work from earlier runs is not counted in the speed / ETA
        self.units_total -= blank + segment["predicted"]
        log(f"segment {row['id']}: rendered in an earlier run, {segment['predicted']}/"
            f"{segment['images']} images already done by the model")
        self._segment_ready(folder)

    def _render_group(self, layer, tiles):
        """Render several tiles at the same time; images (None = blank)."""
        jobs = []
        for r, c in tiles:
            job = QgsMapRendererParallelJob(self._map_settings(layer, self.grid.extent(r, c)))
            job.start()
            jobs.append(job)
        images = []
        for (r, c), job in zip(tiles, jobs):
            job.waitForFinished()
            image = job.renderedImage()
            if is_blank(image):               # one retry, alone
                job = QgsMapRendererParallelJob(self._map_settings(layer, self.grid.extent(r, c)))
                job.start()
                job.waitForFinished()
                image = job.renderedImage()
            images.append(None if is_blank(image) else image.scaled(
                self.grid.tile_w, self.grid.tile_h, Qt.IgnoreAspectRatio,
                Qt.SmoothTransformation))
        return images

    def _map_settings(self, layer, extent):
        settings = QgsMapSettings()
        settings.setLayers([layer])
        settings.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        settings.setBackgroundColor(QColor(255, 255, 255))
        # QGIS renders square pixels: render at the finer pixel, resize later
        g = self.grid
        fine = min(g.px, g.py)
        settings.setOutputSize(QSize(round(g.tile_w * g.px / fine),
                                     round(g.tile_h * g.py / fine)))
        settings.setExtent(QgsRectangle(*extent))
        return settings

    # -- 2. the model processes
    def _start_worker(self, number, device, threads):
        python = self.s["python"]
        if not os.path.exists(python):
            raise RuntimeError(f"Python with PyTorch not found: {python}")
        errors = open(os.path.join(self.s["out_dir"], f"worker_{number + 1}.log"),
                      "a", encoding="utf-8")
        errors.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start on {device}\n")
        errors.flush()
        process = subprocess.Popen(
            [python, "-u", WORKER, self.s["model_dir"], device, str(self.s["batch"]),
             str(threads)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
            text=True, encoding="utf-8", env=worker_environment(python),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        process.log_file = errors

        def read():
            for line in process.stdout:
                self.replies.put((number, line.rstrip("\n").split("\t")))
            self.replies.put((number, ["EXIT"]))
        threading.Thread(target=read, daemon=True).start()
        return process

    def _send(self, folder, tiles):
        segment = self.segments[folder]
        # unique id (segment["jobs"] counts the open jobs only, it repeats)
        self.job_count += 1
        job_id = f"{segment['row']['id']}-{self.job_count}"
        segment["jobs"] += 1
        self.job_info[job_id] = (folder, len(tiles))
        self.jobs.append(json.dumps({"id": job_id, "tiles": tiles}))
        self._dispatch()

    def _dispatch(self):
        """Every model process gets up to 2 jobs (the next one is ready
        while it works), whoever is free first takes the next job."""
        for number, worker in enumerate(self.workers):
            while self.jobs and self.busy[number] < 2:
                worker.stdin.write(self.jobs.popleft() + "\n")
                worker.stdin.flush()
                self.busy[number] += 1

    def _poll_replies(self):
        while True:
            try:
                self._handle(*self.replies.get_nowait())
            except queue.Empty:
                return

    def _wait_reply(self):
        try:
            self._handle(*self.replies.get(timeout=1))
        except queue.Empty:
            pass

    def _handle(self, number, reply):
        if reply[0] == "INFO":
            log(f"model process {number + 1}: {reply[1]}")
            return
        if reply[0] == "EXIT":
            path = os.path.join(self.s["out_dir"], f"worker_{number + 1}.log")
            with open(path, encoding="utf-8") as file:
                raise RuntimeError(f"Model process {number + 1} stopped ({path}):\n"
                                   + file.read()[-3000:])
        if reply[0] == "ERROR":
            log(f"model process {number + 1}, job {reply[1]}: {reply[2]}", Qgis.Warning)
        folder, count = self.job_info.pop(reply[1])
        self.busy[number] -= 1
        self.units_done += count
        segment = self.segments[folder]
        segment["jobs"] -= 1
        segment["predicted"] += count
        if reply[0] == "ERROR":
            segment["error"] = reply[2]
        self._dispatch()
        self._segment_ready(folder)
        self._report()

    # -- 3. probability map of the segment -> mounds
    def _segment_ready(self, folder):
        """When all tiles of a segment are rendered and predicted: mounds."""
        segment = self.segments[folder]
        if not segment["rendered"] or segment["jobs"] > 0:
            return
        row = segment["row"]
        row["blank"] = segment["blank"]
        if segment["error"]:
            del self.segments[folder]
            log(f"segment {row['id']}: {segment['error']}", Qgis.Warning)
            self._finish(row, folder, "failed", "")
        elif segment["images"] == 0:
            del self.segments[folder]
            self._finish(row, folder, "empty", 0)
        else:
            segment["stage"] = "stitching -> mounds"
            self._report(force=True)
            log(f"segment {row['id']}: model done, stitching")
            started = time.time()
            try:
                rect = S.rect_of(row)
                window = self.grid.window(S.expand(rect, self.halo))
                mounds = S.segment_mounds(self.grid, segment["tiles"], window, rect, self.aoi,
                                          os.path.join(folder, "probs"), self.threshold)
                S.save_mounds(self.gpkg, row["id"], mounds)
            except Exception:
                # this segment fails, the run goes on (it is retried on the next run)
                del self.segments[folder]
                log(f"segment {row['id']}: stitching / saving failed:\n"
                    + traceback.format_exc(), Qgis.Critical)
                self._finish(row, folder, "failed", "")
                return
            del self.segments[folder]
            log(f"segment {row['id']}: stitched in {time.time() - started:.0f} s")
            self._finish(row, folder, "done", len(mounds))

    def _finish(self, row, folder, status, mounds):
        """Save the status, then delete the segment's images and probabilities."""
        row.update(status=status, mounds=mounds)
        S.save_segments(self.csv, self.rows)
        shutil.rmtree(folder, ignore_errors=True)
        log(f"segment {row['id']} {status}: {row['tiles']} tiles, {row['blank']} blank, "
            f"{mounds} mounds")
        self.map_changes[int(row["id"])] = (status, mounds, L.label(row))
        self.failed_in_row = self.failed_in_row + 1 if status == "failed" else 0
        if self.failed_in_row >= 3:
            raise RuntimeError("3 segments in a row failed - something is wrong for every "
                               "segment, see the errors above in pipeline.log")
        self._report(force=True)

    def _report(self, force=False):
        """Progress + ETA of the whole run, and of every segment in progress:
        images rendered, images done by the model (blank ones need no model),
        stage. GUI: the panel; headless: printed lines."""
        now = time.time()
        if not force and now - self.reported < (30 if HEADLESS else 2):
            return
        self.reported = now
        done = sum(r["status"] in ("done", "empty") for r in self.rows)
        fraction = self.units_done / max(self.units_total, 1)
        speed = self.units_done / max(now - self.started, 1e-9)
        if self.units_done:
            eta = "ETA " + duration((self.units_total - self.units_done) / speed)
        else:
            eta = "ETA: measuring..."
        text = f"{done}/{len(self.rows)} segments · %p% · {speed:.1f} tiles/s · {eta}"
        segments = [(g["row"]["id"], len(g["tiles"]) * len(self.layers), g["drawn"],
                     g["predicted"] + g["blank"], g["stage"]) for g in self.segments.values()]
        self.setProgress(100 * fraction)
        self.progress_info.emit(fraction, text, self.note, segments)
        for number, images, drawn, predicted, stage in segments:   # segments in progress
            what = stage.split()[0]                          # rendering / model / stitching
            detail = {"rendering": f"rendered {drawn}/{images}",
                      "model": f"model {predicted}/{images}"}.get(what, what)
            self.map_changes[int(number)] = (what, "", f"{number} · {detail}")
        if self.map_changes:
            self.segments_changed.emit(dict(self.map_changes))
            self.map_changes.clear()
        if now - self.logged >= 600:                 # progress into the log every 10 min
            self.logged = now
            log("progress: " + text.replace("%p%", f"{100 * fraction:.1f} %"))
        if HEADLESS:
            filled = int(30 * fraction)
            print(f"[{'#' * filled}{'.' * (30 - filled)}] "
                  + text.replace("%p%", f"{100 * fraction:.1f} %") + "  " + self.note, flush=True)
            for number, images, drawn, predicted, stage in segments:
                print(f"    seg {number}: rendered {drawn}/{images} · model {predicted}/{images}"
                      f" · {stage}", flush=True)

    def finished(self, success):
        if success:
            text = "Finished"
        elif self.error:
            text = "Stopped by an error - see pipeline.log in " + self.s["out_dir"]
        else:
            text = "Stopped - run the script again to continue"
        log(text)
        self.progress_info.emit(1.0 if success else self.progress() / 100, text, "", [])
        # the result is added to the map only at the end: a layer open in QGIS
        # while the run writes into the file could lock it
        if success and not HEADLESS and os.path.exists(self.gpkg) \
                and not QgsProject.instance().mapLayersByName("mounds"):
            QgsProject.instance().addMapLayer(
                QgsVectorLayer(self.gpkg + "|layername=mounds", "mounds", "ogr"))


# ---------------------------------------------------------------- helpers

def duration(seconds):
    minutes = int(seconds // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days} d {hours:02d} h"
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"


def is_blank(image):
    """No imagery: empty background or a provider's placeholder (e.g. ESRI's
    grey "Map data not yet available") - one colour on 90 % of the tile."""
    small = image.scaled(64, 48, Qt.IgnoreAspectRatio, Qt.FastTransformation)
    counts = {}
    for y in range(48):
        for x in range(64):
            value = small.pixel(x, y)
            counts[value] = counts.get(value, 0) + 1
    return max(counts.values()) >= 0.9 * 64 * 48


def worker_environment(python):
    """Environment for the PyTorch Python (as in Maya Mound Detector): without
    QGIS's Python variables and QGIS's DLL folders."""
    env = os.environ.copy()
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONEXECUTABLE",
                 "PYTHONUSERBASE"):
        env.pop(name, None)
    env["PYTHONIOENCODING"] = "utf-8"
    qgis_root = os.path.normcase(os.path.abspath(
        os.path.join(QgsApplication.prefixPath(), os.pardir, os.pardir)))
    folder = os.path.dirname(os.path.abspath(python))
    paths = [folder, os.path.join(folder, "Scripts"), os.path.join(folder, "bin")]
    paths += [p for p in env.get("PATH", "").split(os.pathsep)
              if p and not os.path.normcase(os.path.abspath(p)).startswith(qgis_root)]
    env["PATH"] = os.pathsep.join(paths)
    return env


if not HEADLESS:
    from qgis.PyQt.QtWidgets import QGridLayout, QLabel, QProgressBar, QWidget

    def progress_bar():
        bar = QProgressBar()
        bar.setTextVisible(True)
        bar.setAlignment(Qt.AlignCenter)             # text inside the bar: equal widths
        return bar

    class ProgressView(QWidget):
        """A bar for the whole run (ETA), and one row per segment in progress:
        rendered images, images done by the model, stage."""

        def __init__(self, rows=4):
            super().__init__()
            self.grid = QGridLayout(self)
            self.grid.setContentsMargins(0, 0, 0, 0)
            self.total = progress_bar()
            self.total.setRange(0, 1000)
            self.total.setFormat("not running")
            self.note = QLabel()
            self.note.setWordWrap(True)
            self.grid.addWidget(QLabel("All"), 0, 0)
            self.grid.addWidget(self.total, 0, 1, 1, 2)
            self.grid.addWidget(self.note, 1, 0, 1, 3)
            self.grid.setColumnStretch(1, 1)
            self.grid.setColumnStretch(2, 1)
            self.rows = []
            self.set_rows(rows)

        def set_rows(self, count):
            """One row per segment that can be on disk at the same time."""
            while len(self.rows) < count:
                widgets = (QLabel(), progress_bar(), progress_bar(), QLabel())
                row = len(self.rows) + 2
                for column, widget in enumerate(widgets[:3]):
                    self.grid.addWidget(widget, 2 * row, column)
                self.grid.addWidget(widgets[3], 2 * row + 1, 1, 1, 2)   # stage under the bars
                for widget in widgets:
                    widget.hide()
                self.rows.append(widgets)

        def show_status(self, fraction, text, note, segments):
            self.total.setValue(int(1000 * fraction))
            self.total.setFormat(text)
            self.note.setText(note)
            for number, widgets in enumerate(self.rows):
                for widget in widgets:
                    widget.setVisible(number < len(segments))
                if number >= len(segments):
                    continue
                name, rendered, model, stage = widgets
                segment, images, drawn, predicted, what = segments[number]
                name.setText(f"seg {segment}")
                for bar, value, label in ((rendered, drawn, "rendered"),
                                          (model, predicted, "model")):
                    bar.setRange(0, max(images, 1))
                    bar.setValue(value)
                    bar.setFormat(f"{label} {value}/{images}")
                stage.setText(what)


if __name__ == "__main__":                        # python pipeline.py Project.qgz [settings.json]
    if len(sys.argv) not in (2, 3):
        raise SystemExit("usage: python pipeline.py <project.qgz> [settings.json]")
    run_headless(*sys.argv[1:])
