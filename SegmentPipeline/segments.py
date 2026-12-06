# -*- coding: utf-8 -*-
"""
Segment pipeline - everything that does not need QGIS:
  Grid            one tile grid for the whole AOI (EPSG:3857)
  make_segments   quadtree split of the AOI into equal segments (~100 km2)
  segment_tiles   the tiles a segment processes (its rectangle + halo)
  load / save     segments.csv (status of every segment, atomic save)
  stitch          tiles' probability maps -> probability of a window
  segment_mounds  stitched block by block -> mask -> mound polygons
  save_mounds     write them to mounds.gpkg (replacing the segment's old rows)
Why it works like this: docs/SEGMENT_PIPELINE_REVIEW.md
"""

import csv
import math
import os

import numpy as np
import shapely
from osgeo import gdal, ogr, osr
from scipy import ndimage

gdal.UseExceptions()
ogr.UseExceptions()

R = 6378137.0                      # Web Mercator sphere radius
FIELDS = ["id", "xmin", "ymin", "xmax", "ymax", "folder", "status",
          "tiles", "blank", "mounds"]


def latitude(y):
    """Latitude (degrees) of a Web Mercator y."""
    return math.degrees(math.atan(math.sinh(y / R)))


# ---------------------------------------------------------------- tile grid

class Grid:
    """Tiles of tile_px pixels = tile_m true metres, overlapping. Tile
    (row, col) covers the pixels [col*sx, col*sx + tile_w) x
    [row*sy, row*sy + tile_h), counted from the origin (top-left)."""

    def __init__(self, origin, centre_lat, tile_px, tile_m, overlap):
        self.x0, self.y0 = origin
        self.tile_w, self.tile_h = tile_px
        scale = 1.0 / math.cos(math.radians(centre_lat))   # Mercator stretch
        self.scale = scale
        self.px = tile_m[0] / self.tile_w * scale           # Mercator m / pixel
        self.py = tile_m[1] / self.tile_h * scale
        self.sx = max(1, round(self.tile_w * (1 - overlap)))
        self.sy = max(1, round(self.tile_h * (1 - overlap)))

    def extent(self, row, col):
        xmin = self.x0 + col * self.sx * self.px
        ymax = self.y0 - row * self.sy * self.py
        return (xmin, ymax - self.tile_h * self.py,
                xmin + self.tile_w * self.px, ymax)

    def _ranges(self, rect):
        """Rows r0..r1 and columns c0..c1 (end excluded) of the tiles touching a rectangle."""
        xmin, ymin, xmax, ymax = rect
        dx, dy = self.sx * self.px, self.sy * self.py
        tw, th = self.tile_w * self.px, self.tile_h * self.py
        c0 = max(0, math.floor((xmin - self.x0 - tw) / dx) + 1)
        c1 = math.ceil((xmax - self.x0) / dx)
        r0 = max(0, math.floor((self.y0 - ymax - th) / dy) + 1)
        r1 = math.ceil((self.y0 - ymin) / dy)
        return r0, r1, c0, c1

    def _boxes(self, rows, cols):
        left, top = self.x0 + cols * self.sx * self.px, self.y0 - rows * self.sy * self.py
        return shapely.box(left, top - self.tile_h * self.py, left + self.tile_w * self.px, top)

    def tiles_touching(self, rect, polygon):
        """[(row, col)] of the tiles that touch the rectangle and the polygon."""
        r0, r1, c0, c1 = self._ranges(rect)
        if c0 >= c1 or r0 >= r1:
            return []
        rows, cols = (a.ravel() for a in np.mgrid[r0:r1, c0:c1])
        keep = shapely.intersects(polygon, self._boxes(rows, cols))
        return list(zip(rows[keep].tolist(), cols[keep].tolist()))

    def count_tiles(self, polygon):
        """(tiles touching the polygon, all tiles of its bounding box) - row by
        row, so a whole country needs little RAM."""
        r0, r1, c0, c1 = self._ranges(polygon.bounds)
        cols = np.arange(c0, c1)
        inside = sum(int(shapely.intersects(polygon, self._boxes(np.full_like(cols, r), cols)).sum())
                     for r in range(r0, r1))
        return inside, max(0, r1 - r0) * max(0, c1 - c0)

    def window(self, rect):
        """Pixel bounds (a, b, c, d) = columns a..b, rows c..d of a rectangle."""
        return (round((rect[0] - self.x0) / self.px), round((rect[2] - self.x0) / self.px),
                round((self.y0 - rect[3]) / self.py), round((self.y0 - rect[1]) / self.py))


def tile_name(row, col):
    return f"r{row:05d}_c{col:05d}"


# ---------------------------------------------------------------- segments

def make_segments(polygon, grid, segment_km2):
    """Quadtree: start with one square over the whole AOI, split every square
    that touches the polygon into 4, until a square is ~segment_km2.
    Squares outside the polygon are dropped. Returns the leaves (Z order)."""
    leaf = math.sqrt(segment_km2 * 1e6) * grid.scale        # side in Mercator m
    xmin, ymin, xmax, ymax = polygon.bounds
    levels = max(0, math.ceil(math.log2(max(xmax - xmin, ymax - ymin) / leaf)))
    leaves = []

    def split(x, y, size):
        if not polygon.intersects(shapely.box(x, y - size, x + size, y)):
            return
        if size <= leaf * 1.001:
            leaves.append((x, y - size, x + size, y))
            return
        half = size / 2
        for dx, dy in ((0, 0), (half, 0), (0, half), (half, half)):
            split(x + dx, y - dy, half)

    split(grid.x0, grid.y0, leaf * 2 ** levels)
    return [{"id": i, "xmin": f"{r[0]:.3f}", "ymin": f"{r[1]:.3f}",
             "xmax": f"{r[2]:.3f}", "ymax": f"{r[3]:.3f}",
             "folder": os.path.join("work", f"seg_{i:05d}"), "status": "pending",
             "tiles": "", "blank": "", "mounds": ""}
            for i, r in enumerate(leaves, start=1)]


def rect_of(row):
    return tuple(float(row[k]) for k in ("xmin", "ymin", "xmax", "ymax"))


def expand(rect, margin):
    return (rect[0] - margin, rect[1] - margin, rect[2] + margin, rect[3] + margin)


def segment_tiles(grid, row, polygon, halo):
    """Tiles of a segment: all grid tiles touching its rectangle + halo (and
    the AOI). Inside that window the stitched probability is then exactly
    the same as if the whole AOI were stitched at once."""
    return grid.tiles_touching(expand(rect_of(row), halo), polygon)


def load_segments(path):
    with open(path, newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def save_segments(path, rows):
    """Write to a temporary file, then rename: a crash never leaves a
    half-written segments.csv."""
    temporary = path + ".tmp"
    with open(temporary, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)


# ---------------------------------------------------------------- stitching

def tile_weights(height, width):
    """Tent window, the same as Maya Mound Detector (core/raster.py)."""
    wy = 1.0 - np.abs(2.0 * (np.arange(height) + 0.5) / height - 1.0)
    wx = 1.0 - np.abs(2.0 * (np.arange(width) + 0.5) / width - 1.0)
    return np.maximum(np.outer(wy, wx), 1e-3).astype(np.float32)


def stitch(grid, tiles, window, probs_dir):
    """Weighted average of the tiles' probability maps over the window
    (overlaps: the tile whose centre is nearer counts more). Several
    basemaps (subfolders of probs_dir): per-pixel maximum.
    Tile files: probs_dir/<basemap>/<tile name>.npy, uint8 0..255."""
    a, b, c, d = window
    tent = tile_weights(grid.tile_h, grid.tile_w)
    best = np.zeros((d - c, b - a), np.float32)
    basemaps = sorted(e.path for e in os.scandir(probs_dir) if e.is_dir())
    for basemap in basemaps:
        total = np.zeros((d - c, b - a), np.float32)
        weight = np.zeros((d - c, b - a), np.float32)
        for row, col in tiles:
            # overlap of the tile with the window, in window pixels
            x0, y0 = col * grid.sx - a, row * grid.sy - c
            l, r = max(x0, 0), min(x0 + grid.tile_w, b - a)
            t, u = max(y0, 0), min(y0 + grid.tile_h, d - c)
            if l >= r or t >= u:
                continue
            path = os.path.join(basemap, tile_name(row, col) + ".npy")
            if not os.path.exists(path):
                continue                              # blank tile (no imagery)
            p = np.load(path)[t - y0:u - y0, l - x0:r - x0].astype(np.float32) / 255
            w = tent[t - y0:u - y0, l - x0:r - x0]
            total[t:u, l:r] += p * w
            weight[t:u, l:r] += w
        np.divide(total, weight, out=total, where=weight > 0)
        np.maximum(best, total, out=best)
    return best


# ---------------------------------------------------------------- polygons

def segment_mounds(grid, tiles, window, rect, aoi, probs_dir, threshold, block=4096):
    """[(wkb, area_m2)] of the mounds that belong to this segment (all sizes;
    area_m2 is saved, so small ones can be filtered later in QGIS).

    The window is stitched in blocks of `block` pixels (RAM: a few blocks,
    whatever the segment size); each block gets 2 extra pixels so the 3x3
    opening (removes 1-pixel noise) is exact. The 1-byte mask of the whole
    window is polygonized at once, so no mound is cut at a block border.
    A mound belongs to the segment that holds its centroid, and must lie
    in the AOI polygon."""
    a, b, c, d = window
    raster = gdal.GetDriverByName("MEM").Create("", b - a, d - c, 1, gdal.GDT_Byte)
    raster.SetGeoTransform((grid.x0 + a * grid.px, grid.px, 0,
                            grid.y0 - c * grid.py, 0, -grid.py))
    band = raster.GetRasterBand(1)
    margin = 2
    for top in range(c, d, block):
        for left in range(a, b, block):
            bottom, right = min(top + block, d), min(left + block, b)
            area = (max(left - margin, a), min(right + margin, b),
                    max(top - margin, c), min(bottom + margin, d))
            probability = stitch(grid, tiles, area, probs_dir)
            mask = ndimage.binary_opening(probability > threshold,
                                          structure=np.ones((3, 3), bool))
            mask = mask[top - area[2]:bottom - area[2], left - area[0]:right - area[0]]
            band.WriteArray(mask.astype(np.uint8), left - a, top - c)

    memory = ogr.GetDriverByName("MEM").CreateDataSource("")
    pieces = memory.CreateLayer("pieces", None, ogr.wkbPolygon)
    pieces.CreateField(ogr.FieldDefn("value", ogr.OFTInteger))
    gdal.Polygonize(band, band, pieces, 0, ["8CONNECTED=8"])

    xmin, ymin, xmax, ymax = rect
    mounds = []
    for piece in pieces:
        # outer ring only = holes filled
        geometry = ogr.Geometry(ogr.wkbPolygon)
        geometry.AddGeometry(piece.GetGeometryRef().GetGeometryRef(0))
        centre = geometry.Centroid()
        x, y = centre.GetX(), centre.GetY()
        if not (xmin <= x < xmax and ymin < y <= ymax):
            continue                                  # the neighbour's mound
        if not shapely.contains_xy(aoi, x, y):
            continue                                  # outside the AOI
        # EPSG:3857 area -> true m2 (scale factor cos^2 of the latitude)
        area_m2 = geometry.GetArea() * math.cos(math.radians(latitude(y))) ** 2
        mounds.append((geometry.ExportToWkb(), area_m2))
    return mounds


def save_mounds(gpkg, segment_id, mounds):
    """Replace the mounds of this segment in mounds.gpkg (a redone segment
    never creates duplicates)."""
    if os.path.exists(gpkg):
        source = ogr.Open(gpkg, 1)
        layer = source.GetLayerByName("mounds")
    else:
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(3857)
        source = ogr.GetDriverByName("GPKG").CreateDataSource(gpkg)
        layer = source.CreateLayer("mounds", srs, ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn("segment", ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn("area_m2", ogr.OFTReal))
    source.StartTransaction()
    source.ExecuteSQL(f"DELETE FROM mounds WHERE segment = {int(segment_id)}")
    for wkb, area in mounds:
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetGeometry(ogr.CreateGeometryFromWkb(wkb))
        feature.SetField("segment", int(segment_id))
        feature.SetField("area_m2", round(area, 1))
        layer.CreateFeature(feature)
    source.CommitTransaction()
    source = None
