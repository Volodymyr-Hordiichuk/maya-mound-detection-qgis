# Maya mound detection in QGIS

QGIS plugins that find Maya archaeological objects (mounds) in satellite map layers with a
segmentation neural network (FCN-ResNet50).

| Folder | What it is |
|---|---|
| `MayaMoundDetector/` | QGIS plugin: detection in a rectangle or polygon (up to tens of km²) → probability map + object polygons; validation against ground-truth polygons. Contains the network (`models/fcn_resnet50_full_20261025/`) and the model process (`worker/`). |
| `MoundReview/` | QGIS plugin: review detections one by one as mound / not a mound / unsure. |
| `SegmentPipeline/` | QGIS plugin: detection in a large polygon (a coast, a whole country) segment by segment; resumable. Uses the network from `MayaMoundDetector/`. |
| `Dataset/` | Training data: `DATA/X` images (`site<N>_<k>.jpg`, site N, date k), `DATA/Y` masks (`site_<N>.png`), `My Places.kmz` site points. |
| `requirements.txt` | Packages for the Python that runs the network. |

## Requirements

- QGIS 3.28 or newer.
- A separate Python 3.10–3.13 with PyTorch (QGIS's own Python has no PyTorch). An NVIDIA GPU is
  strongly recommended; the CPU works but is slow.
- Internet access (map tiles are downloaded during a run).

## Installation

1. **Get the repository** (`git clone https://github.com/<user>/<repo>.git` or *Code → Download ZIP*).
   The network weights are included: `MayaMoundDetector/models/fcn_resnet50_full_20261025/best_model.pt`
   (66 MB, stored in 16-bit floats and converted to 32-bit when loaded).

2. **Python with PyTorch** (pick `cu126` or `cu128` to match the CUDA version shown by `nvidia-smi`):
   ```
   python -m venv C:\mounds\venv
   C:\mounds\venv\Scripts\pip install torch torchvision --index-url https://download.pytorch.org/whl/cu126
   C:\mounds\venv\Scripts\pip install -r requirements.txt
   C:\mounds\venv\Scripts\python -c "import torch; print(torch.cuda.is_available())"
   ```

3. **Plugins:** copy `MayaMoundDetector`, `MoundReview` and `SegmentPipeline` into the QGIS plugin folder
   - Windows: `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins`
   - Linux: `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins`
   - macOS: `~/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins`

   Restart QGIS and enable the three plugins in *Plugins → Manage and Install Plugins → Installed*.
   Segment Pipeline needs Maya Mound Detector next to it (it uses its network).

4. **Settings:** in the Maya Mound Detector and Segment Pipeline panels set *Python with PyTorch* to the
   `python.exe` from step 2 (e.g. `C:\mounds\venv\Scripts\python.exe`).

5. **Map layers:** add satellite layers as XYZ tiles (*Browser → XYZ Tiles → New Connection*) or with
   the QuickMapServices plugin, e.g. Google Satellite `https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}`.
   For Esri World Imagery set the maximum zoom to 18.

**Check:** open Maya Mound Detector (*Raster → Maya Mound Detector*), tick a satellite layer, draw a
rectangle of about 1 km² and press *Run*. After a few seconds (GPU) a layer group with the probability
map and the detected objects is added.

## Usage

- **Maya Mound Detector** (*Raster* menu): choose mode, imagery layers, threshold and area
  (rectangle, map extent, drawn polygon or polygon layer) → *Run*. Results: `results.gpkg`,
  `probability.tif`, `report.txt` (validation) in the output folder.
- **Mound Review** (*Vector* menu): pick the detection layer → *Next unreviewed* (N) → mark
  *Mound* (1), *Not a mound* (2), *Unsure* (3), *Clear* (0). Marks are saved in the layer
  (`review`, `reviewed_at`).
- **Segment Pipeline** (*Raster* menu): choose the area polygon layer, imagery layers, output folder,
  segment size → *Run / continue*. *Stop* stops it; *Run / continue* with the same folder resumes.
  Result: `mounds.gpkg`; progress and problems in `pipeline.log`. Without the QGIS window:
  ```
  python-qgis-ltr.bat SegmentPipeline\pipeline.py project.qgz settings.json
  ```
  (`settings.json` is written to the output folder by the plugin at every start.)
