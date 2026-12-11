# VolCalc — LiDAR / DEM volume estimation

Draw (or import) a perimeter around a stockpile or pit, choose a base surface, and get cut / fill / net volume.
It works the same on LAS/LAZ point clouds and GeoTIFF DEMs. It also produces PDF site reports and exports to DXF, KML, Shapefile and GeoPackage.

## Install

```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[all]"                                    # engine + GUI + reports + CAD/GIS exports
volcalc gui                                                # or: python -m volcalc gui path/to/cloud.laz
```

**Windows on ARM (Snapdragon) or an ARM64 Python:** `lazrs` (LAZ support) and VTK (3D view) have no ARM64 builds, so pip tries to compile them and fails with `link.exe not found`.
Use the **x64** Python installer from python.org instead; it runs on ARM PCs through emulation. To check which one you have, run `python -c "import platform; print(platform.machine())"`, which should print `AMD64`.

On Windows, if `rasterio` gives you trouble in a plain venv, install it from conda-forge first (`conda install -c conda-forge rasterio pyproj`) and then run the pip line.
You can also use the ArcGIS Pro Python environment (clone it first).

## GUI workflow

1. **File ▸ Open Point Cloud / DEM…** (`Ctrl+Shift+O`; `.las`, `.laz`, `.tif`). For point clouds you choose grid cell size, cell statistic and class filter. Noise classes 7 and 18 are excluded by default.
2. **New Volume** (`N`). Click vertices on the map. To finish, double-click, right-click or press **Enter**. **Backspace** undoes the last vertex and **Esc** cancels.
   The volume computes as soon as the polygon closes.
3. **Settings…** (`Ctrl+E` or double-click a volume) opens the Volume Settings dialog:
   - **Base Surface**: Triangulated (Default), Fit Plane, Align with Average / Lowest / Highest point, Custom Altitude.
   - **Display**: vertex/line colour and size, base and terrain colour and shader. Terrain above the base shows in the terrain colour (red), and the base, where it sits above the terrain, shows in the base colour (green).
   - **Advanced**: densified-perimeter base, vertex-Z search radius, polygon-Z vertices, void filling, σz uncertainty, vertical-unit override.
4. **Edit a perimeter** (selected volume, 2D map):
   - drag a vertex to move it
   - drag the hollow handle in the middle of an edge, or double-click the edge, to insert a vertex
   - right-click a vertex (or Ctrl+click it) to delete it

   The volume recomputes when you release. **Edit ▸ Undo / Redo** (`Ctrl+Z` / `Ctrl+Y`) covers every change to volumes: drawing, vertex edits, renames, settings, visibility, duplicate, delete and import. While drawing, `Ctrl+Z` removes the last point.
5. The **3D View** tab shows the point cloud (or DEM) with the cut/fill surfaces.
   - You can draw volumes there too. Click **Draw Volume** (or **New Volume** while on the 3D tab), then click points on the surface. Double-click, right-click or press Enter to finish. Dragging still rotates the view.
   - The camera always stays upright. **Lock tilt** (on by default) holds the viewing angle, so dragging only spins around the scene. Set the angle in the **Tilt** box, use **Top** for a straight-down view, or untick the box to tilt freely.
6. **Volume ▸ Compare all base methods** shows a table of the net volume for every base method, with both vertex and densified perimeters.
7. **File ▸ Create PDF Report** (`Ctrl+P`): a site report with the title, site, client, survey date, who prepared it, an optional logo and notes. It contains:
   - a volume summary table with totals and an overview map
   - optionally, a page per volume with a cut/fill map, a 3D view, the results and the diagnostics
   - a short method statement

   The report details are saved with the project, and "prepared by", organization and logo carry over to new projects.
8. **File ▸ Export Perimeters & Contours** (`Ctrl+Shift+E`):
   - **DXF** for CAD: 3D perimeters draped on the terrain, labels with volumes, and contours at their elevation (index contours on their own layer)
   - **KML** for Google Earth, with volumes in each balloon
   - **Shapefile**, **GeoPackage** or **GeoJSON**: polygons with volume attributes and, optionally, contours at the interval you choose

   **File ▸ Export** also writes CSV, GeoJSON with settings (re-importable), a JSON report and a cut/fill GeoTIFF.
9. **Rename** a volume by pressing `F2`, clicking the name of the selected volume, using the right-click menu, or editing the **Name** field in Settings. Names are kept unique automatically. The right-click menu also has Settings, Compute, Zoom to, Duplicate (`Ctrl+D`) and Delete.
10. **Select several volumes** with `Ctrl`+click, `Shift`+click or `Ctrl+A`. The results panel then shows their combined net volume, and Delete, Compute and Zoom act on all of them (one undo step for a multiple delete). Right-click ▸ **Export selected**, or **Volume ▸ Export Selected Volumes**, writes a PDF report, CSV, GeoJSON, JSON or DXF/KML/SHP/GPKG for just those volumes.

### Accuracy assessment (GCPs / checkpoints)

**Tools ▸ Accuracy Assessment** (`Ctrl+Shift+A`) tests the active site's surface against surveyed points, vertically and horizontally, following the ASPRS Positional Accuracy Standards for Digital Geospatial Data, Edition 2, Version 2 (2024).

1. **Load points.** Use a CSV/TXT in P,N,E,Z,D order (the usual survey export) or P,E,N,Z,D; a header row is recognised. Without a header, VolCalc picks the order that puts the points on the surface. If the points are in another coordinate system (e.g. `EPSG:4326` or a state plane), give it and they are reprojected. Elevation units can differ from the surface's.
2. **Mark control points.** Points used as control in processing go in the **Role** column as **Control**: they are listed but not counted, since checkpoints must be independent. Descriptions containing "GCP" or "control" are set automatically. Points in vegetation go in the **Cover** column as **Vegetated**, and are reported as VVA, separately from open-terrain NVA.
3. **Vertical** residuals (surface − survey) are immediate. Points on steep ground (over 10% measured over about 1 m), in a gap-filled void or outside the surface are flagged.
4. **Horizontal:** each target is shown in a zoomed view on a hillshade, LiDAR intensity or orthophoto backdrop (**Orthophoto…** loads a GeoTIFF; it is reprojected if needed).
   - Click the target. With **Snap to target**, VolCalc moves the click to the target's centre: the centroid of a bright square or disc, or the crossing point of a checkerboard. **Target** and its width (default 0.6 m) set what to look for.
   - **Find all** searches near every unmarked point automatically. Check each find; click again to correct one.
   - Snapping needs the target to be at least about 6 pixels wide. If it finds no clear target, the mark stays where you clicked.
5. **Results** show RMSEx, RMSEy, RMSEH = √(RMSEx² + RMSEy²), RMSEz, and RMSEV for NVA and VVA, plus RMSE3D = √(RMSEx² + RMSEy² + RMSEz²), with means and standard deviations. When you enter the survey accuracy, each RMSE is shown both from the residuals alone and with the survey accuracy included. The window also shows the report statement worded as ASPRS Edition 2 asks for it (**Copy statement**).
   - **Settings…** adds the checkpoint survey's own accuracy in quadrature, as Edition 2 requires.
   - Setting a target accuracy class turns on pass/fail, the mean-error check (under 25% of the target) and blunder detection (over 3× the target).
   - **Settings…** can also add the legacy NSSDA 95% values: 1.7308 × RMSEr horizontally and 1.96 × RMSEz vertically.
   - With fewer than 30 checkpoints, the statement says so.
6. **Export CSV…** writes every point's residuals and flags, followed by a table of every RMSE, mean and standard deviation (in the surface's units and cm). The PDF report has an **Accuracy assessment** option: a statistics table, the statement, a residual map (Δz colours, enlarged horizontal arrows) and a residual table. A project with checkpoints but no volumes gives an accuracy-only report.

Checkpoints are drawn on the map as triangles coloured by |Δz| (control points as grey squares; **Tools ▸ Show Checkpoints on Map**). Points, marks and settings are saved per site in the project. Point clouds now also grid their **LiDAR intensity**, which is kept in the processed-surface cache. Caches saved by earlier versions have no intensity: delete the project's `.vccache` file, and the point cloud is reprocessed (with intensity) the next time you open the project; saving rebuilds the cache. Loading a new surface for a site clears its target marks, since they were measured on the old surface.

Command line: `volcalc accuracy site.laz points.csv --horizontal intensity --control GCP3,GCP7 --survey-rmse-v 0.01 --target-v 0.05 --out-csv residuals.csv --out-pdf accuracy.pdf`. Without `--horizontal` it tests elevations only; `--horizontal ortho --ortho ortho.tif` finds targets in an orthophoto. Automatic finds should be checked before you rely on them.

### Sites (several surfaces in one project)

A project can hold several **sites**, for example different yards or quarries. Each site has its own surface (point cloud or DEM), volumes, map view and undo history. Sites can be in different coordinate systems and units.

- **Switch sites** with the **Site** drop-down above the volume list, the **Site** menu, or `Ctrl+PgUp` / `Ctrl+PgDown`.
- **Add a site:** click **+** (or **Site ▸ New Site…**, `Ctrl+Shift+N`) and choose its surface. A new site takes the surface file's name unless you type one. If you use **File ▸ Open Point Cloud / DEM** while the current site already has a surface, VolCalc asks whether to add the file as a **New Site** or **Replace Surface** (a re-survey of the same site).
- **Rename, change surface, remove:** the **⋯** button or the **Site** menu. Removing a site can't be undone; the surface file itself is never deleted.
- **Memory:** only the active site's surface is loaded when you open a project. The others load when you switch to them (from their processed-surface cache when available). At most 3 surfaces stay in memory; computed results are always kept.
- **Reports and exports for all sites:**
  - The PDF report's **Volumes to include** list has **All sites**. The report then opens with a totals-by-site table, has one summary table and overview map per site, and names the site on each volume page. If the sites use different native units, the summary uses the first chosen volume unit (e.g. yd³) so the totals add up.
  - **Export Results CSV / JSON** ask whether to export this site or all sites; the all-sites CSV has a `site` column. GeoJSON offers all sites only when every site shares one coordinate system.
  - DXF/KML/SHP/GPKG and cut/fill GeoTIFF exports are per site.
- Projects saved by earlier versions open as a single site named after their surface file. Once saved with several sites, a project needs VolCalc 0.4 or later.

### Projects

**File ▸ Save Project** (`Ctrl+S`) writes a `.vcproj` file. It holds:
- each site's name, a reference to its surface file and the options used to load it
- every volume's perimeter, name, settings, display colours and visibility
- the 2D map view and 3D tilt
- the last computed numbers

**File ▸ Open Project** (`Ctrl+O`, or **Open Recent**) reloads the surface and recomputes every volume.

- **The surface is referenced, not copied.** Its path is stored relative to the project, so you can move or share a folder holding both. If the surface can't be found, VolCalc asks you to locate it, or opens the volumes without it.
- **Changed volumes are flagged.** If recomputed volumes differ from the saved ones (for example, the surface file changed), VolCalc lists them.
- **Re-surveys:** open the project, then use **File ▸ Open Point Cloud / DEM** and choose **Replace Surface** to load the new survey. Every volume is recomputed with the same perimeters and settings. Use **Save Project As** to keep both dates.
- **Faster reopening (processed-surface cache):** with **File ▸ Save Processed Surface With Project** ticked (the default), saving also writes `<project>.vccache` (and `<project>.<site>.vccache` for each further site), which holds the gridded, gap-filled surface. Reopening then skips reading and processing the point cloud.
  - The cache is used only while it still matches the surface file and load options; otherwise the surface is reprocessed and the next save refreshes the cache.
  - If the surface file is missing, the cache alone opens the project, so you can share just the `.vcproj` + `.vccache`.
  - The cache is roughly the size of the LAZ file.
- **Unsaved changes:** the title bar shows `*`, and VolCalc asks before closing or opening another project.
- **Batch:** `volcalc report site.vcproj --out-csv volumes.csv` recomputes a saved project without the GUI, using the cache when it's valid (`--no-cache` to skip it). It computes every site; `--site "North yard"` (repeatable) limits it to some, and `--list-sites` lists them. With several sites, the CSV gets a `site` column, the JSON a list of sites, cut/fill GeoTIFFs one folder per site, and GeoJSON/DXF/KML/SHP/GPKG one file per site (`volumes_North_yard.dxf`, …). Add `--surface new_survey.laz` (with `--site` if there are several) to run it against a different survey.

Navigation: scroll to zoom, and drag on an empty part of the map (left or middle button) to pan. The toolbar also has pan/zoom tools. Press `Z` to zoom to the selected volume.

## Standalone Windows exe

Double-click `packaging\build_windows.bat` (needs x64 Python 3.11–3.13). It creates a build venv, runs PyInstaller and self-tests the result.
You end up with `dist\VolCalc\` (about 0.7–1 GB unzipped, because Qt and VTK are large) containing:

- `VolCalc.exe` — the desktop app; copy the whole `VolCalc` folder to any Windows PC, no Python needed
- `volcalc-cli.exe` — batch mode (`volcalc-cli compute …`, `volcalc-cli report project.vcproj --out-pdf report.pdf`, `volcalc-cli selftest`)

Or push the repo to GitHub and run the **Build Windows exe** action (`.github/workflows/build-windows.yml`). It builds on a clean Windows runner and gives you the zipped folder as a download.

## CLI (batch)

```bash
volcalc compute site.laz --polygons piles.shp --base triangulated --res 0.25 \
    --out-csv volumes.csv --out-geojson volumes.geojson --out-dz cutfill_tifs/
```

Options: `--base {triangulated,fit_plane,average,lowest,highest,custom}`, `--custom-z`, `--perimeter densified --densify 1.0`,
`--vertex-radius 0.5`, `--sigma-z 0.1`, `--stat {mean,max,min,median,tin}`, `--include-classes 1,2`, `--z-unit usft`,
`--units yd3,m3,ft3,usft3` (printed units; CSV always has all).
CAD/GIS outputs: `--out-dxf`, `--out-kml`, `--out-shp`, `--out-gpkg`, with `--contours INTERVAL` to add contours.

For a saved project, `volcalc report site.vcproj --out-pdf report.pdf` writes the PDF report using the details saved in the project (`--no-3d` leaves out the 3D views). It accepts the same `--out-*` options.

Perimeters can be GeoJSON, Shapefile/GPKG, or CSV (`x,y[,z][,name]`). They are reprojected to the surface CRS.
A GeoJSON with no `crs` member is treated as WGS84, which is what ArcGIS *Features To JSON* writes by default.

## Python API

```python
from volcalc import load_surface, compute_volume, VolumeSettings
from shapely.geometry import Polygon

surf = load_surface("pile.laz", resolution=0.25, statistic="mean")
r = compute_volume(surf, Polygon([...]), VolumeSettings(base="fit_plane", perimeter_sampling="densified"))
print(r.summary()); print(r.net_conv["yd3"])
```

## How it works

1. **Surface**: DEMs are used as-is. Point clouds are filtered by class and binned to a grid (mean/max/min/median per cell, or a TIN of all points). Empty cells *enclosed by data* are filled by linear interpolation; the outside of an irregular footprint is never extrapolated. Gap filling is staged so it's fast and reports progress:
   - single empty cells: opposite-neighbour means
   - small gaps: linear interpolation across rows and columns
   - real dropouts: a local triangulation each

   A 2.2-million-cell grid fills in 0.3 s (26 s in v0.1).
2. **Perimeter elevations**: each vertex Z is sampled bilinearly from the surface, or as a median within a radius. Optionally the Z values stored on a 3D polygon are used instead. With *densified* sampling, the perimeter is sampled every N units so the base follows the actual toe.
3. **Base surface**
   - *Triangulated*: a constrained Delaunay TIN through the perimeter. It handles concave (L/U-shaped) polygons correctly.
   - *Fit Plane*: a least-squares plane. The plane RMSE and slope are reported.
   - *Average / Lowest / Highest*: a horizontal plane at that perimeter statistic.
   - *Custom*: a horizontal plane at your elevation.
4. **Integration**: `Σ (terrain − base) × cell area × coverage`. Coverage is the exact polygon/cell overlap, computed with shapely, so edge cells count partially and the integrated area equals the polygon area to machine precision. Positive values are **cut**, negative are **fill**, and **net = cut − fill** (the total volume).
5. **Diagnostics** (to judge how trustworthy a number is)
   - *Perimeter misfit*: terrain − base along the perimeter. A low RMSE means the base follows the ground at the toe of the pile.
   - *Sensitivity*: how much the volume changes per 1 unit of base-elevation error (= area). For example, 0.1 ft of base error on a 6,000 ft² pile is 22 yd³.
   - *Uncertainty*: with σz set, systematic ±σz·A and random ±σz·cell·√n.
6. **Units** come from the CRS (metres, international feet, US survey feet). Under **View ▸ Volume Units** you can add columns for yd³, m³, international ft³ and **US survey ft³** (the default is yd³ + m³). The first unit ticked is used in map labels. CSV exports always include every unit, and `--units yd3,usft3` sets what the command line prints.
   LAS files often carry no vertical CRS; in that case Z is assumed to be in the horizontal unit, and you can override it.

## DEM vs point cloud: which is better?

The volume is always integrated on a grid. The question is who makes the grid.

- **Point cloud (recommended when you have it).** You control the class filter (noise removal, excluding vegetation or vehicles), the cell size and the cell statistic. You can also see the void percentage and fill it consistently.
  Use `mean` for a hard surface and `median` for noisy data. Pick a cell size of about 1–2× the point spacing.
- **DEM.** Fine if it was made well. It is faster and lighter, but you inherit whatever interpolation and filtering the producer applied, and voids may already have been bridged without you knowing.

The choice of base surface usually matters far more than the source data. Use *Compare all base methods* and look at the perimeter misfit.

## License

VolCalc is free, open-source software under the [MIT License](LICENSE). Anyone may use, copy, modify, merge,
publish, distribute, sublicense or sell it, for any purpose. The only condition is to keep the copyright and licence
notice with copies of the software. It comes with no warranty: check volumes against an independent measurement
before relying on them.

VolCalc uses open-source libraries that keep their own licences. They are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), which also covers what the Windows build bundles.

## Tests

```bash
python tests/make_synthetic.py sample_data    # synthetic LAZ + DEM + perimeters with analytic volumes
pytest -q tests
```

The synthetic scene is on tilted ground (EPSG:6590, US ft) with a cone, a paraboloid, a pit, a LiDAR dropout hole and noise points.
The volumes match the analytic values to within 0.2% on the DEM and 0.5% on the noisy point cloud.
