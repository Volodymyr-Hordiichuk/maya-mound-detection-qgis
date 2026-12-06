# -*- coding: utf-8 -*-
"""
Tile grid over an area in Web Mercator (EPSG:3857).

The tile frame comes from the model card (e.g. 600 x 450 true ground meters
rendered at 1024 x 768 px). Pixels may be non-square (e.g. 500 x 300 m at
1024 x 768 px = 0.488 x 0.391 m), so the horizontal and vertical pixel sizes
are kept separately. Web Mercator stretches distances by 1 / cos(latitude),
so the Mercator pixel sizes are scaled by that factor.
Tiles overlap so that objects on tile borders are seen whole at least once.
For a polygon area of interest only some tiles are used (select()); the
others are never rendered or processed.
"""

import math


class TileGrid:

    def __init__(self, extent, centre_lat, card, overlap):
        """
        extent: (xmin, ymin, xmax, ymax) in EPSG:3857
        """
        spec = card["input"]
        self.tile_w = int(spec["tile_width_px"])
        self.tile_h = int(spec["tile_height_px"])

        # True ground meters per pixel, horizontally and vertically
        self.ground_px_x = spec["ground_width_m"] / self.tile_w
        self.ground_px_y = spec["ground_height_m"] / self.tile_h
        # The same in Web Mercator units
        scale = 1.0 / math.cos(math.radians(centre_lat))
        self.pixel_x = self.ground_px_x * scale
        self.pixel_y = self.ground_px_y * scale

        xmin, ymin, xmax, ymax = extent
        self.extent = tuple(extent)
        self.xmin, self.ymax = xmin, ymax

        # Area size in pixels (output rasters cover exactly this)
        # (tolerance: an extent of exactly n pixels must not round up to n + 1)
        self.width = max(1, int(math.ceil((xmax - xmin) / self.pixel_x - 1e-6)))
        self.height = max(1, int(math.ceil((ymax - ymin) / self.pixel_y - 1e-6)))

        self.stride_x = max(1, int(round(self.tile_w * (1.0 - overlap))))
        self.stride_y = max(1, int(round(self.tile_h * (1.0 - overlap))))

        def count(size, tile, stride):
            if size <= tile:
                return 1
            return int(math.ceil((size - tile) / stride)) + 1

        self.cols = count(self.width, self.tile_w, self.stride_x)
        self.rows = count(self.height, self.tile_h, self.stride_y)

        # The tiles may reach a bit beyond the area; the mosaic covers them
        self.mosaic_w = (self.cols - 1) * self.stride_x + self.tile_w
        self.mosaic_h = (self.rows - 1) * self.stride_y + self.tile_h

        self.selected = None      # None = all tiles, else set of indices

    def __len__(self):
        if self.selected is not None:
            return len(self.selected)
        return self.rows * self.cols

    @property
    def total(self):
        return self.rows * self.cols

    def select(self, indices):
        """Use only these tiles (e.g. those whose centre is in a polygon)."""
        self.selected = None if indices is None else set(indices)

    @property
    def square_pixels(self):
        return abs(self.ground_px_x - self.ground_px_y) <= 1e-3 * self.ground_px_x

    def tiles(self):
        """Yield (index, col_px, row_px, (xmin, ymin, xmax, ymax)) of the
        tiles in use."""
        for tile in self.all_tiles():
            if self.selected is None or tile[0] in self.selected:
                yield tile

    def all_tiles(self):
        """Yield every tile of the grid, selected or not."""
        index = 0
        for row in range(self.rows):
            for col in range(self.cols):
                x0 = col * self.stride_x
                y0 = row * self.stride_y
                xmin = self.xmin + x0 * self.pixel_x
                ymax = self.ymax - y0 * self.pixel_y
                extent = (
                    xmin,
                    ymax - self.tile_h * self.pixel_y,
                    xmin + self.tile_w * self.pixel_x,
                    ymax,
                )
                yield index, x0, y0, extent
                index += 1

    def full_extent(self):
        """Extent covered by all tiles of the grid (the last row / column
        can reach past the area). A grid built on this extent has the same
        tiles, so whole tiles end up in the outputs."""
        return (
            self.xmin,
            self.ymax - self.mosaic_h * self.pixel_y,
            self.xmin + self.mosaic_w * self.pixel_x,
            self.ymax,
        )

    def centres(self):
        """Centres of all tiles (numpy arrays, same order as all_tiles)."""
        import numpy as np
        cx = self.xmin + (np.arange(self.cols) * self.stride_x
                          + self.tile_w / 2) * self.pixel_x
        cy = self.ymax - (np.arange(self.rows) * self.stride_y
                          + self.tile_h / 2) * self.pixel_y
        x, y = np.meshgrid(cx, cy)
        return x.ravel(), y.ravel()

    def processed_area_km2(self):
        """Area of the union of the tiles in use, computed on the tile
        edges only (no full-size pixel mask, so it is cheap for huge areas)."""
        import numpy as np
        if self.selected is None:
            return self.area_km2()
        index = np.fromiter(self.selected, dtype=np.int64)
        rows, cols = index // self.cols, index % self.cols
        x0 = np.minimum(cols * self.stride_x, self.width)
        x1 = np.minimum(x0 + self.tile_w, self.width)
        y0 = np.minimum(rows * self.stride_y, self.height)
        y1 = np.minimum(y0 + self.tile_h, self.height)
        xs = np.unique(np.concatenate([x0, x1]))
        ys = np.unique(np.concatenate([y0, y1]))
        covered = np.zeros((len(ys) - 1, len(xs) - 1), bool)
        for a, b, c, d in zip(np.searchsorted(xs, x0), np.searchsorted(xs, x1),
                              np.searchsorted(ys, y0), np.searchsorted(ys, y1)):
            covered[c:d, a:b] = True
        pixels = (np.diff(ys)[:, None] * np.diff(xs)[None, :] * covered).sum()
        return pixels * self.pixel_area_m2() / 1e6

    def footprint(self):
        """Boolean mask (area grid) of the pixels covered by the tiles in
        use - the area that is actually processed."""
        import numpy as np
        mask = np.zeros((self.height, self.width), bool)
        for _, x0, y0, _ in self.tiles():
            mask[y0:y0 + self.tile_h, x0:x0 + self.tile_w] = True
        return mask

    def geotransform(self):
        # GDAL geotransform of the output rasters (area, not mosaic)
        return (self.xmin, self.pixel_x, 0.0, self.ymax, 0.0, -self.pixel_y)

    def ground_size_m(self):
        """Area width and height in true ground meters."""
        return self.width * self.ground_px_x, self.height * self.ground_px_y

    def pixel_area_m2(self):
        return self.ground_px_x * self.ground_px_y

    def pixel_text(self):
        if self.square_pixels:
            return f"{self.ground_px_x:.3f} m/px"
        return f"{self.ground_px_x:.3f} x {self.ground_px_y:.3f} m/px"

    def area_km2(self):
        return self.width * self.height * self.pixel_area_m2() / 1e6
