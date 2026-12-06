# -*- coding: utf-8 -*-
"""
Raster steps after inference: stitching tiles, GeoTIFF output, clean-up of
the binary mask, polygonising and rasterising ground truth.
Uses only numpy, scipy and GDAL (all bundled with QGIS).
"""

import math
import os

import numpy as np
from osgeo import gdal, ogr, osr
from scipy import ndimage

gdal.UseExceptions()
ogr.UseExceptions()

EIGHT_CONNECTED = np.ones((3, 3), dtype=bool)


def web_mercator():
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    return srs


def memory_vector_driver():
    # GDAL >= 3.11 calls it "MEM", older versions "Memory"
    return ogr.GetDriverByName("MEM") or ogr.GetDriverByName("Memory")


# ============================================================
# STITCHING
# ============================================================

def tile_weights(height, width):
    """Tent window: 1 in the tile centre, small at the edges, so the
    centre of the overlapping tile wins where tiles overlap."""
    wy = 1.0 - np.abs(2.0 * (np.arange(height) + 0.5) / height - 1.0)
    wx = 1.0 - np.abs(2.0 * (np.arange(width) + 0.5) / width - 1.0)
    return np.maximum(np.outer(wy, wx), 1e-3).astype(np.float32)


class Mosaic:

    def __init__(self, grid):
        self.grid = grid
        self.sum = np.zeros((grid.mosaic_h, grid.mosaic_w), np.float32)
        self.weight = np.zeros((grid.mosaic_h, grid.mosaic_w), np.float32)
        self.window = tile_weights(grid.tile_h, grid.tile_w)

    def add(self, probability, x0, y0):
        h, w = probability.shape
        window = self.window[:h, :w]
        self.sum[y0:y0 + h, x0:x0 + w] += probability * window
        self.weight[y0:y0 + h, x0:x0 + w] += window

    def coverage(self):
        # Pixels of the area covered by at least one (non-blank) tile
        h, w = self.grid.height, self.grid.width
        return self.weight[:h, :w] > 0

    def result(self):
        # Crop the mosaic to the selected area
        h, w = self.grid.height, self.grid.width
        total = self.weight[:h, :w]
        with np.errstate(invalid="ignore", divide="ignore"):
            probability = np.where(total > 0, self.sum[:h, :w] / total, 0.0)
        return probability.astype(np.float32)


# ============================================================
# GEOTIFF
# ============================================================

def write_geotiff(path, array, geotransform, data_type, nodata=None):
    height, width = array.shape
    dataset = gdal.GetDriverByName("GTiff").Create(
        path, width, height, 1, data_type,
        options=["COMPRESS=DEFLATE", "TILED=YES"]
    )
    dataset.SetGeoTransform(geotransform)
    dataset.SetProjection(web_mercator().ExportToWkt())
    band = dataset.GetRasterBand(1)
    if nodata is not None:
        band.SetNoDataValue(nodata)
    band.WriteArray(array)
    dataset.FlushCache()
    dataset = None


# ============================================================
# MASK CLEAN-UP + OBJECTS
# ============================================================

def clean_mask(mask, min_pixels):
    """
    Binary mask -> objects: opening (removes 1-pixel noise), fill holes,
    drop objects smaller than min_pixels.
    Returns (labels, number_of_objects).
    """
    mask = ndimage.binary_opening(mask, structure=EIGHT_CONNECTED)
    mask = ndimage.binary_fill_holes(mask)

    labels, count = ndimage.label(mask, structure=EIGHT_CONNECTED)
    if count == 0:
        return labels, 0

    sizes = np.bincount(labels.ravel())
    keep = sizes >= min_pixels
    keep[0] = False
    # Renumber the kept objects 1..n
    new_ids = np.zeros(len(sizes), np.int32)
    new_ids[keep] = np.arange(1, keep.sum() + 1)
    return new_ids[labels], int(keep.sum())


def fuse(probabilities, coverages, threshold, method):
    """
    Combine the probability maps of several imagery layers.

    max  - a pixel is a mound if ANY layer is above the threshold
           (a mound visible on only one basemap is kept)
    vote - a mound needs at least 2 layers above the threshold
    mean - average over the layers that cover the pixel

    Returns (combined probability, binary mask).
    """
    stack_max = np.zeros_like(probabilities[0], dtype=np.float32)
    total = np.zeros_like(stack_max)
    count = np.zeros(stack_max.shape, np.int16)
    votes = np.zeros(stack_max.shape, np.int16)
    for probability, covered in zip(probabilities, coverages):
        p = probability.astype(np.float32)
        np.maximum(stack_max, p, out=stack_max)
        total += np.where(covered, p, 0.0)
        count += covered
        votes += p > threshold

    if method == "mean":
        combined = np.where(count > 0, total / np.maximum(count, 1), 0.0)
        return combined.astype(np.float32), combined > threshold
    if method == "vote":
        needed = min(2, len(probabilities))
        return stack_max, votes >= needed
    return stack_max, stack_max > threshold


def layer_support(labels, count, probabilities, threshold):
    """Per object: indices of the layers whose probability inside the
    object exceeds the threshold somewhere."""
    if count == 0:
        return {}
    index = np.arange(1, count + 1)
    peaks = [ndimage.maximum(p.astype(np.float32), labels, index)
             for p in probabilities]
    return {
        int(i): [k for k, peak in enumerate(peaks) if peak[n] > threshold]
        for n, i in enumerate(index)
    }


def add_layer_fields(gpkg_path, layer_name, support, names):
    """Fields n_layers and layers: which imagery layers saw each object."""
    source = ogr.Open(gpkg_path, 1)
    layer = source.GetLayerByName(layer_name)
    layer.CreateField(ogr.FieldDefn("n_layers", ogr.OFTInteger))
    layer.CreateField(ogr.FieldDefn("layers", ogr.OFTString))
    layer.StartTransaction()
    for feature in layer:
        seen = support.get(feature.GetField("id"), [])
        feature.SetField("n_layers", len(seen))
        feature.SetField("layers", ", ".join(names[k] for k in seen))
        layer.SetFeature(feature)
    layer.CommitTransaction()
    source = None


def object_statistics(labels, count, probability):
    """Per object: pixel count, mean and max probability."""
    if count == 0:
        return {}
    index = np.arange(1, count + 1)
    pixels = ndimage.sum(np.ones_like(labels), labels, index)
    mean = ndimage.mean(probability, labels, index)
    peak = ndimage.maximum(probability, labels, index)
    return {
        int(i): (int(p), float(m), float(x))
        for i, p, m, x in zip(index, pixels, mean, peak)
    }


def polygonize(labels, count, probability, geotransform, centre_lat,
               gpkg_path, layer_name):
    """
    Write one polygon per object into a GeoPackage layer (EPSG:3857)
    with attributes id, area_m2, diameter_m, mean_prob, max_prob.
    Returns the list of (id, wkb) for evaluation.
    """
    height, width = labels.shape
    raster = gdal.GetDriverByName("MEM").Create(
        "", width, height, 1, gdal.GDT_Int32
    )
    raster.SetGeoTransform(geotransform)
    raster.SetProjection(web_mercator().ExportToWkt())
    band = raster.GetRasterBand(1)
    band.WriteArray(labels.astype(np.int32))

    driver = ogr.GetDriverByName("GPKG")
    source = driver.Open(gpkg_path, 1) if os.path.exists(gpkg_path) else \
        driver.CreateDataSource(gpkg_path)
    if source.GetLayerByName(layer_name) is not None:
        source.DeleteLayer(layer_name)
    layer = source.CreateLayer(
        layer_name, web_mercator(), ogr.wkbPolygon
    )
    for name, kind in (("id", ogr.OFTInteger), ("area_m2", ogr.OFTReal),
                       ("diameter_m", ogr.OFTReal),
                       ("mean_prob", ogr.OFTReal),
                       ("max_prob", ogr.OFTReal)):
        layer.CreateField(ogr.FieldDefn(name, kind))

    # Mask band = the label band itself: 0 (background) is skipped
    # No objects: keep the empty layer (with its fields) and stop here.
    # Polygonize on an empty raster leaves a transaction open, which would
    # make the attribute update below fail.
    if count == 0:
        source = None
        raster = None
        return []

    gdal.Polygonize(band, band, layer, 0, ["8CONNECTED=8"])

    # Web Mercator area -> true ground area
    true_factor = math.cos(math.radians(centre_lat)) ** 2
    stats = object_statistics(labels, count, probability)
    result = []

    layer.StartTransaction()
    for feature in layer:
        object_id = feature.GetField("id")
        geometry = feature.GetGeometryRef()
        area = geometry.GetArea() * true_factor
        _, mean, peak = stats.get(object_id, (0, 0.0, 0.0))
        feature.SetField("area_m2", round(area, 1))
        feature.SetField("diameter_m", round(2 * math.sqrt(area / math.pi), 1))
        feature.SetField("mean_prob", round(mean, 3))
        feature.SetField("max_prob", round(peak, 3))
        layer.SetFeature(feature)
        result.append((object_id, geometry.ExportToWkb()))
    layer.CommitTransaction()

    source = None
    raster = None
    return result


def rasterize(wkb_list, width, height, geotransform):
    """Burn polygons (WKB, EPSG:3857) into a 0/1 uint8 grid."""
    raster = gdal.GetDriverByName("MEM").Create(
        "", width, height, 1, gdal.GDT_Byte
    )
    raster.SetGeoTransform(geotransform)
    raster.SetProjection(web_mercator().ExportToWkt())

    source = memory_vector_driver().CreateDataSource("gt")
    layer = source.CreateLayer("gt", web_mercator(), ogr.wkbPolygon)
    for wkb in wkb_list:
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetGeometry(ogr.CreateGeometryFromWkb(bytes(wkb)))
        layer.CreateFeature(feature)

    gdal.RasterizeLayer(raster, [1], layer, burn_values=[1])
    array = raster.GetRasterBand(1).ReadAsArray().astype(np.uint8)
    source = None
    raster = None
    return array

